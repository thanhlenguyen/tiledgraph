"""
GeoRouting Lab — tracking.py
============================
Phase 1 (real-time tracking) + Phase 4 (geofences, ETA, dynamic re-planning).
FastAPI router mounted at /tracking (browser calls /api/tracking/...).

  ┌─────────────────────────────────────┬────────────────────────────────────────────┐
  │ Endpoint                            │ Purpose                                    │
  ├─────────────────────────────────────┼────────────────────────────────────────────┤
  │ POST /tracking/positions            │ GPS from your driver app / trackers (batch)│
  │ GET|POST /tracking/osmand           │ GPS from Traccar Client / OsmAnd phone apps│
  │ GET  /tracking/stream               │ Live updates for the map (Server-Sent Ev.) │
  │ GET  /tracking/fleet                │ All vehicles: position, status, next ETA   │
  │ GET  /tracking/vehicles/{id}        │ One vehicle: stops + ETAs, trail, events   │
  │ POST /tracking/vehicles             │ Create / update vehicles                   │
  │ GET|POST|DELETE /tracking/geofences │ Geofences                                  │
  │ GET|POST /tracking/jobs             │ Deliveries to make; POST …/{id}/status     │
  │ POST /tracking/replan               │ New DRAFT plan from current positions      │
  │ POST /tracking/plans/{id}/approve   │ Dispatcher approves → becomes active       │
  │ GET  /tracking/events               │ Alerts and activity                        │
  │ GET  /tracking/stats/hourly         │ Hourly activity per vehicle (TimescaleDB)  │
  │ GET  /tracking/status               │ Health: queue, worker heartbeat            │
  └─────────────────────────────────────┴────────────────────────────────────────────┘

The heavy, continuous work (geofences, stop detection, ETAs) runs in
tracking_worker.py. This file only accepts data, answers questions and plans.
"""
import asyncio
import json
from urllib.parse import parse_qs
import logging
import os
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import redis.asyncio as aioredis
from fastapi import APIRouter, Body, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from psycopg2.extras import RealDictCursor, execute_values
from pydantic import BaseModel, Field, ValidationError

import app as core
import tracking_common as tc

logger = logging.getLogger("georouting.tracking")
router = APIRouter(prefix="/tracking", tags=["Tracking"])

LOCAL_TZ = ZoneInfo(os.getenv("TRACKING_TZ", "Asia/Riyadh"))
VEHICLE_COLORS = ["#f43f5e", "#22d3ee", "#facc15", "#818cf8", "#4ade80",
                  "#fb923c", "#e879f9", "#86efac", "#f9a8d4", "#fde68a"]

_redis: aioredis.Redis | None = None


def R() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.Redis.from_url(tc.REDIS_URL, decode_responses=True)
    return _redis


def local_hm(ts) -> str | None:
    return datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%H:%M") if ts else None


def color_for(vid: str) -> str:
    return VEHICLE_COLORS[sum(map(ord, vid)) % len(VEHICLE_COLORS)]


# =============================================================================
# DATABASE + AUTH HELPERS
# =============================================================================

def _q_sync(sql, params=None, many=False, template=None):
    with core.db_connection() as conn:
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                if many:
                    # template gives every column an explicit type: a column that is NULL in
                    # every row would otherwise have no type and PostgreSQL rejects the query
                    execute_values(cur, sql, params, template=template)
                else:
                    cur.execute(sql, params or {})
                rows = cur.fetchall() if cur.description else []
            conn.commit()
            return rows
        except Exception:
            conn.rollback()
            raise


async def q(sql, params=None, many=False, template=None) -> list[dict]:
    try:
        return await asyncio.to_thread(_q_sync, sql, params, many, template)
    except RuntimeError as e:
        raise HTTPException(503, f"Database unavailable: {e}")


def require_device(key: str | None):
    if tc.INGEST_KEY and key != tc.INGEST_KEY:
        raise HTTPException(401, "Device key missing or wrong. Put it in the URL "
                                 "(/api/tracking/osmand/<key> or ?key=<key>) or header X-Device-Key.")


def require_dispatcher(key: str | None):
    if tc.DISPATCH_KEY and key != tc.DISPATCH_KEY:
        raise HTTPException(401, "Dispatcher key required (header X-Dispatch-Key).")


async def emit(type_, message, severity="info", vehicle_id=None, job_id=None, data=None):
    """Same as the worker's emit: save the event and push it to browsers."""
    rows = await q("""INSERT INTO tracking.events (type, severity, vehicle_id, job_id, message, data)
                      VALUES (%(t)s, %(s)s, %(v)s, %(j)s, %(m)s, %(d)s) RETURNING id, ts""",
                   {"t": type_, "s": severity, "v": vehicle_id, "j": job_id, "m": message,
                    "d": json.dumps(data) if data else None})
    ev = {"id": rows[0]["id"], "ts": rows[0]["ts"].isoformat(), "type": type_, "severity": severity,
          "vehicle_id": vehicle_id, "job_id": job_id, "message": message, "data": data}
    await R().publish(tc.LIVE_CH, tc.dumps({"type": "event", "event": ev}))
    return ev


# =============================================================================
# 1. INGEST — GPS in. Validates, puts on the Redis Stream, returns immediately.
# =============================================================================

class Fix(BaseModel):
    vehicle_id: str = Field(..., min_length=1, max_length=64)
    lon: float = Field(..., ge=-180, le=180)
    lat: float = Field(..., ge=-90, le=90)
    ts: float | str | None = None                     # unix s / ms or ISO-8601; default = now
    speed_kmh: float | None = Field(None, ge=0, le=400)
    heading: float | None = Field(None, ge=0, le=360)
    accuracy_m: float | None = Field(None, ge=0)
    battery: float | None = Field(None, ge=0, le=100)


class FixBatch(BaseModel):
    positions: list[Fix] = Field(..., min_length=1, max_length=1000)


# New device ids register themselves as vehicles on their first fix (TRACKING_AUTO_REGISTER=0 to
# switch off and only accept vehicles created in advance via POST /tracking/vehicles).
AUTO_REGISTER = os.getenv("TRACKING_AUTO_REGISTER", "1") == "1"
KNOWN_VEHICLES = "trk:known_vehicles"          # Redis set: ids already registered


async def _register_new_devices(ids: set[str]) -> None:
    r = R()
    pipe = r.pipeline()
    order = sorted(ids)
    for vid in order:
        pipe.sadd(KNOWN_VEHICLES, vid)
    new = [vid for vid, added in zip(order, await pipe.execute()) if added]
    if not new:
        return
    # ON CONFLICT DO NOTHING: an existing vehicle (also a deliberately deactivated one) stays as it is
    await q("""INSERT INTO tracking.vehicles (id, name)
               SELECT v, v FROM unnest(%(ids)s::text[]) AS v
               ON CONFLICT (id) DO NOTHING""", {"ids": new})
    logger.info("New GPS device(s) registered as vehicles: %s", ", ".join(new))
    await r.publish(tc.LIVE_CH, tc.dumps({"type": "vehicles_changed"}))


