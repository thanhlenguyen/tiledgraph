"""
GeoRouting Lab — tracking_worker.py
===================================
Background process that turns raw GPS fixes into live fleet information.
Runs as its own container from the same image as routing-api:

    command: ["python", "tracking_worker.py"]

Run exactly ONE worker. It keeps per-vehicle state (inside which geofence,
at which stop), so two workers would race each other. One worker handles
thousands of fixes per second; to scale further, shard vehicles across streams.

EACH LOOP (about once per second)
  1. Read up to 500 new fixes from the Redis Stream
  2. Drop GPS glitches (impossible jumps), save the rest to tracking.positions
  3. Update latest position per vehicle in Redis
  4. Geofences: compare "inside now" with "inside before" → enter / exit events
  5. Stops: near the next stop and stopped → arrived; drove away → done
  6. Publish positions to browsers
  7. Recompute ETAs (every 60 s, after moving 300 m, or after a stop changes)
  8. Every 30 s: mark vehicles offline when they stop reporting
"""
import io
import json
import logging
import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
import psycopg2
import redis
from psycopg2.extras import execute_values
from shapely import STRtree, from_geojson, points

import tracking_common as tc

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("tracking.worker")

CONSUMER   = os.getenv("TRACKING_WORKER_NAME", "worker-1")   # fixed name: restart resumes its own backlog
BATCH      = int(os.getenv("TRACKING_BATCH", "2000"))     # fixes per loop; bigger = fewer round-trips
GEOFENCE_RELOAD_S = 30                                          # also reloaded at once when one changes
ETA_THREADS = int(os.getenv("TRACKING_ETA_THREADS", "4"))

_thread_local = threading.local()


def _http() -> httpx.Client:
    """One HTTP client per thread (ETA calls run in a small thread pool)."""
    if not hasattr(_thread_local, "client"):
        _thread_local.client = httpx.Client(timeout=15)
    return _thread_local.client


def _eta_job(vid, pos, stops, profile):
    return vid, tc.compute_eta(pos, stops, profile, client=_http())


