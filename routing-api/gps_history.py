"""
GeoRouting Lab — gps_history.py
===============================
Long-term GPS questions answered by DuckDB over the Parquet archive written
by gps_archive.py. Mounted at /tracking/history (browser: /api/tracking/history/...).

  GET /tracking/history/daily        km driven, hours moving, top speed per vehicle per day
  GET /tracking/history/speed_grid   average moving speed per map cell (optionally by hour of day)
  GET /tracking/history/status       which days are archived

The live database is never touched by these queries: a report over a year of
GPS cannot slow down the Fleet tab. Today and yesterday are not archived yet;
use /tracking/stats/hourly (TimescaleDB) for those.
"""
import asyncio
import math
import os
from datetime import date, timedelta

import duckdb
from fastapi import APIRouter, HTTPException, Query

router = APIRouter(prefix="/tracking/history", tags=["GPS history"])

ARCHIVE_DIR = os.getenv("GPS_ARCHIVE_DIR", "/archive")
DUCKDB_THREADS = int(os.getenv("DUCKDB_THREADS", "4"))
DUCKDB_MEMORY = os.getenv("DUCKDB_MEMORY_LIMIT", "2GB")
MAX_GAP_S = 300          # a gap longer than 5 min between fixes is not counted as driving
MAX_SEG_KMH = 200        # faster segments are GPS jumps, not driving
_SEM = asyncio.Semaphore(int(os.getenv("DUCKDB_CONCURRENT_QUERIES", "2")))   # protect the API's CPU


def _files(date_from: date, date_to: date, name: str = "positions.parquet") -> list[str]:
    """Only the day folders inside the range are opened (fast, even with years of data)."""
    out, d = [], date_from
    while d <= date_to:
        p = os.path.join(ARCHIVE_DIR, f"date={d.isoformat()}", name)
        if os.path.exists(p):
            out.append(p)
        d += timedelta(days=1)
    return out


def _run(sql: str, params: list) -> list[dict]:
    con = duckdb.connect(config={"threads": DUCKDB_THREADS, "memory_limit": DUCKDB_MEMORY})
    try:
        cur = con.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        con.close()


async def run(sql: str, params: list) -> list[dict]:
    async with _SEM:
        return await asyncio.to_thread(_run, sql, params)


def _range(date_from: date | None, date_to: date | None, default_days: int) -> tuple[date, date]:
    date_to = date_to or (date.today() - timedelta(days=1))
    date_from = date_from or (date_to - timedelta(days=default_days - 1))
    if date_from > date_to:
        raise HTTPException(400, "date_from must be before date_to")
    if (date_to - date_from).days > 731:
        raise HTTPException(400, "At most 2 years per request")
    return date_from, date_to


# Per vehicle and UTC day — EXACTLY the same rules as the daily summaries written by
# gps_archive.py (DAILY_SQL), so the fast and slow paths always give the same numbers:
#   fixes        every fix
#   km           sum of segments, except gaps > 5 min and GPS jumps (> 200 km/h)
#   moving_hours time between fixes while moving (a GPS jump is a position error,
#                the vehicle was still driving, so its time counts)
DAILY_FROM_FIXES = f"""
    WITH f AS (
        SELECT vehicle_id, ts, lon, lat, speed_kmh, CAST(ts AT TIME ZONE 'UTC' AS DATE) AS day,
               LAG(ts)  OVER w AS pts, LAG(lon) OVER w AS plon, LAG(lat) OVER w AS plat
        FROM read_parquet($files)
        WHERE ($vehicle IS NULL OR vehicle_id = $vehicle)
        WINDOW w AS (PARTITION BY vehicle_id, CAST(ts AT TIME ZONE 'UTC' AS DATE) ORDER BY ts)
    ),
    s AS (
        SELECT *, epoch(ts - pts) AS dt,
               12742000 * asin(sqrt(pow(sin(radians(lat - plat) / 2), 2)
                 + cos(radians(plat)) * cos(radians(lat)) * pow(sin(radians(lon - plon) / 2), 2))) AS dist_m
        FROM f
    )
    SELECT vehicle_id, day, COUNT(*) AS fixes,
           ROUND(SUM(CASE WHEN dt > 0 AND dt <= {MAX_GAP_S} AND dist_m / dt * 3.6 <= {MAX_SEG_KMH}
                          THEN dist_m ELSE 0 END) / 1000, 1) AS km,
           ROUND(SUM(CASE WHEN dt > 0 AND dt <= {MAX_GAP_S} AND speed_kmh >= 5 THEN dt ELSE 0 END) / 3600, 2)
               AS moving_hours,
           ROUND(MAX(speed_kmh), 0) AS max_speed_kmh
    FROM s GROUP BY 1, 2 ORDER BY 2, 1
"""


