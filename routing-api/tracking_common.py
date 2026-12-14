"""
GeoRouting Lab — tracking_common.py
===================================
Shared by the API (tracking.py) and the background worker (tracking_worker.py).
It does NOT import app.py, so the worker can run on its own.

HOW DATA FLOWS
──────────────
  phone / tracker ──POST /api/tracking/positions──►  API  ──XADD──►  Redis Stream "trk:positions"
                                                                         │
                                         tracking_worker.py ◄──XREADGROUP┘
                                           │  1. save history          → PostGIS tracking.positions
                                           │  2. latest position       → Redis hash  "trk:last"
                                           │  3. geofence enter/exit   → tracking.events
                                           │  4. stop arrived / done   → tracking.jobs + events
                                           │  5. ETA (Valhalla)        → Redis "trk:eta:<vehicle>"
                                           └► PUBLISH "trk:live"  ──► API /tracking/stream (SSE) ──► browsers

Redis is the only new service. Its Stream is the queue (like a small Kafka):
if the worker restarts, unprocessed positions wait in the stream.
"""
import json
import math
import os
import time
from datetime import datetime, timezone

import httpx

# =============================================================================
# CONFIGURATION (environment variables)
# =============================================================================

REDIS_URL         = os.getenv("REDIS_URL", "redis://redis:6379/0")
VALHALLA_URL      = os.getenv("VALHALLA_URL", "http://valhalla:8002").rstrip("/")   # interactive instance
VROOM_URL         = os.getenv("VROOM_URL", "http://vroom:3000").rstrip("/")
INGEST_KEY        = os.getenv("TRACKING_INGEST_KEY")          # if set, devices must send it
DISPATCH_KEY      = os.getenv("TRACKING_DISPATCH_KEY")        # if set, needed to approve plans / edit geofences
EVENT_WEBHOOK_URL = os.getenv("TRACKING_EVENT_WEBHOOK_URL")   # optional: POST every warn/alert event here

OFFLINE_AFTER_S   = int(os.getenv("TRACKING_OFFLINE_AFTER_S", "300"))    # no GPS for 5 min → offline
MOVING_KMH        = 5.0                                                   # below this = stopped
ARRIVE_RADIUS_M   = float(os.getenv("TRACKING_ARRIVE_RADIUS_M", "60"))   # at the stop
DEPART_RADIUS_M   = float(os.getenv("TRACKING_DEPART_RADIUS_M", "120"))  # left the stop
AUTO_COMPLETE     = os.getenv("TRACKING_AUTO_COMPLETE", "1") == "1"      # leaving a stop = done
ETA_INTERVAL_S    = int(os.getenv("TRACKING_ETA_INTERVAL_S", "60"))      # recompute at least this often
ETA_MOVE_M        = float(os.getenv("TRACKING_ETA_MOVE_M", "300"))       # …or after moving this far
ETA_MAX_STOPS     = 20                                                    # stops per ETA route request
LATE_GRACE_S      = int(os.getenv("TRACKING_LATE_GRACE_S", "120"))       # tolerance before "late"
MAX_SPEED_KMH     = float(os.getenv("TRACKING_MAX_SPEED_KMH", "250"))    # faster jumps = GPS glitch
GLITCH_WINDOW_S   = 60      # only reject jumps within 60 s of the last good fix (self-healing:
                            # if the last good fix was itself wrong, the vehicle recovers after 60 s)

# =============================================================================
# REDIS KEYS — one place, so API and worker always agree
# =============================================================================

STREAM       = "trk:positions"          # Stream: raw GPS fixes waiting for the worker
GROUP        = "trk-workers"            # consumer group name
STREAM_MAXLEN = 1_000_000               # keep at most ~1M unprocessed fixes
LAST         = "trk:last"               # Hash  vehicle_id → latest fix (JSON)
GEO          = "trk:geo"                # Geo set of latest positions (GEOSEARCH nearest vehicle)
LIVE_CH      = "trk:live"               # Pub/Sub channel for browsers
OFFLINE      = "trk:offline"            # Set   vehicles currently offline
LATE_SENT    = "trk:late_sent"          # Set   job ids already reported late
HEARTBEAT    = "trk:worker:heartbeat"   # String: last time the worker ran (unix s)
PLAN_VERSION = "trk:plan_version"       # Integer bumped when the active plan or a job changes
UNAVAILABLE  = "trk:unavailable"        # Set   vehicles left out of planning (breakdown, off shift)
GEOFENCE_VERSION = "trk:geofence_version"  # Integer bumped when a geofence is created or deleted
LATE_DAYS    = "trk:archive_late_days"  # Set   UTC days that got GPS after gps_archive.py may have written them

# gps_archive.py writes a UTC day this many hours after it ends. GPS for that day
# arriving later (a phone that was offline) makes the worker flag the day for a rewrite.
ARCHIVE_AFTER_H = int(os.getenv("GPS_ARCHIVE_AFTER_HOURS", "6"))