class Worker:
    def __init__(self):
        self.r = redis.Redis.from_url(tc.REDIS_URL, decode_responses=True)
        self.db = None
        self.pool = ThreadPoolExecutor(max_workers=ETA_THREADS)
        self.eta_running: dict = {}          # vehicle_id → Future
        self.eta_force: set = set()          # vehicles whose ETA must be recomputed now
        self.plan: dict = {}                 # vehicle_id → [stop dicts] (assigned/arrived only)
        self.suspect: dict = {}              # vehicle_id → last fix rejected as a GPS glitch
        self.fences = []                     # [(id, name, kind, alert_on)] — kept in memory
        self.fence_tree = None               # spatial index over the geofence shapes
        self.fence_version = None
        self.fence_loaded = 0.0
        self.ev_buffer = None                # events collected during one batch (written together)
        self.profiles: dict = {}             # vehicle_id → valhalla profile
        self.plan_version = None
        self.last_plan_load = 0.0
        self.last_offline_check = 0.0
        self.recover = True                  # first loop: re-read our own unacknowledged messages
        self.recover_failures = 0            # a batch that keeps failing is skipped after 3 tries
        self.stopping = False

    # ------------------------------------------------------------------ setup
    def connect_db(self):
        if self.db is not None:
            try:
                self.db.close()
            except Exception:
                pass
        self.db = psycopg2.connect(
            host=os.getenv("POSTGRES_HOST", "postgis"), dbname=os.getenv("POSTGRES_DB", "geodb"),
            user=os.getenv("POSTGRES_USER"), password=os.getenv("POSTGRES_PASSWORD"),
            port=int(os.getenv("POSTGRES_PORT", "5432")), connect_timeout=10)
        log.info("Connected to PostgreSQL")

    def ensure_group(self):
        try:
            self.r.xgroup_create(tc.STREAM, tc.GROUP, id="0", mkstream=True)
            log.info("Created consumer group %s", tc.GROUP)
        except redis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    # ----------------------------------------------------------------- events
    def emit(self, type_, message, severity="info", vehicle_id=None, job_id=None,
             geofence_id=None, data=None, cur=None):
        """Save an event, push it to browsers, and (warn/alert) to the webhook."""
        if self.ev_buffer is not None and cur is not None:
            # Inside a batch: collect now, write all events with one INSERT at the end
            self.ev_buffer.append((type_, severity, vehicle_id, job_id, geofence_id, message, data))
            return
        own = cur is None
        cur = cur or self.db.cursor()
        cur.execute("""INSERT INTO tracking.events (type, severity, vehicle_id, job_id, geofence_id, message, data)
                       VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id, ts""",
                    (type_, severity, vehicle_id, job_id, geofence_id, message,
                     json.dumps(data) if data else None))
        eid, ts = cur.fetchone()
        if own:
            self.db.commit()
        ev = {"id": eid, "ts": ts.isoformat(), "type": type_, "severity": severity, "vehicle_id": vehicle_id,
              "job_id": job_id, "geofence_id": geofence_id, "message": message, "data": data}
        self.r.publish(tc.LIVE_CH, tc.dumps({"type": "event", "event": ev}))
        if tc.EVENT_WEBHOOK_URL and severity in ("warn", "alert"):
            threading.Thread(target=self._webhook, args=(ev,), daemon=True).start()
        log.info("EVENT %-16s %s", type_, message)

    @staticmethod
    def _webhook(ev):
        try:
            httpx.post(tc.EVENT_WEBHOOK_URL, json=ev, timeout=5)
        except Exception as e:
            log.warning("Webhook failed: %s", e)

    # -------------------------------------------------------------- geofences
    def load_geofences(self):
        """Keep all active geofences in memory with a spatial index (STRtree).
        Point-in-polygon for thousands of vehicles then takes milliseconds and
        costs the database nothing. Reloaded every 30 s, or at once when the API
        changes a geofence (it bumps trk:geofence_version)."""
        version = self.r.get(tc.GEOFENCE_VERSION)
        if version == self.fence_version and time.time() - self.fence_loaded < GEOFENCE_RELOAD_S:
            return
        with self.db.cursor() as cur:
            cur.execute("SELECT id, name, kind, alert_on, ST_AsGeoJSON(geom) FROM tracking.geofences WHERE active")
            rows = cur.fetchall()
        self.db.commit()
        self.fences = [(str(r[0]), r[1], r[2], r[3]) for r in rows]
        shapes = [from_geojson(r[4]) for r in rows]
        self.fence_tree = STRtree(shapes) if shapes else None
        self.fence_version, self.fence_loaded = version, time.time()

    def fences_containing(self, items):
        """items = [(vehicle_id, lon, lat)] → {vehicle_id: {geofence_id: (name, kind, alert_on)}}"""
        out = {v: {} for v, _, _ in items}
        if not items or self.fence_tree is None:
            return out
        pts = points([(lon, lat) for _, lon, lat in items])
        pt_idx, fence_idx = self.fence_tree.query(pts, predicate="intersects")
        for pi, fi in zip(pt_idx, fence_idx):
            gid, name, kind, alert_on = self.fences[fi]
            out[items[pi][0]][gid] = (name, kind, alert_on)
        return out

    def flush_events(self, cur):
        """Write the batch's events with one INSERT and publish them in one pipeline."""
        buf, self.ev_buffer = self.ev_buffer or [], None
        if not buf:
            return
        rows = execute_values(cur, """
            INSERT INTO tracking.events (type, severity, vehicle_id, job_id, geofence_id, message, data)
            VALUES %s RETURNING id, ts""",
            [(t, s, v, j, g, m, json.dumps(d) if d else None) for t, s, v, j, g, m, d in buf], fetch=True)
        pipe = self.r.pipeline(transaction=False)
        for (eid, ts), (t, s, v, j, g, m, d) in zip(rows, buf):
            ev = {"id": eid, "ts": ts.isoformat(), "type": t, "severity": s, "vehicle_id": v,
                  "job_id": j, "geofence_id": g, "message": m, "data": d}
            pipe.publish(tc.LIVE_CH, tc.dumps({"type": "event", "event": ev}))
            if tc.EVENT_WEBHOOK_URL and s in ("warn", "alert"):
                threading.Thread(target=self._webhook, args=(ev,), daemon=True).start()
        pipe.execute()
        log.info("EVENTS %d written (%s)", len(buf), ", ".join(sorted({b[0] for b in buf})))

    @staticmethod
    def copy_positions(cur, rows):
        """COPY streams all fixes in one go: several times faster than INSERT.
        PostGIS reads the geometry from EWKT text ('SRID=4326;POINT(lon lat)')."""
        buf = io.StringIO()
        for vid, ts, lon, lat, spd, hdg, acc, bat in rows:
            buf.write("\t".join((
                vid.replace("\\", "\\\\").replace("\t", " ").replace("\n", " "),
                datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                f"SRID=4326;POINT({lon!r} {lat!r})",
                *("\\N" if x is None else repr(float(x)) for x in (spd, hdg, acc, bat)))) + "\n")
        buf.seek(0)
        cur.copy_expert("COPY tracking.positions (vehicle_id, ts, geom, speed_kmh, heading, accuracy_m, battery) "
                        "FROM STDIN", buf)

    # ------------------------------------------------------------------- plan
    def load_plan(self, force=False):
        """Cache the active plan's open stops per vehicle. Reloads when the version changes."""
        version = self.r.get(tc.PLAN_VERSION)
        if not force and version == self.plan_version and time.time() - self.last_plan_load < 15:
            return
        with self.db.cursor() as cur:
            cur.execute("""
                SELECT ps.vehicle_id, j.id, j.name, ST_X(j.geom), ST_Y(j.geom), j.service_s,
                       EXTRACT(EPOCH FROM j.tw_end), j.status, EXTRACT(EPOCH FROM j.arrived_at)
                FROM tracking.plans p
                JOIN tracking.plan_stops ps ON ps.plan_id = p.id
                JOIN tracking.jobs j ON j.id = ps.job_id
                WHERE p.status = 'active' AND j.status IN ('assigned', 'arrived')
                ORDER BY ps.vehicle_id, (j.status = 'arrived') DESC, ps.seq""")
            plan = {}
            for vid, jid, name, lon, lat, svc, tw_end, status, arr in cur.fetchall():
                plan.setdefault(vid, []).append({
                    "job_id": jid, "name": name, "lon": lon, "lat": lat, "service_s": svc,
                    "tw_end": float(tw_end) if tw_end else None, "status": status,
                    "arrived_at": float(arr) if arr else None})
            cur.execute("SELECT id, profile FROM tracking.vehicles")
            self.profiles = dict(cur.fetchall())
        self.db.commit()
        changed = {v for v in set(plan) | set(self.plan) if plan.get(v) != self.plan.get(v)}
        self.eta_force |= changed
        for vid in set(self.plan) - set(plan):          # vehicle has no stops any more
            self.r.delete(tc.eta_key(vid))
        self.plan, self.plan_version, self.last_plan_load = plan, version, time.time()

    def set_job_status(self, cur, job_id, status, vehicle_id):
        col = {"arrived": "arrived_at", "done": "done_at"}.get(status)
        cur.execute(f"UPDATE tracking.jobs SET status = %s {', ' + col + ' = now()' if col else ''} "
                    f"WHERE id = %s", (status, job_id))
        self.r.incr(tc.PLAN_VERSION)
        self.r.publish(tc.LIVE_CH, tc.dumps({"type": "job", "job_id": job_id, "status": status,
                                             "vehicle_id": vehicle_id}))

    # ------------------------------------------------------------ main batch
    def process(self, entries):
        """entries = [(stream_id, {"d": json})]"""
        fixes, bad = [], 0
        for _, fields in entries:
            try:
                f = json.loads(fields["d"])
                f["ts"] = float(f["ts"])
                if not (-180 <= f["lon"] <= 180 and -90 <= f["lat"] <= 90):
                    raise ValueError
                fixes.append(f)
            except Exception:
                bad += 1
        if not fixes:
            return

        # --- previous latest fix per vehicle, to filter glitches and order
        vids = sorted({f["vehicle_id"] for f in fixes})
        prev = {v: json.loads(s) for v, s in zip(vids, self.r.hmget(tc.LAST, vids)) if s}
        fixes.sort(key=lambda f: (f["vehicle_id"], f["ts"]))

        rows, latest, glitches = [], {}, 0
        accepted = []                       # every accepted fix, in time order per vehicle
        for f in fixes:
            v = f["vehicle_id"]
            ref = latest.get(v) or prev.get(v)       # compare with previous good fix
            if ref and 0 < f["ts"] - ref["ts"] < tc.GLITCH_WINDOW_S:
                kmh = tc.haversine_m(ref["lon"], ref["lat"], f["lon"], f["lat"]) / (f["ts"] - ref["ts"]) * 3.6
                if kmh > tc.MAX_SPEED_KMH:
                    # Impossible jump from the last good fix. Usually one bad GPS reading, so drop it.
                    # But if this fix agrees with the PREVIOUS rejected one, the vehicle really is
                    # here (the earlier "good" fix was the wrong one): accept and move on.
                    sus = self.suspect.get(v)
                    agrees = (sus and 0 < f["ts"] - sus["ts"] < tc.GLITCH_WINDOW_S and
                              tc.haversine_m(sus["lon"], sus["lat"], f["lon"], f["lat"])
                              / (f["ts"] - sus["ts"]) * 3.6 <= tc.MAX_SPEED_KMH)
                    if not agrees:
                        self.suspect[v] = f
                        glitches += 1
                        continue
            self.suspect.pop(v, None)
            rows.append((v, f["ts"], f["lon"], f["lat"], f.get("speed_kmh"), f.get("heading"),
                         f.get("accuracy_m"), f.get("battery")))
            if not ref or f["ts"] >= ref["ts"]:
                latest[v] = f
                accepted.append(f)
            # Out-of-order (older) fixes are stored as history but don't move the vehicle

        self.load_geofences()
        self.ev_buffer = []                         # events of this batch are written together
        with self.db.cursor() as cur:
            # 1. history — one COPY for the whole batch
            if rows:
                self.copy_positions(cur, rows)   # PostgreSQL COPY: thousands of rows in one command

            # 2. geofences — in memory, spatial index (no database query).
            #    EVERY fix is checked in time order, so a vehicle that drives in and out
            #    of a zone between two batches is still caught.
            reliable_fixes = [f for f in accepted if (f.get("accuracy_m") or 0) <= 100]
            hits = self.fences_containing([(i, f["lon"], f["lat"]) for i, f in enumerate(reliable_fixes)])
            seq = {}                                   # vehicle → [(fix, {gid: (name, kind, alert_on)})]
            for i, f in enumerate(reliable_fixes):
                seq.setdefault(f["vehicle_id"], []).append((f, hits[i]))
            reliable_vids = list(seq)

            # 3. latest positions → Redis, and "back online" — one pipeline for all vehicles
            vids_now = list(latest)
            pipe = self.r.pipeline(transaction=False)
            for v, f in latest.items():
                pipe.hset(tc.LAST, v, tc.dumps({k: f.get(k) for k in    # "trk:last": each van's newest position
                          ("lon", "lat", "ts", "speed_kmh", "heading", "accuracy_m", "battery")}))
                pipe.geoadd(tc.GEO, (f["lon"], f["lat"], v))         # for "nearest vehicle" questions
            for v in vids_now:
                pipe.srem(tc.OFFLINE, v)        # it reported → no longer offline
            for v in reliable_vids:
                pipe.smembers(tc.inside_key(v))
            res = pipe.execute()
            n = len(latest) * 2
            back = [v for v, removed in zip(vids_now, res[n:n + len(vids_now)]) if removed]
            before_all = dict(zip(reliable_vids, res[n + len(vids_now):]))
            for v in back:
                self.emit("vehicle_online", f"{v} is reporting again", vehicle_id=v, cur=cur)

            # 4. geofence enter / exit (names come from the in-memory cache)
            names = {gid: (name, kind, alert_on) for gid, name, kind, alert_on in self.fences}
            pipe = self.r.pipeline(transaction=False)
            for v in reliable_vids:
                start = set(before_all[v])
                state = set(start)
                for f, inside in seq[v]:        # every fix of this van, in time order
                    now_ids = set(inside)       # zones the van is in at this fix
                    for gid in now_ids - state: # in now, not before → ENTERED
                        name, kind, alert_on = inside[gid]
                        if alert_on in ("enter", "both"):
                            sev = "alert" if kind == "restricted" else "info"
                            self.emit("geofence_enter", f"{v} entered {kind} '{name}'", sev, vehicle_id=v,
                                      geofence_id=int(gid), data={"kind": kind, "at": f["ts"]}, cur=cur)
                    for gid in state - now_ids: # before, not now → LEFT
                        if gid in names:      # a deleted geofence: just forget it, no event
                            name, kind, alert_on = names[gid]
                            if alert_on in ("exit", "both"):
                                sev = "warn" if kind == "zone" else "info"
                                self.emit("geofence_exit", f"{v} left {kind} '{name}'", sev, vehicle_id=v,
                                          geofence_id=int(gid), data={"kind": kind, "at": f["ts"]}, cur=cur)
                    state = now_ids
                if state != start:
                    pipe.delete(tc.inside_key(v))
                    if state:
                        pipe.sadd(tc.inside_key(v), *state)
            pipe.execute()

            # 5. stop arrival / completion
            self.load_plan()
            for v, f in latest.items():
                self.check_stops(cur, v, f)
            self.flush_events(cur)      # all events of this batch in one database write
        self.db.commit()         # make it permanent

        # Late GPS for a day the archiver may already have written → ask it to rewrite that day.
        # (After the commit, so the archiver never re-reads the day before these fixes are saved.)
        finished = (datetime.now(timezone.utc) - timedelta(hours=tc.ARCHIVE_AFTER_H)).date() - timedelta(days=1)
        late_days = {d.isoformat() for d in (datetime.fromtimestamp(f["ts"], timezone.utc).date() for f in accepted)
                     if d <= finished}
        if late_days:
            self.r.sadd(tc.LATE_DAYS, *late_days)
            log.info("Late GPS for archived day(s) %s: flagged for re-archiving", ", ".join(sorted(late_days)))

        # 6. live update for browsers
        now = time.time()
        self.r.publish(tc.LIVE_CH, tc.dumps({"type": "positions", "vehicles": [
            {"id": v, "lon": round(f["lon"], 6), "lat": round(f["lat"], 6), "ts": f["ts"],
             "speed_kmh": f.get("speed_kmh"), "heading": f.get("heading"),
             "status": tc.vehicle_status(f, now)} for v, f in latest.items()]}))
        if bad or glitches:
            log.info("Batch: %d fixes, %d invalid, %d GPS glitches dropped", len(fixes), bad, glitches)

    def check_stops(self, cur, v, f):
        stops = self.plan.get(v) or []
        if not stops:
            return
        speed = f.get("speed_kmh") or 0
        here = [s for s in stops if s["status"] == "arrived"]
        if here:         # van is AT a stop
            s = here[0]
            if tc.haversine_m(f["lon"], f["lat"], s["lon"], s["lat"]) > tc.DEPART_RADIUS_M and tc.AUTO_COMPLETE: # drove > 120 m away
                dwell = round((f["ts"] - s["arrived_at"]) / 60, 1) if s.get("arrived_at") else None
                self.set_job_status(cur, s["job_id"], "done", v)        # → stop completed
                self.emit("stop_completed", f"{v} completed {s['name'] or s['job_id']}"
                          + (f" ({dwell} min at stop)" if dwell is not None else ""),
                          vehicle_id=v, job_id=s["job_id"], data={"dwell_min": dwell}, cur=cur)
                stops.remove(s)
                self.eta_force.add(v)
            return
        if speed >= tc.MOVING_KMH:          # still driving (≥ 5 km/h) → can't be arriving
            return
        # Check the next 3 stops: drivers do not always follow the planned order
        for i, s in enumerate(stops[:3]):    # check the next 3 stops (drivers may swap order)
            if tc.haversine_m(f["lon"], f["lat"], s["lon"], s["lat"]) <= tc.ARRIVE_RADIUS_M:    # within 60 m and stopped
                self.set_job_status(cur, s["job_id"], "arrived", v)     # → arrived
                s["status"], s["arrived_at"] = "arrived", f["ts"]
                stops.insert(0, stops.pop(i))
                self.emit("stop_arrived", f"{v} arrived at {s['name'] or s['job_id']}"
                          + (" (out of planned order)" if i else ""), vehicle_id=v, job_id=s["job_id"], cur=cur)
                self.eta_force.add(v)           # recompute this van's ETAs now
                return

    # -------------------------------------------------------------------- ETA
    def schedule_etas(self):
        now = time.time()
        vids = [v for v in self.plan if self.plan[v] and v not in self.eta_running]
        if not vids:
            return
        lasts = dict(zip(vids, self.r.hmget(tc.LAST, vids)))
        etas = dict(zip(vids, self.r.mget([tc.eta_key(v) for v in vids])))
        for v in vids:
            if not lasts.get(v):
                continue                                   # never reported: no position to start from
            last = json.loads(lasts[v])
            if tc.vehicle_status(last, now) == "offline" and v not in self.eta_force:
                continue
            prev = json.loads(etas[v]) if etas.get(v) else None
            due = (v in self.eta_force          # a stop changed (arrived/done/new plan)
                   or prev is None              # never calculated
                   or now - prev["computed_at"] > tc.ETA_INTERVAL_S     # older than 60 s
                   or tc.haversine_m(prev["from"]["lon"], prev["from"]["lat"], last["lon"], last["lat"]) > tc.ETA_MOVE_M)    # moved more than 300 m
            if due:
                self.eta_force.discard(v)
                pos = {"lon": last["lon"], "lat": last["lat"]}
                self.eta_running[v] = self.pool.submit(_eta_job, v, pos, [dict(s) for s in self.plan[v]],   
                                                       self.profiles.get(v, "auto"))

    def collect_etas(self):
        done = [v for v, fut in self.eta_running.items() if fut.done()]
        for v in done:
            fut = self.eta_running.pop(v)
            try:
                _, eta = fut.result()
            except Exception as e:
                log.warning("ETA failed for %s: %s", v, e)
                continue
            self.r.set(tc.eta_key(v), tc.dumps(eta), ex=3600)
            self.r.publish(tc.LIVE_CH, tc.dumps({"type": "eta", "vehicle_id": v, "source": eta["source"],
                                                 "stops": eta["stops"]}))
            for s in eta["stops"]:
                if s["late_s"] is not None and s["late_s"] > tc.LATE_GRACE_S and s["status"] != "arrived":
                    if self.r.sadd(tc.LATE_SENT, s["job_id"]):
                        self.emit("stop_late", f"{v} will be ~{round(s['late_s'] / 60)} min late for "
                                  f"{s['name'] or s['job_id']}", "warn", vehicle_id=v, job_id=s["job_id"],
                                  data={"late_s": s["late_s"], "eta": tc.iso(s["eta"])})

    # ---------------------------------------------------------------- offline
    def check_offline(self):
        now = time.time()
        if now - self.last_offline_check < 30:
            return
        self.last_offline_check = now
        for v, s in self.r.hgetall(tc.LAST).items():
            last = json.loads(s)
            if now - last["ts"] > tc.OFFLINE_AFTER_S and self.r.sadd(tc.OFFLINE, v):
                mins = round((now - last["ts"]) / 60)
                self.emit("vehicle_offline", f"{v} has not reported for {mins} min", "warn", vehicle_id=v)
                self.r.publish(tc.LIVE_CH, tc.dumps({"type": "positions", "vehicles": [
                    {"id": v, **{k: last[k] for k in ("lon", "lat", "ts")}, "speed_kmh": 0, "status": "offline"}]}))

    # ------------------------------------------------------------------- loop
    def run(self):
        self.connect_db()           # ① connect to PostgreSQL
        self.ensure_group()          # ② register as a reader of the queue
        log.info("Tracking worker '%s' started. Stream=%s Valhalla=%s", CONSUMER, tc.STREAM, tc.VALHALLA_URL)
        while not self.stopping:
            entries = []
            try:
                # '0' = my unacknowledged messages (after a crash), '>' = new ones
                start = "0" if self.recover else ">"
                resp = self.r.xreadgroup(tc.GROUP, CONSUMER, {tc.STREAM: start}, count=BATCH,
                                         block=None if self.recover else 1000) # ④ take up to BATCH fixes, wait max 1 s
                entries = resp[0][1] if resp else []
                if self.recover and not entries:
                    self.recover = False
                if entries:
                    self.process(entries)       # ⑤ do the work (Stage 5)
                    self.r.xack(tc.STREAM, tc.GROUP, *[eid for eid, _ in entries])      # ⑥ "done", remove from queue
                    self.recover_failures = 0
                self.load_plan()        # ⑦ which stops belong to which van right now?
                self.collect_etas()     # ⑧ pick up finished ETA calculations
                self.schedule_etas()    # ⑨ start new ETA calculations where needed (Stage 6)
                self.check_offline()    # ⑩ anyone silent for 5 min? → "offline" alert
                self.r.set(tc.HEARTBEAT, int(time.time()))           # ⑪ "I'm alive" (used by /tracking/status)
            except redis.ResponseError as e:
                if "NOGROUP" in str(e):
                    # Redis restarted without its data (or was flushed): the queue and its
                    # consumer group are gone. Recreate them and carry on.
                    log.warning("Consumer group missing (Redis restarted?) — recreating it")
                    self.ensure_group()
                    self.recover = False
                    continue
                log.exception("Redis error; retrying in 3 s")
                time.sleep(3)
            except (psycopg2.Error, redis.ConnectionError) as e:
                log.error("Connection problem: %s — retrying in 3 s (messages stay in the stream)", e)
                time.sleep(3)
                self.recover = True
                try:
                    self.connect_db()
                except Exception as e2:
                    log.error("Reconnect failed: %s", e2)
            except Exception:
                self.ev_buffer = None
                log.exception("Unexpected error; retrying in 3 s")
                try:
                    self.db.rollback()
                except Exception:
                    pass
                if self.recover and entries:
                    self.recover_failures += 1
                    if self.recover_failures >= 3:     # poison batch: skip it so the queue keeps moving
                        log.error("Skipping %d messages that failed 3 times (first id %s)",
                                  len(entries), entries[0][0])
                        self.r.xack(tc.STREAM, tc.GROUP, *[eid for eid, _ in entries])
                        self.recover_failures = 0
                time.sleep(3)
                self.recover = True
        self.pool.shutdown(wait=False)
        log.info("Worker stopped")


if __name__ == "__main__":
    w = Worker()
    signal.signal(signal.SIGTERM, lambda *_: setattr(w, "stopping", True))
    signal.signal(signal.SIGINT, lambda *_: setattr(w, "stopping", True))
    w.run()