@router.get("/daily")
async def daily(vehicle_id: str | None = None, date_from: date | None = None, date_to: date | None = None):
    """Per vehicle and day: km driven, hours moving, top speed, number of fixes."""
    d0, d1 = _range(date_from, date_to, 30)
    files = _files(d0, d1)
    if not files:
        return {"date_from": d0, "date_to": d1, "days_archived": 0, "rows": [],
                "message": "No archived GPS in this range (today and yesterday are not archived yet)."}
    summaries = _files(d0, d1, "daily.parquet")
    if len(summaries) == len(files):
        # Fast path: the per-day summaries written by gps_archive.py (a few KB per day)
        rows = await run("""
            SELECT vehicle_id, day, fixes, km, moving_hours, max_speed_kmh
            FROM read_parquet($files)
            WHERE ($vehicle IS NULL OR vehicle_id = $vehicle)
            ORDER BY day, vehicle_id""", {"files": summaries, "vehicle": vehicle_id})
        return {"date_from": d0, "date_to": d1, "days_archived": len(files), "engine": "duckdb (daily summaries)",
                "rows": [{**r, "day": r["day"].isoformat()} for r in rows]}
    # Slow path (summaries missing, e.g. old archive): compute from every fix.
    # Run `python gps_archive.py --summaries` once to make this fast.
    rows = await run(DAILY_FROM_FIXES, {"files": files, "vehicle": vehicle_id})
    return {"date_from": d0, "date_to": d1, "days_archived": len(files), "engine": "duckdb",
            "rows": [{**r, "day": r["day"].isoformat()} for r in rows]}


SPEED_COLORS = ["#f43f5e", "#fb923c", "#facc15", "#4ade80", "#22d3ee"]   # slow → fast


