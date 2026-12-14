"""
simulate_fleet.py — virtual delivery vans in Riyadh, driving real roads, so you
can test Phase 1 + 4 without phones.

    pip install httpx
    python scripts/simulate_fleet.py --base http://localhost:3001/api

What it does
  1. Creates vehicles SIM-1 … SIM-6 at one depot, a depot geofence, and 36 delivery jobs
     (some with tight delivery windows so lateness alerts appear)
  2. Asks for a plan (re-plan) and approves it
  3. Adds a RESTRICTED geofence on SIM-1's first road, so an alert fires when it drives in
  4. Drives every van along Valhalla roads, stopping at each job, and sends GPS every 2 s.
     SIM-2 uses the OsmAnd/Traccar endpoint; the others use the batch endpoint.
  5. After 2 minutes SIM-3 BREAKS DOWN (stays still) → its stops become late
  6. After 3 minutes 4 NEW ORDERS arrive
  → Open the Fleet tab, press "Re-plan without SIM-3", review the draft, approve it.
    The simulator follows the new plan automatically (it checks every 5 s).

Time runs faster than real life (--speed 5 = vans move 5× faster) so a test takes
minutes, not hours. ETAs are computed for real driving times, so vans will arrive
earlier than their ETA. That is expected in the simulation.

    --reset      print the SQL/Redis commands that remove all SIM data
    --no-breakdown / --no-new-jobs   switch off the scripted incidents
"""
import argparse
import csv
import math
import os
import re
import random
import time
from datetime import datetime, timedelta, timezone

import httpx

DEPOT = (46.6800, 24.7100)       # Riyadh (lon, lat)


def decode6(s):
    coords, i, lat, lng = [], 0, 0, 0
    while i < len(s):
        vals = []
        for _ in range(2):
            res = sh = 0
            while True:
                b = ord(s[i]) - 63
                i += 1
                res |= (b & 0x1F) << sh
                sh += 5
                if b < 0x20:
                    break
            vals.append(~(res >> 1) if res & 1 else res >> 1)
        lat += vals[0]
        lng += vals[1]
        coords.append((lng / 1e6, lat / 1e6))
    return coords


def dist_m(a, b):
    dx = (b[0] - a[0]) * 111_320 * math.cos(math.radians(a[1]))
    dy = (b[1] - a[1]) * 111_320
    return math.hypot(dx, dy)


def bearing(a, b):
    dx = (b[0] - a[0]) * math.cos(math.radians(a[1]))
    dy = b[1] - a[1]
    return (math.degrees(math.atan2(dx, dy)) + 360) % 360


class Van:
    """Follows a timeline of 'drive along these coordinates' and 'wait here' steps."""

    def __init__(self, vid, speed_kmh):
        self.id, self.speed = vid, speed_kmh
        self.pos, self.heading, self.moving = DEPOT, 0.0, False
        self.segments = []              # [("drive", coords) | ("wait", seconds, job_id)]
        self.broken = False
        self.plan_jobs = []

    def set_route(self, segments):
        self.segments = segments

    def step(self, sim_seconds):
        """Advance the van by sim_seconds of simulated time."""
        if self.broken:
            self.moving = False
            return
        budget = sim_seconds
        while budget > 0 and self.segments:
            seg = self.segments[0]
            if seg[0] == "wait":
                self.moving = False
                left = seg[1] - budget
                if left > 0:
                    self.segments[0] = ("wait", left, seg[2])
                    return
                budget = -left
                self.segments.pop(0)
            else:
                coords = seg[1]
                if len(coords) < 2:
                    self.segments.pop(0)
                    continue
                self.moving = True
                metres = self.speed / 3.6 * budget
                a, b = coords[0], coords[1]
                d = dist_m(a, b)
                if metres < d:
                    t = metres / d
                    self.pos = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
                    self.heading = bearing(a, b)
                    coords[0] = self.pos
                    return
                budget -= d / (self.speed / 3.6)
                self.pos = b
                coords.pop(0)
        if not self.segments:
            self.moving = False