def inside_key(vid: str) -> str:   return f"trk:inside:{vid}"   # Set of geofence ids
def eta_key(vid: str) -> str:      return f"trk:eta:{vid}"      # JSON with stops + remaining route


# =============================================================================
# SMALL HELPERS
# =============================================================================

def now_ts() -> float:
    return time.time()


def iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else None


def parse_ts(value) -> float:
    """Accept unix seconds, unix milliseconds, or ISO-8601. Returns unix seconds."""
    if value is None or value == "":
        return now_ts()
    if isinstance(value, (int, float)) or str(value).replace(".", "", 1).isdigit():
        v = float(value)
        return v / 1000 if v > 1e11 else v
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def haversine_m(lon1, lat1, lon2, lat2) -> float:
    r = math.radians
    a = (math.sin(r(lat2 - lat1) / 2) ** 2
         + math.cos(r(lat1)) * math.cos(r(lat2)) * math.sin(r(lon2 - lon1) / 2) ** 2)
    return 12_742_000 * math.asin(math.sqrt(min(1.0, a)))


def decode_polyline6(encoded: str) -> list:
    coords, index, lat, lng = [], 0, 0, 0
    while index < len(encoded):
        for is_lng in (False, True):
            result, shift = 0, 0
            while True:
                b = ord(encoded[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lng:
                lng += delta
            else:
                lat += delta
        coords.append([lng / 1e6, lat / 1e6])
    return coords


def thin(coords: list, max_points: int = 400) -> list:
    """Keep every n-th point so a route fits in a small Redis value / SSE message."""
    if len(coords) <= max_points:
        return coords
    step = math.ceil(len(coords) / max_points)
    return coords[::step] + [coords[-1]]


def vehicle_status(last: dict | None, now: float | None = None) -> str:
    """moving | stopped | offline | unknown"""
    if not last:
        return "unknown"
    if (now or now_ts()) - last["ts"] > OFFLINE_AFTER_S:
        return "offline"
    return "moving" if (last.get("speed_kmh") or 0) >= MOVING_KMH else "stopped"


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":"))


# =============================================================================
# ETA — one Valhalla /route call through the vehicle's remaining stops
# =============================================================================

def compute_eta(pos: dict, stops: list[dict], profile: str = "auto",
                client: httpx.Client | None = None) -> dict:
    """
    pos   = {"lon", "lat"}            current vehicle position
    stops = [{"job_id", "name", "lon", "lat", "service_s", "tw_end" (unix s or None), "status"}]
            in visiting order; the first one may be 'arrived' (vehicle is there now)

    Returns {"computed_at", "from", "stops": [{job_id, name, eta, late_s, tw_end}], "route": [[lon,lat]...],
             "source": "valhalla" | "estimate"}
    ETA of stop i = now + driving time to it + service time of the stops before it.
    """
    now = now_ts()
    stops = stops[:ETA_MAX_STOPS]
    if not stops:
        return {"computed_at": now, "from": pos, "stops": [], "route": [], "source": "none"}

    # A stop the vehicle is already at: service is in progress, no driving needed
    at_stop = stops[0]["status"] == "arrived"
    legs_time, route, source = None, [], "valhalla"
    locs = [pos] + [{"lon": s["lon"], "lat": s["lat"]} for s in stops]  # van now → stop 1 → stop 2 …
    try:
        own = client is None
        client = client or httpx.Client(timeout=15)
        try:
            r = client.post(f"{VALHALLA_URL}/route", json={
                "locations": [{"lon": p["lon"], "lat": p["lat"]} for p in locs],
                "costing": profile, "units": "km", "directions_type": "none"})  # ONE route request
            r.raise_for_status()
            legs = r.json()["trip"]["legs"]
            legs_time = [leg["summary"]["time"] for leg in legs]             # drive time of each leg
            for leg in legs:
                route += decode_polyline6(leg["shape"]) if isinstance(leg.get("shape"), str) else leg.get("shape", [])
        finally:
            if own:
                client.close()
    except Exception:
        # Valhalla down or a point not routable: straight line at 30 km/h × 1.4 detour
        source = "estimate"
        legs_time = [haversine_m(a["lon"], a["lat"], b["lon"], b["lat"]) * 1.4 / (30 / 3.6)
                     for a, b in zip(locs, locs[1:])]
        route = [[p["lon"], p["lat"]] for p in locs]

    out, t = [], now
    for i, (s, leg_t) in enumerate(zip(stops, legs_time)):
        if not (i == 0 and at_stop):
            t += leg_t      # drive to this stop
        eta = t               # → arrival time
        late = (eta - s["tw_end"]) if s.get("tw_end") else None      # positive = later than the customer's window
        out.append({"job_id": s["job_id"], "name": s.get("name"), "eta": round(eta),
                    "tw_end": round(s["tw_end"]) if s.get("tw_end") else None,
                    "late_s": round(late) if late is not None else None, "status": s["status"]})
        t += s.get("service_s") or 0                # time spent at the stop before driving on
    return {"computed_at": now, "from": pos, "stops": out, "route": thin(route), "source": source}