@router.get("/speed_grid")
async def speed_grid(bbox: str = Query(..., description="west,south,east,north"),
                     date_from: date | None = None, date_to: date | None = None,
                     hour_from: int = Query(0, ge=0, le=23), hour_to: int = Query(23, ge=0, le=23),
                     cell_m: int = Query(250, ge=50, le=2000), min_fixes: int = Query(5, ge=1)):
    """
    Average MOVING speed per square map cell, from all archived GPS in the range.
    hour_from/hour_to (local Riyadh time) compare e.g. morning rush (7-9) with midday.
    Slow cells on main roads = congestion. This is the raw material of Phase 2 speed profiles.
    """
    try:
        w, s, e, n = (float(x) for x in bbox.split(","))
    except ValueError:
        raise HTTPException(400, "bbox must be west,south,east,north")
    if (e - w) * (n - s) > 1.0:
        raise HTTPException(400, "Area too large for a speed grid (max about 100 × 100 km). Zoom in.")
    d0, d1 = _range(date_from, date_to, 30)
    files = _files(d0, d1)
    if not files:
        return {"type": "FeatureCollection", "features": [], "message": "No archived GPS in this range."}
    lat_c = (s + n) / 2
    dlat = cell_m / 111_320
    dlon = cell_m / (111_320 * math.cos(math.radians(lat_c)))
    rows = await run("""
        SELECT floor((lon - $w) / $dlon)::INT AS gx, floor((lat - $s) / $dlat)::INT AS gy,
               COUNT(*) AS fixes, AVG(speed_kmh) AS avg_kmh,
               quantile_cont(speed_kmh, 0.15) AS slow_kmh
        FROM read_parquet($files)
        WHERE lon BETWEEN $w AND $e AND lat BETWEEN $s AND $n
          AND speed_kmh >= 5
          AND hour(ts AT TIME ZONE 'Asia/Riyadh') BETWEEN $h0 AND $h1
        GROUP BY 1, 2 HAVING COUNT(*) >= $minf""",
        {"files": files, "w": w, "e": e, "s": s, "n": n, "dlon": dlon, "dlat": dlat,
         "h0": hour_from, "h1": hour_to, "minf": min_fixes})
    feats = []
    for r in rows:
        x0, y0 = w + r["gx"] * dlon, s + r["gy"] * dlat
        k = min(4, int(r["avg_kmh"] // 15))          # 0-15, 15-30, 30-45, 45-60, 60+ km/h
        feats.append({"type": "Feature",
                      "geometry": {"type": "Polygon", "coordinates": [[[x0, y0], [x0 + dlon, y0], [x0 + dlon, y0 + dlat],
                                                                        [x0, y0 + dlat], [x0, y0]]]},
                      "properties": {"avg_kmh": round(r["avg_kmh"], 1), "slow_kmh": round(r["slow_kmh"], 1),
                                     "fixes": r["fixes"], "color": SPEED_COLORS[k]}})
    return {"type": "FeatureCollection", "features": feats, "engine": "duckdb", "days_archived": len(files),
            "legend": [{"color": c, "label": l} for c, l in
                       zip(SPEED_COLORS, ["< 15 km/h", "15-30", "30-45", "45-60", "> 60 km/h"])]}


@router.get("/status")
async def history_status():
    if not os.path.isdir(ARCHIVE_DIR):
        return {"days": 0, "message": f"{ARCHIVE_DIR} does not exist (is the gps-archive service running?)"}
    days = sorted(n[5:] for n in os.listdir(ARCHIVE_DIR) if n.startswith("date="))
    size = sum(os.path.getsize(os.path.join(ARCHIVE_DIR, f"date={d}", "positions.parquet")) for d in days
               if os.path.exists(os.path.join(ARCHIVE_DIR, f"date={d}", "positions.parquet")))
    return {"days": len(days), "first": days[0] if days else None, "last": days[-1] if days else None,
            "size_mb": round(size / 1e6, 1)}


# =============================================================================
# AGENT TOOL — "how many km did SIM-1 drive last month?"
# =============================================================================

async def _tool_driving_history(vehicle_id: str | None = None, days: int = 30):
    d1 = date.today() - timedelta(days=1)
    out = await daily(vehicle_id=vehicle_id, date_from=d1 - timedelta(days=max(1, min(days, 731)) - 1), date_to=d1)
    rows = out["rows"]
    per_vehicle = {}
    for r in rows:
        v = per_vehicle.setdefault(r["vehicle_id"], {"km": 0.0, "moving_hours": 0.0, "days_active": 0})
        v["km"] += r["km"] or 0
        v["moving_hours"] += r["moving_hours"] or 0
        v["days_active"] += 1
    top = sorted(per_vehicle.items(), key=lambda kv: -kv[1]["km"])[:20]
    return {"date_from": str(out["date_from"]), "date_to": str(out["date_to"]),
            "days_archived": out.get("days_archived", 0),
            "note": "Archived history only (up to yesterday).",
            "vehicles": [{"vehicle_id": k, "km": round(v["km"], 1), "moving_hours": round(v["moving_hours"], 1),
                          "days_active": v["days_active"]} for k, v in top]}, []


AGENT_TOOLS = [{
    "name": "driving_history",
    "description": "Long-term driving history from the GPS archive: km driven, hours moving and active days per "
                   "vehicle over the last N days (up to 2 years, up to yesterday). Use for 'how far did X drive "
                   "last month', 'which vehicles were used most'.",
    "input_schema": {"type": "object", "properties": {
        "vehicle_id": {"type": "string", "description": "Omit for all vehicles"},
        "days": {"type": "integer", "default": 30, "maximum": 731}}},
}]
AGENT_FUNCS = {"driving_history": _tool_driving_history}