class Sim:
    def __init__(self, a):
        self.a = a
        hdr = {}
        if a.key:
            hdr["X-Device-Key"] = a.key
        if a.dispatch_key:
            hdr["X-Dispatch-Key"] = a.dispatch_key
        self.c = httpx.Client(base_url=a.base, timeout=60, headers=hdr)
        self.vans = {f"SIM-{i + 1}": Van(f"SIM-{i + 1}", a.drive_kmh) for i in range(a.vehicles)}
        self.active_plan = None
        self.rnd = random.Random(7)

    # ---------------------------------------------------------------- helpers
    def check(self, r, path):
        """Stop with a clear message on an error response."""
        if r.status_code == 401:
            raise SystemExit(
                f"{path} → HTTP 401: the server requires a security key.\n"
                "Your .env sets TRACKING_INGEST_KEY and/or TRACKING_DISPATCH_KEY, and this run did not have them.\n"
                "  • run the simulator from the project folder (it reads .env there), or\n"
                "  • pass them:  --key <TRACKING_INGEST_KEY> --dispatch-key <TRACKING_DISPATCH_KEY>")
        if r.status_code >= 400:
            raise SystemExit(f"{path} → HTTP {r.status_code}: {r.text[:300]}")
        return r

    def post(self, path, body):
        return self.check(self.c.post(path, json=body), path).json()

    def get(self, path, **kw):
        return self.check(self.c.get(path, **kw), path).json()

    def route_coords(self, a, b):
        """Road coordinates from a to b, or None when Valhalla finds no route."""
        try:
            r = self.c.post("/route_val", json={"locations": [{"lon": a[0], "lat": a[1]}, {"lon": b[0], "lat": b[1]}],
                                                "costing": "auto", "directions_type": "none"}, timeout=20)
            if r.status_code != 200:
                return None
            pts = [p for leg in r.json()["trip"]["legs"] for p in decode6(leg["shape"])]
            return pts if len(pts) >= 2 else None
        except (httpx.HTTPError, KeyError, ValueError):
            return None

    def snap(self, p):
        """Move a point onto the road network, like a real delivery address: it must be
        reachable FROM the depot and back TO it. Returns the on-road point, or None."""
        there = self.route_coords(DEPOT, p)
        if not there:
            return None
        q = there[-1]                       # where the route ends: the road nearest to p
        if dist_m(q, p) > 500:              # nearest road far away (desert, private compound)
            return None
        if not self.route_coords(q, DEPOT):
            return None                     # one-way trap: can drive in but not out
        return q

    def preflight(self):
        """Fail early, with a clear message, when the routing tiles do not cover the depot area."""
        probe = (DEPOT[0] + 0.01, DEPOT[1] + 0.005)
        if not self.route_coords(DEPOT, probe):
            raise SystemExit(
                f"Valhalla cannot route around the depot {DEPOT[1]:.4f}, {DEPOT[0]:.4f} (lat, lon).\n"
                "Your routing tiles probably do not cover this area, or Valhalla is not running.\n"
                "  • check:  curl http://localhost:8002/status\n"
                "  • or run the simulation inside the area your tiles cover:  --center <lon>,<lat>")

    def road(self, a, b):
        """Road geometry between two points via your /route_val (Valhalla). Straight line if it fails."""
        try:
            r = self.c.post("/route_val", json={"locations": [{"lon": a[0], "lat": a[1]}, {"lon": b[0], "lat": b[1]}],
                                                "costing": "auto", "directions_type": "none"}, timeout=20)
            r.raise_for_status()
            pts = [p for leg in r.json()["trip"]["legs"] for p in decode6(leg["shape"])]
            if len(pts) >= 2:
                return [a] + pts + [b]
        except Exception:
            pass
        n = max(2, int(dist_m(a, b) / 50))
        return [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n + 1)]

    def rand_point(self, rmin_km, rmax_km):
        ang = self.rnd.uniform(0, 2 * math.pi)
        r = self.rnd.uniform(rmin_km, rmax_km) * 1000
        return (DEPOT[0] + r * math.cos(ang) / (111_320 * math.cos(math.radians(DEPOT[1]))),
                DEPOT[1] + r * math.sin(ang) / 111_320)

    # ------------------------------------------------------------------ setup
    def setup(self):
        now = datetime.now(timezone.utc)
        # A fresh start: cancel open jobs left by earlier simulator runs (only SIM-… ids,
        # never real jobs), and give this run its own ids so old runs never mix in.
        old = [f["properties"]["id"] for f in self.get("/tracking/jobs", params={"scope": "open"})["features"]
               if f["properties"]["id"].startswith("SIM-")]
        for jid in old:
            self.post(f"/tracking/jobs/{jid}/status", {"status": "cancelled", "note": "new simulation run"})
        if old:
            print(f"Cancelled {len(old)} open job(s) left by an earlier simulation")
        old_fences = [f["properties"]["id"] for f in self.get("/tracking/geofences")["features"]
                      if f["properties"]["name"].startswith("SIM ")]
        for gid in old_fences:
            self.check(self.c.delete(f"/tracking/geofences/{gid}"), f"/tracking/geofences/{gid}")
        if old_fences:
            print(f"Removed {len(old_fences)} geofence(s) left by an earlier simulation")
        self.post("/tracking/vehicles", [{"id": v, "name": f"Simulated van {v[-1]}", "capacity": 12,
                                          "depot": {"lon": DEPOT[0], "lat": DEPOT[1]}} for v in self.vans])
        self.post("/tracking/geofences", {"name": "SIM Depot", "kind": "depot",
                                          "center": {"lon": DEPOT[0], "lat": DEPOT[1]}, "radius_m": 200})
        run = datetime.now().strftime("%H%M%S")

        places, skipped = [], 0
        if self.a.jobs_file:
            candidates = read_jobs_file(self.a.jobs_file)
            print(f"Checking {len(candidates)} addresses from {self.a.jobs_file} against the road network …")
        else:
            candidates = None
            print(f"Placing {self.a.jobs} jobs on real roads within {self.a.radius_km} km of the depot …")
        attempts = 0
        while True:
            if candidates is not None:
                if attempts >= len(candidates):
                    break
                lon, lat, name = candidates[attempts]
            else:
                if len(places) >= self.a.jobs or attempts >= self.a.jobs * 5:
                    break
                lon, lat = self.rand_point(1.5, self.a.radius_km)
                name = None
            attempts += 1
            q = self.snap((lon, lat))
            if q:
                places.append((q, name))
            else:
                skipped += 1
        if not places:
            raise SystemExit("No job location could be reached by road. Check Valhalla coverage (see --center).")
        if skipped:
            print(f"  skipped {skipped} spot(s) with no road route to and from the depot")

        jobs = []
        for i, ((lon, lat), name) in enumerate(places):
            tight = i % 6 == 0                       # every 6th job has a tight window → lateness alerts
            end = now + timedelta(minutes=self.rnd.randint(20, 35) if tight else self.rnd.randint(150, 300))
            jobs.append({"id": f"SIM-{run}-J{i + 1:03d}", "name": name or f"Order {i + 1:03d}", "lon": lon, "lat": lat,
                         "service_s": 180, "demand": 1, "tw_start": now.isoformat(), "tw_end": end.isoformat()})
        self.post("/tracking/jobs", jobs)
        print(f"Created {len(self.vans)} vans, 1 depot geofence, {len(jobs)} jobs")

        plan = self.replan("Simulation: initial plan")
        s = plan["summary"]
        print(f"Draft plan #{plan['plan_id']}: {s['jobs_planned']} stops, {len(s['unassigned'])} unassigned")
        self.post(f"/tracking/plans/{plan['plan_id']}/approve", {})
        print(f"Approved plan #{plan['plan_id']}")
        self.load_plan(plan["plan_id"], first=True)

        # Restricted zone on SIM-1's first road, so a geofence alert fires
        first = next((seg for seg in self.vans["SIM-1"].segments if seg[0] == "drive"), None)
        if first and len(first[1]) > 4:
            mid = first[1][len(first[1]) // 2]
            self.post("/tracking/geofences", {"name": "SIM Restricted (road works)", "kind": "restricted",
                                              "center": {"lon": mid[0], "lat": mid[1]}, "radius_m": 250})
            print("Added a restricted geofence on SIM-1's route")

    def replan(self, reason):
        """Ask for a plan. If VROOM reports a location it cannot route to, cancel that job
        (any open job, also ones left over from earlier runs) and try again."""
        for _ in range(15):
            # Only the simulated vans: real vehicles or test phones elsewhere stay out of it
            r = self.c.post("/tracking/replan", json={"reason": reason, "only_vehicles": list(self.vans)})
            if r.status_code == 200:
                return r.json()
            m = re.search(r"Unfound route\(s\) (?:from|to) location \[([-\d.]+),\s*([-\d.]+)\]", r.text)
            if not m:
                raise SystemExit(f"/tracking/replan → HTTP {r.status_code}: {r.text[:300]}")
            loc = (float(m.group(1)), float(m.group(2)))
            if dist_m(loc, DEPOT) < 50:
                raise SystemExit("VROOM cannot route from the depot itself. Choose another --center.")
            open_jobs = self.get("/tracking/jobs", params={"scope": "open"})["features"]
            near = min(open_jobs, key=lambda f: dist_m(tuple(f["geometry"]["coordinates"]), loc), default=None)
            if not near or dist_m(tuple(near["geometry"]["coordinates"]), loc) > 50:
                raise SystemExit(f"VROOM cannot route to {loc} and it is not an open job "
                                 "(a vehicle position?). Details: " + r.text[:200])
            jid = near["properties"]["id"]
            self.post(f"/tracking/jobs/{jid}/status", {"status": "cancelled",
                                                       "note": "simulation: no road route to this location"})
            print(f"  cancelled {jid}: VROOM found no road route to it, re-planning")
        raise SystemExit("Too many unreachable jobs. Check Valhalla coverage (see --center).")

    def load_plan(self, plan_id, first=False):
        plan = self.get(f"/tracking/plans/{plan_id}")
        by_vehicle = {}
        for s in plan["stops"]:
            if s["status"] in ("assigned", "arrived", "pending"):
                by_vehicle.setdefault(s["vehicle_id"], []).append(s)
        for vid, van in self.vans.items():
            stops = by_vehicle.get(vid, [])
            segs, here = [], van.pos
            for s in stops:
                tgt = (s["lon"], s["lat"])
                # 'arrived' can be a few seconds stale: only skip driving if the van is really there
                if s["status"] != "arrived" or dist_m(here, tgt) > 150:
                    segs.append(("drive", self.road(here, tgt)))
                segs.append(("wait", s["service_s"], s["job_id"]))
                here = tgt
            if stops:
                segs.append(("drive", self.road(here, DEPOT)))
            van.set_route(segs)
            van.plan_jobs = [s["job_id"] for s in stops]
        self.active_plan = plan_id
        if not first:
            print(f"→ Following new plan #{plan_id}")

    # -------------------------------------------------------------------- run
    def run(self):
        t0 = last_tick = time.time()
        last_poll = 0
        broke = new_jobs = False
        print(f"\nDriving (×{self.a.speed} speed). Open the Fleet tab. Ctrl+C to stop.\n")
        while True:
            now = time.time()
            for v in self.vans.values():
                v.step((now - last_tick) * self.a.speed)
            last_tick = now
            el = now - t0

            if self.a.breakdown and not broke and el > 120:
                self.vans["SIM-3"].broken = broke = True
                print(f"[{el:4.0f}s] SIM-3 broke down. Its stops will turn late. Try: Re-plan without SIM-3")
            if self.a.new_jobs and not new_jobs and el > 180:
                end = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
                extra = []
                for i in range(4):
                    q = None
                    for _ in range(10):
                        q = self.snap(self.rand_point(1, 6))
                        if q:
                            break
                    if not q:
                        continue
                    lon, lat = q
                    extra.append({"id": f"SIM-N{int(now)}-{i}", "name": f"Urgent order {i + 1}",
                                  "lon": lon, "lat": lat, "service_s": 120, "tw_end": end})
                self.post("/tracking/jobs", extra)
                new_jobs = True
                print(f"[{el:4.0f}s] 4 new orders arrived (pending). Re-plan to assign them.")

            # GPS: SIM-2 via OsmAnd (Traccar Client format), the rest in one batch
            batch = []
            for vid, v in self.vans.items():
                spd = (self.a.drive_kmh if v.moving else 0) + (self.rnd.uniform(-3, 3) if v.moving else 0)
                fix = {"vehicle_id": vid, "lon": v.pos[0] + self.rnd.gauss(0, 0.00003),
                       "lat": v.pos[1] + self.rnd.gauss(0, 0.00003), "ts": now, "speed_kmh": max(0, spd),
                       "heading": round(v.heading), "accuracy_m": 8, "battery": 80}
                if vid == "SIM-2":
                    self.check(self.c.get("/tracking/osmand", params={
                        "id": vid, "lat": fix["lat"], "lon": fix["lon"], "timestamp": int(now),
                        "speed": fix["speed_kmh"] / 1.852, "bearing": fix["heading"], "accuracy": 8, "batt": 80,
                        **({"key": self.a.key} if self.a.key else {})}), "/tracking/osmand")
                else:
                    batch.append(fix)
            self.post("/tracking/positions", {"positions": batch})

            if now - last_poll > 5:                         # follow a newly approved plan
                last_poll = now
                plans = self.get("/tracking/plans")["plans"]
                active = next((p["id"] for p in plans if p["status"] == "active"), None)
                if active and active != self.active_plan:
                    self.load_plan(active)
                if int(el) % 30 < 5:
                    st = self.get("/tracking/fleet")["summary"]
                    print(f"[{el:4.0f}s] moving {st['moving']}, stopped {st['stopped']}, "
                          f"offline {st['offline']}, late stops {st['late_stops']}")
            time.sleep(self.a.interval)


def keys_from_env_file():
    """Find the project's .env (current folder, or the project root above this script)
    and return the tracking keys in it. Values are never printed."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [os.path.join(os.getcwd(), ".env"),
                  os.path.join(here, "..", ".env"),            # scripts/ at the project root
                  os.path.join(here, "..", "..", ".env")]      # routing-api/scripts/
    for path in candidates:
        if os.path.isfile(path):
            found = {}
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    v = v.split(" #", 1)[0].strip().strip('"').strip("'")
                    if k.strip() in ("TRACKING_INGEST_KEY", "TRACKING_DISPATCH_KEY") and v:
                        found[k.strip()] = v
            return os.path.normpath(path), found
    return None, {}


def read_jobs_file(path):
    """CSV with columns lon,lat[,name] (a header row is optional). Real addresses, e.g.
    exported from your National Address data or last month's deliveries."""
    rows = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for rec in csv.reader(f):
            if not rec or rec[0].strip().lower() in ("lon", "longitude", "x"):
                continue
            try:
                rows.append((float(rec[0]), float(rec[1]), rec[2].strip() if len(rec) > 2 and rec[2].strip() else None))
            except (ValueError, IndexError):
                print(f"  ignoring line: {rec}")
    return rows


def print_reset_sql():
    """Simulation data is tagged SIM; these commands remove only that."""
    print("To remove simulation data, run in PostgreSQL:\n"
          "  DELETE FROM tracking.plan_stops WHERE job_id LIKE 'SIM-%';\n"
          "  DELETE FROM tracking.jobs WHERE id LIKE 'SIM-%';\n"
          "  DELETE FROM tracking.events WHERE vehicle_id LIKE 'SIM-%' OR job_id LIKE 'SIM-%';\n"
          "  UPDATE tracking.geofences SET active = false WHERE name LIKE 'SIM %';\n"
          "  DELETE FROM tracking.positions WHERE vehicle_id LIKE 'SIM-%';\n"
          "  DELETE FROM tracking.vehicles WHERE id LIKE 'SIM-%';\n"
          "and in Redis:\n"
          "  redis-cli HDEL trk:last SIM-1 SIM-2 SIM-3 SIM-4 SIM-5 SIM-6\n"
          "  redis-cli ZREM trk:geo SIM-1 SIM-2 SIM-3 SIM-4 SIM-5 SIM-6")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="http://localhost:3001/api")
    ap.add_argument("--center", help="depot as lon,lat (default Riyadh 46.68,24.71). Must be inside your Valhalla tiles")
    ap.add_argument("--radius-km", type=float, default=10, help="jobs are placed up to this far from the depot")
    ap.add_argument("--jobs-file", help="CSV of real addresses: lon,lat[,name]  (replaces random jobs)")
    ap.add_argument("--vehicles", type=int, default=6)
    ap.add_argument("--jobs", type=int, default=36)
    ap.add_argument("--speed", type=float, default=5,
                    help="time multiplier. speed × drive-kmh must stay under TRACKING_MAX_SPEED_KMH (250), "
                         "or the worker drops the fixes as GPS glitches")
    ap.add_argument("--drive-kmh", type=float, default=40)
    ap.add_argument("--interval", type=float, default=2, help="seconds between GPS reports")
    ap.add_argument("--key", help="TRACKING_INGEST_KEY, if set")
    ap.add_argument("--dispatch-key", help="TRACKING_DISPATCH_KEY, if set")
    ap.add_argument("--no-breakdown", dest="breakdown", action="store_false")
    ap.add_argument("--no-new-jobs", dest="new_jobs", action="store_false")
    ap.add_argument("--reset", action="store_true", help="print the commands that remove simulation data")
    ap.add_argument("--duration", type=float, default=0, help="stop after N seconds (0 = run until Ctrl+C)")
    args = ap.parse_args()
    if args.reset:
        print_reset_sql()
        raise SystemExit
    # Security keys: --key/--dispatch-key, else environment variables, else the project's .env
    env_path, env_keys = keys_from_env_file()
    used = []
    if not args.key:
        args.key = os.environ.get("TRACKING_INGEST_KEY") or env_keys.get("TRACKING_INGEST_KEY")
        used += ["device key"] if args.key else []
    if not args.dispatch_key:
        args.dispatch_key = os.environ.get("TRACKING_DISPATCH_KEY") or env_keys.get("TRACKING_DISPATCH_KEY")
        used += ["dispatcher key"] if args.dispatch_key else []
    if used:
        print(f"Using {' and '.join(used)} from {env_path if env_keys else 'environment variables'}")

    if args.speed * args.drive_kmh > 250:
        print(f"Warning: vans will appear to move at {args.speed * args.drive_kmh:.0f} km/h. The worker drops "
              "jumps above TRACKING_MAX_SPEED_KMH (default 250) as GPS glitches.")
    if args.center:
        lon_s, lat_s = args.center.split(",")
        DEPOT = (float(lon_s), float(lat_s))
    sim = Sim(args)
    sim.preflight()
    sim.setup()
    if args.duration:
        import threading
        threading.Timer(args.duration, lambda: __import__("os")._exit(0)).start()
    try:
        sim.run()
    except KeyboardInterrupt:
        print("\nStopped.")