async def _enqueue(fixes: list[Fix]) -> int:
    now = tc.now_ts()
    pipe = R().pipeline()           # ① collect Redis commands, send them together
    n = 0
    for f in fixes:
        try:
            ts = tc.parse_ts(f.ts)      # ② accepts seconds, milliseconds or "2026-…Z"
        except (ValueError, TypeError):
            logger.warning("Unreadable timestamp %r from %s: using server time", f.ts, f.vehicle_id)
            ts = now
        if ts > now + 120:                   # device clock in the future → use server time
            ts = now
        d = f.model_dump()
        d["ts"] = ts
        pipe.xadd(tc.STREAM, {"d": tc.dumps(d)}, maxlen=tc.STREAM_MAXLEN, approximate=True)
        n += 1
    await pipe.execute()            # ⑤ one trip to Redis for the whole batch
    if AUTO_REGISTER:
        await _register_new_devices({f.vehicle_id for f in fixes})      # ⑥ new ID? create the vehicle
    return n


@router.post("/positions")
async def ingest_positions(batch: FixBatch, x_device_key: str | None = Header(None), key: str | None = None):
    """
    Body: {"positions": [{"vehicle_id": "V1", "lon": 46.68, "lat": 24.71,
                          "ts": "2026-10-26T08:00:00Z", "speed_kmh": 32, "heading": 90}]}
    Phones should buffer fixes while offline and send them in batches.
    """
    require_device(x_device_key or key)     # ① if TRACKING_INGEST_KEY is set, check the device key
    return {"accepted": await _enqueue(batch.positions)}


def _bad_device_request(request: Request, reason: str):
    """Reject, and log why: `docker compose logs routing-api` shows what the phone sent wrong."""
    logger.warning("GPS from %s rejected: %s (url: %s)", request.client.host if request.client else "?",
                   reason, str(request.url)[:200])
    raise HTTPException(400, reason)


