"""
GeoRouting Lab — gps_archive.py
===============================
Copies finished days of GPS from TimescaleDB into compressed Parquet files,
so history is kept after the database deletes raw GPS (90 days) and heavy
history questions run on DuckDB instead of the live database.

    TimescaleDB (live, last 90 days)  ──every hour──►  ${DATA_DIR}/gps-archive/
                                                        date=2026-10-25/positions.parquet
                                                        date=2026-10-26/positions.parquet
                                                        …   (read by /api/tracking/history/*)

Runs as its own container (same image as routing-api):
    command: ["python", "gps_archive.py"]                # loop: archive every finished day, hourly

One-off use:
    python gps_archive.py --once                        # archive what is missing, then exit
    python gps_archive.py --day 2026-10-25 --force      # (re)write one day
    python gps_archive.py --status                      # what is archived

Why Parquet + DuckDB: Parquet stores each column compressed together (≈ 10-20
bytes per GPS fix), and DuckDB scans hundreds of millions of rows on one
machine without a database server. Only built-in DuckDB features are used, so
nothing is downloaded at runtime.
"""
import argparse
import logging
import os
from contextlib import closing
import shutil
import tempfile
import time
from datetime import date, datetime, timedelta, timezone

import duckdb
import psycopg2
import redis

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gps_archive")

ARCHIVE_DIR       = os.getenv("GPS_ARCHIVE_DIR", "/archive")
ARCHIVE_AFTER_H   = int(os.getenv("GPS_ARCHIVE_AFTER_HOURS", "6"))    # wait for late uploads before archiving a day
RETENTION_DAYS    = int(os.getenv("GPS_DB_RETENTION_DAYS", "90"))     # must match the TimescaleDB retention policy
LOOP_SECONDS      = 3600
REDIS_URL         = os.getenv("REDIS_URL", "redis://redis:6379/0")
LATE_DAYS_KEY     = "trk:archive_late_days"      # filled by tracking_worker.py (tracking_common.LATE_DAYS)


def connect():
    return psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "postgis"), dbname=os.getenv("POSTGRES_DB", "geodb"),
        user=os.getenv("POSTGRES_USER"), password=os.getenv("POSTGRES_PASSWORD"),
        port=int(os.getenv("POSTGRES_PORT", "5432")), connect_timeout=10)


def day_dir(d: date) -> str:
    return os.path.join(ARCHIVE_DIR, f"date={d.isoformat()}")


def is_archived(d: date) -> bool:
    return os.path.exists(os.path.join(day_dir(d), "positions.parquet"))


# Per vehicle and day: km, hours moving, top speed. Computed ONCE when the day is
# archived, so reports over months read a few KB per day instead of every fix.
MAX_GAP_S, MAX_SEG_KMH = 300, 200
DAILY_SQL = f"""
    COPY (
        WITH f AS (
            SELECT vehicle_id, ts, lon, lat, speed_kmh,
                   LAG(ts) OVER w AS pts, LAG(lon) OVER w AS plon, LAG(lat) OVER w AS plat
            FROM read_parquet('{{src}}') WINDOW w AS (PARTITION BY vehicle_id ORDER BY ts)),
        s AS (
            SELECT *, epoch(ts - pts) AS dt,
                   12742000 * asin(sqrt(pow(sin(radians(lat - plat) / 2), 2)
                     + cos(radians(plat)) * cos(radians(lat)) * pow(sin(radians(lon - plon) / 2), 2))) AS dist_m
            FROM f)
        SELECT vehicle_id, '{{day}}'::DATE AS day, COUNT(*) AS fixes,
               ROUND(SUM(CASE WHEN dt > 0 AND dt <= {MAX_GAP_S} AND dist_m / dt * 3.6 <= {MAX_SEG_KMH}
                              THEN dist_m ELSE 0 END) / 1000, 1) AS km,
               ROUND(SUM(CASE WHEN dt > 0 AND dt <= {MAX_GAP_S} AND speed_kmh >= 5 THEN dt ELSE 0 END) / 3600, 2)
                   AS moving_hours,
               ROUND(MAX(speed_kmh), 0) AS max_speed_kmh
        FROM s GROUP BY vehicle_id
    ) TO '{{out}}' (FORMAT parquet, COMPRESSION zstd)"""


def summarise_day(d: date) -> None:
    """Write date=…/daily.parquet from date=…/positions.parquet."""
    src = os.path.join(day_dir(d), "positions.parquet")
    out = os.path.join(day_dir(d), "daily.parquet")
    tmp = out + ".tmp"
    con = duckdb.connect()
    con.execute(DAILY_SQL.format(src=src, day=d.isoformat(), out=tmp))
    con.close()
    os.replace(tmp, out)