def _num(v, lo=None, hi=None):
    """Number or None. Phones send -1 (or nothing) for 'unknown' speed, heading, battery."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if (lo is not None and x < lo) or (hi is not None and x > hi):
        return None
    return x


def _fix_from_json(device_id, loc: dict) -> "Fix":
    c = loc.get("coords") or {}
    battery = _num((loc.get("battery") or {}).get("level"), 0, 1)
    speed_ms = _num(c.get("speed"), 0)
    return Fix(vehicle_id=device_id, lat=c.get("latitude"), lon=c.get("longitude"), ts=loc.get("timestamp"),
               speed_kmh=speed_ms * 3.6 if speed_ms is not None else None,
               heading=_num(c.get("heading"), 0, 360), accuracy_m=_num(c.get("accuracy"), 0),
               battery=battery * 100 if battery is not None else None)


def _fix_from_params(p: dict) -> "Fix":
    speed_knots = _num(p.get("speed"), 0)
    return Fix(vehicle_id=p.get("id") or p.get("deviceid"), lat=p.get("lat"), lon=p.get("lon"),
               ts=p.get("timestamp"),
               speed_kmh=speed_knots * 1.852 if speed_knots is not None else None,     # knots → km/h
               heading=_num(p.get("bearing") or p.get("heading"), 0, 360),
               accuracy_m=_num(p.get("accuracy"), 0), battery=_num(p.get("batt"), 0, 100))


@router.api_route("/osmand", methods=["GET", "POST"])
@router.api_route("/osmand/{path_key}", methods=["GET", "POST"])
async def ingest_osmand(request: Request, path_key: str | None = None):
    """
    GPS from the free Traccar Client app (Android/iOS), OsmAnd protocol. In the app:
      Server URL         http://<server>:3001/api/tracking/osmand
                         (with TRACKING_INGEST_KEY set: .../api/tracking/osmand/<key>)
      Device identifier  the vehicle id, e.g. TRUCK-12 (registered automatically on first fix)
    Both app generations are supported:
      classic: GET or POST with ?id=..&lat=..&lon=..&timestamp=..&speed=<knots>&bearing=..&accuracy=..&batt=..
      new:     POST JSON {"device_id", "location": {timestamp, coords{latitude, longitude, speed m/s,
               heading, accuracy}, battery{level 0-1}}}; "location" may be a list (offline backlog)
    """
    p = dict(request.query_params)
    require_device(path_key or p.get("key") or request.headers.get("x-device-key"))
    body = await request.body()
    try:
        if body.strip().startswith(b"{"):                              # new app: JSON
            try:
                data = json.loads(body)
            except ValueError:
                _bad_device_request(request, "Body is not valid JSON")
            device_id = data.get("device_id") or p.get("id")
            locs = data.get("location") or data.get("locations") or []
            locs = locs if isinstance(locs, list) else [locs]
            if not device_id:
                _bad_device_request(request, "No device identifier: set 'Device identifier' in the app")
            if not locs:
                _bad_device_request(request, "No location in the request")
            fixes = [_fix_from_json(str(device_id), loc) for loc in locs]
        else:                                                          # classic app: parameters
            if body:                                                   # POST form body (no extra package needed)
                p.update({k: v[-1] for k, v in parse_qs(body.decode("utf-8", "replace")).items()})
            if not (p.get("id") or p.get("deviceid")):
                _bad_device_request(request, "No device identifier: set 'Device identifier' in the app")
            if not (p.get("lat") and p.get("lon")):
                _bad_device_request(request, "No position (lat/lon) in the request")
            fixes = [_fix_from_params(p)]
    except ValidationError as e:
        _bad_device_request(request, "Invalid position: " + "; ".join(
            f"{'.'.join(map(str, err['loc']))} {err['msg']}" for err in e.errors()[:3]))
    return {"accepted": await _enqueue(fixes)}


# =============================================================================
# 2. LIVE STREAM (Server-Sent Events)
# =============================================================================

@router.get("/stream")
async def stream(request: Request):
    """
    One long HTTP response. Each line "data: {...}" is one update:
      {"type": "snapshot", ...fleet}     first message
      {"type": "positions", "vehicles": [...]}
      {"type": "eta", "vehicle_id", "stops": [...]}
      {"type": "event", "event": {...}}
      {"type": "job", "job_id", "status"}   /   {"type": "plan", "plan_id"}
    The browser's EventSource reconnects by itself if the connection drops.
    """
    async def gen():
        pubsub = R().pubsub()
        await pubsub.subscribe(tc.LIVE_CH)       # ① listen to Redis channel "trk:live"
        try:
            yield "retry: 3000\n\n"
            yield f"data: {tc.dumps({'type': 'snapshot', **(await fleet())})}\n\n"   # ② first: all vans now
            last_ping = time.time()
            while not await request.is_disconnected():      # ③ until the browser closes
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)  # ④ wait up to 1 s for news
                if msg:
                    yield f"data: {msg['data']}\n\n"            # ⑤ pass it straight to the browser
                elif time.time() - last_ping > 15:
                    yield ": ping\n\n"                     # keeps proxies from closing the connection # ⑥ "still here", so nginx doesn't hang up
                    last_ping = time.time()
        finally:
            await pubsub.unsubscribe(tc.LIVE_CH)
            await pubsub.aclose()

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# =============================================================================
# 3. FLEET STATE
# =============================================================================

async def _lasts_and_etas(vids: list[str]):
    if not vids:
        return {}, {}
    r = R()
    lasts = await r.hmget(tc.LAST, vids)
    etas = await r.mget([tc.eta_key(v) for v in vids])
    return ({v: json.loads(s) for v, s in zip(vids, lasts) if s},
            {v: json.loads(s) for v, s in zip(vids, etas) if s})


@router.get("/fleet")
async def fleet():
    vehicles = await q("""SELECT v.id, v.name, v.capacity, ST_X(v.depot) AS depot_lon, ST_Y(v.depot) AS depot_lat,
                                 (SELECT COUNT(*) FROM tracking.jobs j
                                  WHERE j.assigned_vehicle = v.id AND j.status IN ('assigned', 'arrived'))::int AS open_stops
                          FROM tracking.vehicles v WHERE v.active ORDER BY v.id""")
    lasts, etas = await _lasts_and_etas([v["id"] for v in vehicles])
    unavailable = await R().smembers(tc.UNAVAILABLE)
    now = tc.now_ts()
    out, counts = [], {"moving": 0, "stopped": 0, "offline": 0, "unknown": 0}
    late_total = 0
    for v in vehicles:
        last, eta = lasts.get(v["id"]), etas.get(v["id"])
        status = tc.vehicle_status(last, now)
        counts[status] += 1
        stops = (eta or {}).get("stops", [])
        late = sum(1 for s in stops if (s["late_s"] or 0) > tc.LATE_GRACE_S)
        late_total += late
        nxt = stops[0] if stops else None
        out.append({
            "id": v["id"], "name": v["name"], "color": color_for(v["id"]), "status": status,
            "available": v["id"] not in unavailable,
            "lon": last and last["lon"], "lat": last and last["lat"], "ts": last and last["ts"],
            "age_s": round(now - last["ts"]) if last else None,
            "speed_kmh": last and last.get("speed_kmh"), "heading": last and last.get("heading"),
            "battery": last and last.get("battery"),
            "open_stops": v["open_stops"], "late_stops": late,
            "next_stop": nxt and {"job_id": nxt["job_id"], "name": nxt["name"], "eta": nxt["eta"],
                                  "eta_local": local_hm(nxt["eta"]), "late_s": nxt["late_s"],
                                  "status": nxt["status"]},
            "eta_source": eta and eta.get("source"),
        })
    out.sort(key=lambda x: (-x["late_stops"], x["status"] != "moving", x["id"]))
    return {"summary": {"vehicles": len(out), **counts, "late_stops": late_total}, "vehicles": out,
            "server_time": now}


@router.get("/vehicles/{vehicle_id}")
async def vehicle_details(vehicle_id: str, trail_minutes: int = Query(60, ge=1, le=1440)):
    lasts, etas = await _lasts_and_etas([vehicle_id])
    last, eta = lasts.get(vehicle_id), etas.get(vehicle_id) or {}
    trail = await q("""SELECT ST_X(geom) AS lon, ST_Y(geom) AS lat FROM tracking.positions
                       WHERE vehicle_id = %(v)s AND ts > now() - make_interval(mins => %(m)s)
                       ORDER BY ts""", {"v": vehicle_id, "m": trail_minutes})
    events = await q("""SELECT id, ts, type, severity, message FROM tracking.events
                        WHERE vehicle_id = %(v)s ORDER BY ts DESC LIMIT 10""", {"v": vehicle_id})
    stops = [{**s, "eta_local": local_hm(s["eta"])} for s in eta.get("stops", [])]
    return {"id": vehicle_id, "color": color_for(vehicle_id), "status": tc.vehicle_status(last),
            "available": not await R().sismember(tc.UNAVAILABLE, vehicle_id),
            "last": last, "stops": stops, "eta_source": eta.get("source"),
            "eta_computed_at": eta.get("computed_at"),
            "remaining_route": eta.get("route", []),
            "trail": tc.thin([[p["lon"], p["lat"]] for p in trail], 800),
            "events": [{**e, "ts": e["ts"].isoformat()} for e in events]}


class VehicleIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str | None = None
    depot: dict | None = None                 # {"lon", "lat"}
    capacity: int = Field(100, ge=1)
    profile: str = Field("auto", pattern="^(auto|bicycle|pedestrian|truck|motorcycle)$")
    active: bool = True


@router.post("/vehicles")
async def upsert_vehicles(vehicles: list[VehicleIn], x_dispatch_key: str | None = Header(None)):
    require_dispatcher(x_dispatch_key)
    rows = [(v.id, v.name, v.depot and v.depot["lon"], v.depot and v.depot["lat"], v.capacity, v.profile, v.active)
            for v in vehicles]
    await q("""INSERT INTO tracking.vehicles (id, name, depot, capacity, profile, active)
               SELECT v.id, v.name, CASE WHEN v.lon IS NULL THEN NULL ELSE ST_SetSRID(ST_MakePoint(v.lon, v.lat), 4326) END,
                      v.cap, v.prof, v.act
               FROM (VALUES %s) AS v(id, name, lon, lat, cap, prof, act)
               ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, depot = COALESCE(EXCLUDED.depot, tracking.vehicles.depot),
                   capacity = EXCLUDED.capacity, profile = EXCLUDED.profile, active = EXCLUDED.active""",
            rows, many=True, template="(%s, %s::text, %s::float8, %s::float8, %s::int, %s::text, %s::bool)")
    await R().incr(tc.PLAN_VERSION)
    # Open Fleet tabs reload their vehicle list (new vans show up before their first GPS)
    await R().publish(tc.LIVE_CH, tc.dumps({"type": "vehicles_changed"}))
    return {"upserted": len(rows)}


# =============================================================================
# 4. GEOFENCES
# =============================================================================

class GeofenceIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    kind: str = Field("zone", pattern="^(depot|customer|restricted|zone)$")
    alert_on: str | None = Field(None, pattern="^(enter|exit|both|none)$")
    center: dict | None = None                # circle: {"lon","lat"} + radius_m
    radius_m: float | None = Field(None, ge=10, le=50_000)
    geometry: dict | None = None              # or any GeoJSON Polygon / MultiPolygon


DEFAULT_ALERT = {"restricted": "enter", "zone": "exit", "depot": "both", "customer": "both"}


@router.get("/geofences")
async def list_geofences():
    rows = await q("""SELECT id, name, kind, alert_on, ST_AsGeoJSON(geom, 6)::json AS g
                      FROM tracking.geofences WHERE active ORDER BY id""")
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "id": r["id"], "geometry": r["g"],
         "properties": {"id": r["id"], "name": r["name"], "kind": r["kind"], "alert_on": r["alert_on"]}}
        for r in rows]}


@router.post("/geofences")
async def create_geofence(g: GeofenceIn, x_dispatch_key: str | None = Header(None)):
    require_dispatcher(x_dispatch_key)
    alert = g.alert_on or DEFAULT_ALERT[g.kind]
    if g.center and g.radius_m:
        geom_sql = "ST_Multi(ST_Buffer(ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)::geography, %(r)s)::geometry)"
        p = {"lon": float(g.center["lon"]), "lat": float(g.center["lat"]), "r": g.radius_m}
    elif g.geometry:
        geom_sql = "ST_Multi(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%(gj)s), 4326)))"
        p = {"gj": json.dumps(g.geometry)}
    else:
        raise HTTPException(400, "Give center + radius_m, or a GeoJSON geometry.")
    rows = await q(f"""INSERT INTO tracking.geofences (name, kind, alert_on, geom)
                       VALUES (%(name)s, %(kind)s, %(alert)s, {geom_sql}) RETURNING id""",
                   {**p, "name": g.name, "kind": g.kind, "alert": alert})
    await R().incr(tc.GEOFENCE_VERSION)          # worker reloads its in-memory geofences now
    return {"id": rows[0]["id"], "alert_on": alert}


@router.delete("/geofences/{gid}")
async def delete_geofence(gid: int, x_dispatch_key: str | None = Header(None)):
    require_dispatcher(x_dispatch_key)
    await q("UPDATE tracking.geofences SET active = false WHERE id = %(id)s", {"id": gid})
    await R().incr(tc.GEOFENCE_VERSION)
    return {"deleted": gid}


# =============================================================================
# 5. JOBS
# =============================================================================

class JobIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str | None = None
    lon: float = Field(..., ge=-180, le=180)
    lat: float = Field(..., ge=-90, le=90)
    service_s: int = Field(120, ge=0, le=7200)
    demand: int = Field(1, ge=0)
    tw_start: str | float | None = None
    tw_end: str | float | None = None


@router.post("/jobs")
async def upsert_jobs(jobs: list[JobIn], x_dispatch_key: str | None = Header(None)):
    """New jobs start as 'pending'. They are routed at the next re-plan."""
    require_dispatcher(x_dispatch_key)
    rows = [(j.id, j.name, j.lon, j.lat, j.service_s, j.demand,
             tc.parse_ts(j.tw_start) if j.tw_start else None, tc.parse_ts(j.tw_end) if j.tw_end else None)
            for j in jobs]
    await q("""INSERT INTO tracking.jobs (id, name, geom, service_s, demand, tw_start, tw_end)
               SELECT v.id, v.name, ST_SetSRID(ST_MakePoint(v.lon, v.lat), 4326), v.svc, v.dem,
                      to_timestamp(v.tws), to_timestamp(v.twe)
               FROM (VALUES %s) AS v(id, name, lon, lat, svc, dem, tws, twe)
               ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, geom = EXCLUDED.geom,
                   service_s = EXCLUDED.service_s, demand = EXCLUDED.demand,
                   tw_start = EXCLUDED.tw_start, tw_end = EXCLUDED.tw_end""",
            rows, many=True, template="(%s, %s::text, %s::float8, %s::float8, %s::int, %s::int, %s::float8, %s::float8)")
    await R().publish(tc.LIVE_CH, tc.dumps({"type": "jobs_changed"}))
    return {"upserted": len(rows)}


@router.get("/jobs")
async def list_jobs(scope: str = Query("open", pattern="^(open|today|all)$")):
    where = {"open": "status IN ('pending', 'assigned', 'arrived')",
             # today: open jobs + those finished in the last 24 h (cancelled ones are not shown)
             "today": "status <> 'cancelled' AND (created_at > now() - interval '24 hours' "
                      "OR status IN ('pending', 'assigned', 'arrived'))",
             "all": "true"}[scope]
    rows = await q(f"""SELECT id, name, status, assigned_vehicle, service_s, demand,
                              EXTRACT(EPOCH FROM tw_end)::float AS tw_end, ST_X(geom) AS lon, ST_Y(geom) AS lat
                       FROM tracking.jobs WHERE {where} ORDER BY id LIMIT 5000""")
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
         "properties": {k: r[k] for k in ("id", "name", "status", "assigned_vehicle", "tw_end")}}
        for r in rows]}


class JobStatusIn(BaseModel):
    status: str = Field(..., pattern="^(done|failed|cancelled|pending)$")
    note: str | None = Field(None, max_length=500)


@router.post("/jobs/{job_id}/status")
async def set_job_status(job_id: str, body: JobStatusIn, x_device_key: str | None = Header(None),
                         x_dispatch_key: str | None = Header(None)):
    """Driver app (device key) or dispatcher (dispatch key) closes a stop."""
    if tc.INGEST_KEY or tc.DISPATCH_KEY:
        if not ((tc.INGEST_KEY and x_device_key == tc.INGEST_KEY) or
                (tc.DISPATCH_KEY and x_dispatch_key == tc.DISPATCH_KEY)):
            raise HTTPException(401, "Device or dispatcher key required.")
    rows = await q("""UPDATE tracking.jobs SET status = %(s)s,
                          done_at = CASE WHEN %(s)s IN ('done', 'failed') THEN now() ELSE done_at END
                      WHERE id = %(id)s RETURNING assigned_vehicle, name""", {"s": body.status, "id": job_id})
    if not rows:
        raise HTTPException(404, "Job not found")
    vid = rows[0]["assigned_vehicle"]
    await R().incr(tc.PLAN_VERSION)
    await R().publish(tc.LIVE_CH, tc.dumps({"type": "job", "job_id": job_id, "status": body.status, "vehicle_id": vid}))
    await emit("job_status", f"{rows[0]['name'] or job_id} marked {body.status}" + (f": {body.note}" if body.note else ""),
               "warn" if body.status == "failed" else "info", vehicle_id=vid, job_id=job_id)
    return {"job_id": job_id, "status": body.status}


# =============================================================================
# 6. DYNAMIC RE-PLANNING (VROOM from where vehicles are NOW)
# =============================================================================

# Vehicles farther than this from every open stop are left out of a plan (another city,
# a phone left on during a trip): one faraway vehicle would make the whole plan fail.
REPLAN_MAX_KM = float(os.getenv("TRACKING_REPLAN_MAX_KM", "150"))


class ReplanIn(BaseModel):
    exclude_vehicles: list[str] = []          # broken down, off shift, …
    include_vehicles: list[str] = []          # bring back vehicles marked unavailable
    only_vehicles: list[str] = []             # plan with these vehicles only (empty = all available)
    reason: str | None = Field(None, max_length=300)


async def replan(req: ReplanIn) -> dict:
    now = tc.now_ts()
    vehicles = await q("""SELECT id, capacity, profile, ST_X(depot) AS dlon, ST_Y(depot) AS dlat
                          FROM tracking.vehicles WHERE active ORDER BY id""")
    # Vehicles left out of an approved plan stay out until made available again
    unavailable = await R().smembers(tc.UNAVAILABLE)
    excluded = (set(req.exclude_vehicles) | unavailable) - set(req.include_vehicles)
    lasts, etas = await _lasts_and_etas([v["id"] for v in vehicles])        # current positions from Redis

    # Jobs: everything not finished (loaded first: vehicles are chosen by distance to them)
    jobs = await q("""SELECT id, name, status, assigned_vehicle, service_s, demand,
                             EXTRACT(EPOCH FROM tw_start)::float AS tws, EXTRACT(EPOCH FROM tw_end)::float AS twe,
                             ST_X(geom) AS lon, ST_Y(geom) AS lat
                      FROM tracking.jobs WHERE status IN ('pending', 'assigned', 'arrived')""")
    if not jobs:
        raise HTTPException(400, "No open jobs to plan.")

    def km_to_nearest_job(pt) -> float:
        return min(tc.haversine_m(pt[0], pt[1], j["lon"], j["lat"]) for j in jobs) / 1000

    # Vehicles: start where they are now (or at the depot), end at the depot
    only = set(req.only_vehicles)
    vroom_vehicles, vmap, skipped, far_away = [], {}, [], []
    for v in vehicles:
        if v["id"] in excluded or (only and v["id"] not in only):
            continue
        last = lasts.get(v["id"])
        live = last and tc.vehicle_status(last, now) != "offline"
        start = [last["lon"], last["lat"]] if live else ([v["dlon"], v["dlat"]] if v["dlon"] is not None else None) # live position, or the depot
        if start is None:
            skipped.append(v["id"])
            continue
        end = [v["dlon"], v["dlat"]] if v["dlon"] is not None else start    # finish at the depot
        km = max(km_to_nearest_job(start), km_to_nearest_job(end))
        if km > REPLAN_MAX_KM:      # more than 150 km from every stop?
            far_away.append({"vehicle_id": v["id"], "km": round(km)})
            continue            # leave it out (e.g. a test phone in another city)
        idx = len(vroom_vehicles) + 1
        vmap[idx] = v["id"]
        vroom_vehicles.append({"id": idx, "description": v["id"], "start": start, "end": end,
                               "capacity": [v["capacity"]], "profile": v["profile"] or "auto"})
    if not vroom_vehicles:
        detail = "No vehicle available near the open stops."
        if far_away:
            detail += f" Left out (more than {REPLAN_MAX_KM:.0f} km away): " + ", ".join(
                f"{f['vehicle_id']} ({f['km']:,} km)" for f in far_away[:5]) + "."
        if skipped:
            detail += " No position or depot: " + ", ".join(skipped[:5]) + "."
        raise HTTPException(400, detail)

    # A stop a vehicle is standing at stays with that vehicle.
    usable = set(vmap.values())
    pinned = [j for j in jobs if j["status"] == "arrived" and j["assigned_vehicle"] in usable]      # a van is AT this stop → it keeps it
    pinned_ids = {j["id"] for j in pinned}
    open_jobs = [j for j in jobs if j["id"] not in pinned_ids]

    jmap, vroom_jobs, already_late = {}, [], []
    for k, j in enumerate(open_jobs, start=1):
        jmap[k] = j
        job = {"id": k, "description": j["id"], "location": [j["lon"], j["lat"]],
               "service": j["service_s"], "delivery": [j["demand"]]}    # where, how long, how many parcels
        if j["twe"]:
            a, b = max(0, (j["tws"] or now) - now), j["twe"] - now
            if b > 0 and a < b:
                job["time_windows"] = [[int(a), int(b)]]    # "deliver between a and b seconds from now"
            else:
                already_late.append(j["id"])          # window already passed: plan it, it will be late
        vroom_jobs.append(job)

    try:
        result = await core._forward("POST", tc.VROOM_URL,
                                     {"vehicles": vroom_vehicles, "jobs": vroom_jobs, "options": {"g": True}}) \
            if vroom_jobs else {"routes": [], "unassigned": [], "summary": {}}
    except HTTPException as e:
        if "exceeds the max distance" in str(e.detail):
            raise HTTPException(400, "Some open stops are too far apart for one plan (the routing engine allows "
                                     "up to 400 km between points). Cancel or plan the distant stops separately.")
        raise

    # Build the draft
    stops, geometry, per_vehicle = [], {}, []
    late_after = 0
    for p in pinned:                                   # seq 0: where the vehicle is right now
        stops.append((p["assigned_vehicle"], 0, p["id"], now))
    for route in result.get("routes", []):
        vid = vmap[route["vehicle"]]         # VROOM's van number → real van ID
        seq = 0
        job_steps = [s for s in route.get("steps", []) if s.get("type") == "job"]
        for s in job_steps:
            seq += 1
            j = jmap[s["id"]]
            arrival = now + s.get("arrival", 0)     # VROOM's planned arrival time
            stops.append((vid, seq, j["id"], arrival))  # van, order, stop, arrival
            if j["twe"] and arrival > j["twe"] + tc.LATE_GRACE_S:
                late_after += 1         # count stops that will still be late
        if route.get("geometry"):
            geometry[vid] = tc.thin(tc.decode_polyline6(route["geometry"]), 600)
        per_vehicle.append({"vehicle_id": vid, "stops": len(job_steps),
                            "duration_min": round(route.get("duration", 0) / 60),
                            "distance_km": round(route.get("distance", 0) / 1000, 1)})
    unassigned = [jmap[u["id"]]["id"] for u in result.get("unassigned", [])]

    # Compare with the plan running now
    late_before = sum(1 for e in etas.values() for s in e.get("stops", []) if (s["late_s"] or 0) > tc.LATE_GRACE_S)
    current = {j["id"]: j["assigned_vehicle"] for j in jobs}
    moved = sum(1 for vid, _, jid, _ in stops if current.get(jid) and current[jid] != vid)
    newly = sum(1 for vid, _, jid, _ in stops if not current.get(jid))
    summary = {
        "vehicles_used": len(vroom_vehicles), "excluded": sorted(excluded), "skipped_no_position": skipped,
        "left_out_far_away": far_away,
        "jobs_planned": len(stops), "unassigned": unassigned, "already_late_windows": already_late,
        "late_before": late_before, "late_after": late_after, "jobs_moved_between_vehicles": moved,
        "new_jobs_added": newly,
        "total_drive_min": round(sum(r.get("duration", 0) for r in result.get("routes", [])) / 60),
        "per_vehicle": per_vehicle,
    }
    plan = await q("""INSERT INTO tracking.plans (status, reason, summary, geometry)
                      VALUES ('draft', %(r)s, %(s)s, %(g)s) RETURNING id""",
                   {"r": req.reason or ("Re-plan without " + ", ".join(sorted(excluded)) if excluded else "Re-plan"),
                    "s": json.dumps(summary), "g": json.dumps(geometry)})
    pid = plan[0]["id"]
    if stops:
        await q("""INSERT INTO tracking.plan_stops (plan_id, vehicle_id, seq, job_id, planned_arrival)
                   SELECT v.pid, v.vid, v.seq, v.jid, to_timestamp(v.arr)
                   FROM (VALUES %s) AS v(pid, vid, seq, jid, arr)""",
                [(pid, v, s, j, a) for v, s, j, a in stops], many=True,
                template="(%s::int, %s::text, %s::int, %s::text, %s::float8)")
    return {"plan_id": pid, "summary": summary, "layers": await _plan_layers(pid)}


async def _plan_layers(pid: int) -> list:
    plan = await q("SELECT geometry FROM tracking.plans WHERE id = %(p)s", {"p": pid})
    stops = await q("""SELECT ps.vehicle_id, ps.seq, j.id, j.name, ST_X(j.geom) AS lon, ST_Y(j.geom) AS lat,
                              EXTRACT(EPOCH FROM ps.planned_arrival)::float AS arr
                       FROM tracking.plan_stops ps JOIN tracking.jobs j ON j.id = ps.job_id
                       WHERE ps.plan_id = %(p)s ORDER BY ps.vehicle_id, ps.seq""", {"p": pid})
    geometry = (plan[0]["geometry"] if plan else None) or {}
    lines = [{"type": "Feature", "geometry": {"type": "LineString", "coordinates": c},
              "properties": {"vehicle_id": v, "color": color_for(v)}} for v, c in geometry.items() if len(c) > 1]
    pts = [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [s["lon"], s["lat"]]},
            "properties": {"label": str(s["seq"]), "color": color_for(s["vehicle_id"]),
                           "title": f"{s['vehicle_id']} #{s['seq']} · {s['name'] or s['id']} · ETA {local_hm(s['arr'])}"}}
           for s in stops]
    return [{"kind": "line", "label": "Draft routes", "color": "#a855f7", "dashed": True,
             "geojson": {"type": "FeatureCollection", "features": lines}},
            {"kind": "points", "label": "Draft stops", "color": "#a855f7",
             "geojson": {"type": "FeatureCollection", "features": pts}}]


@router.post("/replan")
async def ep_replan(req: ReplanIn):
    """Creates a DRAFT only. Nothing changes for drivers until /plans/{id}/approve."""
    return await replan(req)


class AvailabilityIn(BaseModel):
    available: bool


@router.post("/vehicles/{vehicle_id}/availability")
async def set_availability(vehicle_id: str, body: AvailabilityIn, x_dispatch_key: str | None = Header(None)):
    """Unavailable vehicles are still tracked but left out of re-planning."""
    require_dispatcher(x_dispatch_key)
    if body.available:
        await R().srem(tc.UNAVAILABLE, vehicle_id)
    else:
        await R().sadd(tc.UNAVAILABLE, vehicle_id)
    await emit("vehicle_availability", f"{vehicle_id} is {'available' if body.available else 'unavailable'} for planning",
               vehicle_id=vehicle_id)
    await R().publish(tc.LIVE_CH, tc.dumps({"type": "availability", "vehicle_id": vehicle_id,
                                            "available": body.available}))
    return {"vehicle_id": vehicle_id, "available": body.available}


@router.get("/plans/{plan_id}")
async def get_plan(plan_id: int):
    rows = await q("SELECT id, status, reason, summary, created_at, approved_at FROM tracking.plans WHERE id = %(p)s",
                   {"p": plan_id})
    if not rows:
        raise HTTPException(404, "Plan not found")
    stops = await q("""SELECT ps.vehicle_id, ps.seq, j.id AS job_id, j.name, j.status, j.service_s,
                              ST_X(j.geom) AS lon, ST_Y(j.geom) AS lat
                       FROM tracking.plan_stops ps JOIN tracking.jobs j ON j.id = ps.job_id
                       WHERE ps.plan_id = %(p)s ORDER BY ps.vehicle_id, ps.seq""", {"p": plan_id})
    return {**rows[0], "stops": stops, "layers": await _plan_layers(plan_id)}


@router.get("/plans")
async def get_active_plan():
    rows = await q("""SELECT id, status, reason, summary, created_at, approved_at FROM tracking.plans
                      WHERE status IN ('active', 'draft') ORDER BY created_at DESC LIMIT 10""")
    return {"plans": rows}


def _approve_sync(plan_id: int, by: str | None):
    with core.db_connection() as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT status, created_at FROM tracking.plans WHERE id = %s FOR UPDATE", (plan_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(404, "Plan not found")
                if row[0] != "draft":
                    raise HTTPException(409, f"Plan is {row[0]}, only drafts can be approved.")
                cur.execute("UPDATE tracking.plans SET status = 'archived' WHERE status = 'active'")
                cur.execute("UPDATE tracking.plans SET status = 'active', approved_at = now(), approved_by = %s "
                            "WHERE id = %s", (by, plan_id))
                # Jobs in the plan → assigned to their vehicle (a stop being served stays 'arrived')
                cur.execute("""UPDATE tracking.jobs j SET assigned_vehicle = ps.vehicle_id,
                                   status = CASE WHEN j.status = 'arrived' AND j.assigned_vehicle = ps.vehicle_id
                                                 THEN 'arrived' ELSE 'assigned' END
                               FROM tracking.plan_stops ps
                               WHERE ps.plan_id = %s AND ps.job_id = j.id
                                 AND j.status IN ('pending', 'assigned', 'arrived')""", (plan_id,))
                # Open jobs the plan could not fit → back to pending
                cur.execute("""UPDATE tracking.jobs SET status = 'pending', assigned_vehicle = NULL
                               WHERE status IN ('assigned', 'arrived')
                                 AND id NOT IN (SELECT job_id FROM tracking.plan_stops WHERE plan_id = %s)""",
                            (plan_id,))
                cur.execute("SELECT job_id FROM tracking.plan_stops WHERE plan_id = %s", (plan_id,))
                jobs = [r[0] for r in cur.fetchall()]
                cur.execute("SELECT summary->'excluded' FROM tracking.plans WHERE id = %s", (plan_id,))
                excluded = cur.fetchone()[0] or []
                age_min = (datetime.now(timezone.utc) - row[1]).total_seconds() / 60
            conn.commit()
            return jobs, age_min, excluded
        except Exception:
            conn.rollback()
            raise


@router.post("/plans/{plan_id}/approve")
async def approve_plan(plan_id: int, x_dispatch_key: str | None = Header(None),
                       x_dispatcher: str | None = Header(None)):
    require_dispatcher(x_dispatch_key)
    jobs, age_min, excluded = await asyncio.to_thread(_approve_sync, plan_id, x_dispatcher)
    r = R()
    # The approved plan defines who is available: excluded vehicles stay out of future re-plans
    await r.delete(tc.UNAVAILABLE)
    if excluded:
        await r.sadd(tc.UNAVAILABLE, *excluded)
    if jobs:
        await r.srem(tc.LATE_SENT, *jobs)          # lateness is judged again under the new plan
    await r.incr(tc.PLAN_VERSION)
    await r.publish(tc.LIVE_CH, tc.dumps({"type": "plan", "plan_id": plan_id}))
    await emit("plan_activated", f"Plan #{plan_id} is now active ({len(jobs)} stops)", data={"plan_id": plan_id})
    warning = (f"This draft was {round(age_min)} min old; vehicles have moved since. Consider re-planning."
               if age_min > 15 else None)
    return {"plan_id": plan_id, "status": "active", "stops": len(jobs), "warning": warning}


@router.post("/plans/{plan_id}/discard")
async def discard_plan(plan_id: int):
    await q("UPDATE tracking.plans SET status = 'discarded' WHERE id = %(p)s AND status = 'draft'", {"p": plan_id})
    return {"plan_id": plan_id, "status": "discarded"}


# =============================================================================
# 7. EVENTS + STATUS
# =============================================================================

@router.get("/events")
async def list_events(limit: int = Query(50, ge=1, le=500), vehicle_id: str | None = None,
                      minutes: int | None = Query(None, ge=1, le=10080), min_severity: str = "info"):
    sev = {"info": ("info", "warn", "alert"), "warn": ("warn", "alert"), "alert": ("alert",)}[min_severity]
    rows = await q("""SELECT id, ts, type, severity, vehicle_id, job_id, geofence_id, message, acknowledged
                      FROM tracking.events
                      WHERE (%(v)s::text IS NULL OR vehicle_id = %(v)s)
                        AND (%(m)s::int IS NULL OR ts > now() - make_interval(mins => %(m)s))
                        AND severity = ANY(%(sev)s)
                      ORDER BY ts DESC LIMIT %(l)s""",
                   {"v": vehicle_id, "m": minutes, "l": limit, "sev": list(sev)})
    return {"events": [{**e, "ts": e["ts"].isoformat()} for e in rows]}


@router.get("/stats/hourly")
async def hourly_stats(vehicle_id: str | None = None, days: int = Query(7, ge=1, le=730)):
    """
    Per-vehicle hourly activity: GPS fixes, minutes moving (approx.), average moving speed.
    Reads the TimescaleDB summary tracking.positions_hourly (kept 2 years, survives raw-GPS
    deletion). Without TimescaleDB it computes the same from raw GPS (slower, 90 days max).
    """
    has_cagg = (await q("SELECT to_regclass('tracking.positions_hourly') IS NOT NULL AS ok"))[0]["ok"]
    src = ("tracking.positions_hourly" if has_cagg else
           """(SELECT vehicle_id, date_trunc('hour', ts) AS hour, COUNT(*) AS fixes,
                      COUNT(*) FILTER (WHERE speed_kmh >= 5) AS moving_fixes,
                      AVG(speed_kmh) FILTER (WHERE speed_kmh >= 5) AS avg_moving_speed_kmh,
                      MAX(speed_kmh) AS max_speed_kmh, MIN(ts) AS first_fix, MAX(ts) AS last_fix
               FROM tracking.positions WHERE ts > now() - make_interval(days => %(d)s)
               GROUP BY 1, 2) raw""")
    rows = await q(f"""SELECT vehicle_id, hour, fixes, moving_fixes,
                              ROUND(avg_moving_speed_kmh::numeric, 1)::float AS avg_moving_speed_kmh,
                              ROUND(max_speed_kmh::numeric, 1)::float AS max_speed_kmh,
                              -- moving minutes ≈ share of fixes moving × time covered in that hour
                              ROUND((moving_fixes::float / NULLIF(fixes, 0)
                                     * EXTRACT(EPOCH FROM (last_fix - first_fix)) / 60)::numeric, 1)::float AS moving_min
                       FROM {src}
                       WHERE hour > now() - make_interval(days => %(d)s)
                         AND (%(v)s::text IS NULL OR vehicle_id = %(v)s)
                       ORDER BY hour DESC, vehicle_id LIMIT 5000""", {"d": days, "v": vehicle_id})
    return {"source": "timescaledb_continuous_aggregate" if has_cagg else "raw_positions", "days": days,
            "rows": [{**r, "hour": r["hour"].isoformat()} for r in rows]}


@router.post("/events/{event_id}/ack")
async def ack_event(event_id: int):
    await q("UPDATE tracking.events SET acknowledged = true WHERE id = %(i)s", {"i": event_id})
    return {"acknowledged": event_id}


@router.get("/status")
async def status():
    r = R()
    try:
        info = await r.xinfo_stream(tc.STREAM)
        groups = await r.xinfo_groups(tc.STREAM)
        hb = await r.get(tc.HEARTBEAT)
    except Exception as e:
        return {"ok": False, "redis": f"error: {e}"}
    g = next((x for x in groups if x["name"] == tc.GROUP), {})
    age = round(time.time() - int(hb)) if hb else None
    return {"ok": age is not None and age < 30, "stream_length": info.get("length"),
            "waiting_for_worker": g.get("lag"), "unacknowledged": g.get("pending"),
            "worker_heartbeat_age_s": age,
            "worker": "running" if age is not None and age < 30 else "NOT RUNNING — start tracking_worker.py",
            "vehicles_with_position": await r.hlen(tc.LAST)}


# =============================================================================
# 8. AGENT TOOLS (read-only + draft re-planning; the agent never approves)
# =============================================================================

async def _tool_fleet_status():
    f = await fleet()
    vs = [{k: v[k] for k in ("id", "status", "speed_kmh", "open_stops", "late_stops", "age_s")}
          | {"next_stop": v["next_stop"] and {"name": v["next_stop"]["name"], "eta": v["next_stop"]["eta_local"],
                                              "late_min": round((v["next_stop"]["late_s"] or 0) / 60)}}
          for v in f["vehicles"][:30]]
    pts = [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [v["lon"], v["lat"]]},
            "properties": {"label": v["id"][-3:], "color": v["color"], "title": f"{v['id']} · {v['status']}"}}
           for v in f["vehicles"] if v["lon"] is not None]
    return {"summary": f["summary"], "vehicles": vs, "time_zone": str(LOCAL_TZ)}, \
           [{"kind": "points", "label": "Fleet", "color": "#3b9eff",
             "geojson": {"type": "FeatureCollection", "features": pts}}]


async def _tool_vehicle_details(vehicle_id: str):
    d = await vehicle_details(vehicle_id, 60)
    if not d["last"]:
        return {"error": f"No position received from {vehicle_id}."}, []
    layers = []
    if len(d["remaining_route"]) > 1:
        layers.append({"kind": "line", "label": f"{vehicle_id} remaining route", "color": d["color"],
                       "geojson": {"type": "FeatureCollection", "features": [{"type": "Feature",
                           "geometry": {"type": "LineString", "coordinates": d["remaining_route"]},
                           "properties": {"color": d["color"]}}]}})
    layers.append({"kind": "points", "label": vehicle_id, "color": d["color"], "geojson": {
        "type": "FeatureCollection", "features": [{"type": "Feature", "geometry": {"type": "Point",
            "coordinates": [d["last"]["lon"], d["last"]["lat"]]}, "properties": {"label": vehicle_id[-3:],
            "title": f"{vehicle_id} · {d['status']}"}}]}})
    return {"vehicle_id": vehicle_id, "status": d["status"], "speed_kmh": d["last"].get("speed_kmh"),
            "last_seen_s_ago": round(tc.now_ts() - d["last"]["ts"]),
            "stops": [{"name": s["name"], "eta": s["eta_local"], "status": s["status"],
                       "late_min": round(s["late_s"] / 60) if s["late_s"] else None} for s in d["stops"]],
            "eta_source": d["eta_source"],
            "recent_events": [e["message"] for e in d["events"][:5]]}, layers


async def _tool_recent_events(minutes: int = 60, min_severity: str = "info"):
    ev = (await list_events(limit=20, vehicle_id=None, minutes=minutes, min_severity=min_severity))["events"]
    return {"minutes": minutes, "count": len(ev),
            "events": [{"time": datetime.fromisoformat(e["ts"]).astimezone(LOCAL_TZ).strftime("%H:%M"),
                        "severity": e["severity"], "message": e["message"]} for e in ev]}, []


async def _tool_nearest_vehicles(origin: dict, limit: int = 3):
    lon, lat = float(origin["lon"]), float(origin["lat"])
    r = R()
    near = await r.geosearch(tc.GEO, longitude=lon, latitude=lat, radius=50, unit="km", sort="ASC", count=10)
    lasts, _ = await _lasts_and_etas(near)
    live = [v for v in near if v in lasts and tc.vehicle_status(lasts[v]) != "offline"]
    if not live:
        return {"count": 0, "message": "No live vehicle within 50 km."}, []
    body = {"sources": [{"lon": lasts[v]["lon"], "lat": lasts[v]["lat"]} for v in live],
            "targets": [{"lon": lon, "lat": lat}], "costing": "auto", "units": "km"}
    try:
        m = await core._forward("POST", f"{tc.VALHALLA_URL}/sources_to_targets", body)
        times = [row[0].get("time") for row in m["sources_to_targets"]]
    except HTTPException:
        times = [tc.haversine_m(lasts[v]["lon"], lasts[v]["lat"], lon, lat) * 1.4 / (30 / 3.6) for v in live]
    ranked = sorted([(t, v) for t, v in zip(times, live) if t is not None])[:limit]
    pts = [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [lasts[v]["lon"], lasts[v]["lat"]]},
            "properties": {"label": str(i + 1), "color": color_for(v), "title": f"{v} · {round(t / 60)} min"}}
           for i, (t, v) in enumerate(ranked)]
    return {"vehicles": [{"vehicle_id": v, "drive_minutes": round(t / 60, 1),
                          "status": tc.vehicle_status(lasts[v])} for t, v in ranked]}, \
           [{"kind": "points", "label": "Nearest vehicles", "color": "#3b9eff",
             "geojson": {"type": "FeatureCollection", "features": pts}}]


async def _tool_replan(exclude_vehicles: list | None = None, include_vehicles: list | None = None,
                       reason: str | None = None):
    out = await replan(ReplanIn(exclude_vehicles=exclude_vehicles or [],
                                include_vehicles=include_vehicles or [], reason=reason))
    s = out["summary"]
    return {"plan_id": out["plan_id"], "status": "DRAFT — a dispatcher must approve it in the Fleet tab",
            "late_stops_before": s["late_before"], "late_stops_after": s["late_after"],
            "unassigned": s["unassigned"], "jobs_moved": s["jobs_moved_between_vehicles"],
            "new_jobs_added": s["new_jobs_added"], "excluded": s["excluded"],
            "left_out_far_away": s["left_out_far_away"],
            "per_vehicle": s["per_vehicle"]}, out["layers"]


def _wrap(func):
    async def tool(**kwargs):
        try:
            return await func(**kwargs)
        except HTTPException as e:
            return {"error": str(e.detail)}, []
        except (KeyError, TypeError, ValueError) as e:
            return {"error": f"Invalid arguments: {e}"}, []
    return tool


AGENT_TOOLS = [
    {"name": "fleet_status",
     "description": "Live overview of all vehicles: moving/stopped/offline counts, late stops, each vehicle's "
                    "next stop and ETA (local time). Use for 'where is the fleet', 'who is late'.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "vehicle_details",
     "description": "One vehicle: live status, remaining stops with ETAs (local time) and lateness, recent events.",
     "input_schema": {"type": "object", "required": ["vehicle_id"],
                      "properties": {"vehicle_id": {"type": "string"}}}},
    {"name": "recent_events",
     "description": "Recent fleet events: geofence entries/exits, arrivals, completed or late stops, "
                    "offline vehicles, plan changes.",
     "input_schema": {"type": "object", "properties": {
         "minutes": {"type": "integer", "default": 60, "maximum": 1440},
         "min_severity": {"type": "string", "enum": ["info", "warn", "alert"], "default": "info"}}}},
    {"name": "nearest_vehicles",
     "description": "Live vehicles closest to a point by real driving time. Use for 'which vehicle can get there'.",
     "input_schema": {"type": "object", "required": ["origin"], "properties": {
         "origin": {"type": "object", "properties": {"lon": {"type": "number"}, "lat": {"type": "number"}},
                    "required": ["lon", "lat"]},
         "limit": {"type": "integer", "default": 3, "maximum": 10}}}},
    {"name": "replan_routes",
     "description": "Re-optimise all open stops from where vehicles are NOW (VROOM), optionally without some "
                    "vehicles (breakdown, end of shift). Vehicles left out of the last approved plan stay out "
                    "unless listed in include_vehicles. Creates a DRAFT only; tell the user to review and "
                    "approve it in the Fleet tab. Compares late stops before/after.",
     "input_schema": {"type": "object", "properties": {
         "exclude_vehicles": {"type": "array", "items": {"type": "string"}},
         "include_vehicles": {"type": "array", "items": {"type": "string"},
                              "description": "Vehicles currently unavailable to bring back into planning"},
         "reason": {"type": "string"}}}},
]

AGENT_FUNCS = {
    "fleet_status":    _wrap(_tool_fleet_status),
    "vehicle_details": _wrap(_tool_vehicle_details),
    "recent_events":   _wrap(_tool_recent_events),
    "nearest_vehicles": _wrap(_tool_nearest_vehicles),
    "replan_routes":   _wrap(_tool_replan),
}