def archive_day(conn, d: date, force: bool = False) -> int:
    """Export one UTC day to <ARCHIVE_DIR>/date=YYYY-MM-DD/positions.parquet. Returns rows written."""
    if is_archived(d) and not force:
        return 0
    start = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    t0 = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        csv_path = os.path.join(tmp, "day.csv")
        # 1. Stream the day out of PostgreSQL with COPY (fast, low memory)
        with open(csv_path, "w") as fh, conn.cursor() as cur:
            cur.copy_expert(cur.mogrify("""
                COPY (SELECT vehicle_id, ts, ST_X(geom) AS lon, ST_Y(geom) AS lat,
                             speed_kmh, heading, accuracy_m, battery
                      FROM tracking.positions
                      WHERE ts >= %s AND ts < %s
                      ORDER BY vehicle_id, ts)
                TO STDOUT WITH (FORMAT csv, HEADER true)""", (start, start + timedelta(days=1))).decode(), fh)
        conn.commit()
        # 2. DuckDB converts CSV → Parquet (zstd, sorted by vehicle and time = small + fast to filter)
        out_tmp = os.path.join(tmp, "positions.parquet")
        db = duckdb.connect()
        n = db.execute(f"""
            COPY (SELECT vehicle_id, ts::TIMESTAMPTZ AS ts, lon::DOUBLE AS lon, lat::DOUBLE AS lat,
                         speed_kmh::FLOAT AS speed_kmh, heading::FLOAT AS heading,
                         accuracy_m::FLOAT AS accuracy_m, battery::FLOAT AS battery
                  FROM read_csv('{csv_path}', header = true, all_varchar = true))
            TO '{out_tmp}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 250000)""").fetchone()[0]
        db.close()
        if n == 0:
            # Never replace an archived day with an empty export (e.g. the database
            # already deleted that day): the archive is the only copy left.
            return 0
        # 3. Move into place only when complete: readers never see half-written files
        os.makedirs(day_dir(d), exist_ok=True)
        shutil.move(out_tmp, os.path.join(day_dir(d), "positions.parquet"))
    summarise_day(d)
    size = os.path.getsize(os.path.join(day_dir(d), "positions.parquet"))
    log.info("Archived %s: %s fixes, %.1f MB, %.1f s", d, f"{n:,}", size / 1e6, time.time() - t0)
    return n


def days_in_db(conn) -> list[date]:
    """Days with GPS in the database that are finished. A day counts as finished
    ARCHIVE_AFTER_H hours after midnight UTC, so late uploads from phones that
    were offline are included."""
    with conn.cursor() as cur:
        cur.execute("SELECT MIN(ts), MAX(ts) FROM tracking.positions")
        lo, hi = cur.fetchone()
    conn.commit()
    if not lo:
        return []
    last_finished = (datetime.now(timezone.utc) - timedelta(hours=ARCHIVE_AFTER_H)).date() - timedelta(days=1)
    d, out = lo.date(), []
    while d <= min(hi.date(), last_finished):
        out.append(d)
        d += timedelta(days=1)
    return out


def rewrite_late_days(conn) -> int:
    """Rewrite archived days that received GPS afterwards (phones that were offline).
    The worker flags them in Redis; a day stays flagged until it is rewritten."""
    try:
        r = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=5)
        flagged = sorted(r.smembers(LATE_DAYS_KEY))
    except redis.RedisError as e:
        log.warning("Cannot read late-day flags from Redis (%s); will retry next run", e)
        return 0
    written = 0
    for s in flagged:
        d = date.fromisoformat(s)
        if is_archived(d):
            n = archive_day(conn, d, force=True)
            if n:
                log.info("Re-archived %s with late GPS (%s fixes)", d, f"{n:,}")
            else:
                log.warning("Kept the existing archive of %s: the database no longer has that day, "
                            "so the late GPS for it could not be added", d)
            written += n
        r.srem(LATE_DAYS_KEY, s)      # not archived yet → the normal run picks it up anyway
    return written


def run_once(conn) -> int:
    written = rewrite_late_days(conn)
    for d in days_in_db(conn):
        if not is_archived(d):
            written += archive_day(conn, d)
    # Safety net: warn while there is still time if a day is close to being deleted unarchived
    danger = datetime.now(timezone.utc).date() - timedelta(days=RETENTION_DAYS - 7)
    missing = [d for d in days_in_db(conn) if d <= danger and not is_archived(d)]
    if missing:
        log.error("NOT ARCHIVED and deleted from the database within 7 days: %s", ", ".join(map(str, missing)))
    return written


def status():
    days = sorted(n[5:] for n in os.listdir(ARCHIVE_DIR) if n.startswith("date=")) if os.path.isdir(ARCHIVE_DIR) else []
    if not days:
        print("Archive is empty:", ARCHIVE_DIR)
        return
    total = sum(os.path.getsize(os.path.join(ARCHIVE_DIR, f"date={d}", "positions.parquet")) for d in days)
    con = duckdb.connect()
    rows = con.execute(f"SELECT count(*) FROM read_parquet('{ARCHIVE_DIR}/date=*/positions.parquet')").fetchone()[0]
    con.close()
    print(f"{len(days)} days ({days[0]} → {days[-1]}), {rows:,} fixes, {total / 1e6:.1f} MB "
          f"({total / max(rows, 1):.1f} bytes per fix) in {ARCHIVE_DIR}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="archive missing days, then exit")
    ap.add_argument("--day", help="archive one day (YYYY-MM-DD)")
    ap.add_argument("--force", action="store_true", help="overwrite an archived day")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--summaries", action="store_true", help="(re)build daily summaries for archived days")
    a = ap.parse_args()
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    if a.status:
        status()
    elif a.summaries:
        days = sorted(n[5:] for n in os.listdir(ARCHIVE_DIR) if n.startswith("date="))
        for d in days:
            summarise_day(date.fromisoformat(d))
        print(f"Summaries written for {len(days)} days")
    elif a.day:
        with closing(connect()) as c:
            print(f"{archive_day(c, date.fromisoformat(a.day), force=a.force):,} fixes written")
    elif a.once:
        with closing(connect()) as c:
            print(f"{run_once(c):,} fixes archived")
    else:
        log.info("GPS archiver started: %s (checks every hour)", ARCHIVE_DIR)
        while True:
            try:
                with closing(connect()) as c:      # closed every hour: no idle connection kept
                    run_once(c)
            except Exception:
                log.exception("Archive run failed; retrying next hour")
            time.sleep(LOOP_SECONDS)
