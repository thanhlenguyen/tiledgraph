"""
smoke_test_tracking.py — check that live tracking works end to end, in about 30 seconds.

Safe on a live system: it uses its own vehicle (SMOKE-1) and a geofence in an
empty spot, never re-plans, and cleans up after itself.

    pip install httpx
    python scripts/smoke_test_tracking.py --base http://your-server/api
    # with security keys set:
    python scripts/smoke_test_tracking.py --base ... --key DEVICE_KEY --dispatch-key DISPATCH_KEY
"""
import argparse
import sys
import time

import httpx

SPOT = (46.9500, 24.9000)        # empty desert NE of Riyadh: nothing real happens here
VID = "SMOKE-1"
results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{': ' + detail if detail else ''}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:3001/api")
    ap.add_argument("--key")
    ap.add_argument("--dispatch-key")
    a = ap.parse_args()
    hdr = {**({"X-Device-Key": a.key} if a.key else {}), **({"X-Dispatch-Key": a.dispatch_key} if a.dispatch_key else {})}
    c = httpx.Client(base_url=a.base, timeout=30, headers=hdr)
    print(f"\nTesting live tracking at {a.base}\n")

    print("1. Services")
    s = c.get("/tracking/status").json()
    check("Redis reachable", "stream_length" in s, str(s.get("redis", "ok")))
    check("worker running", s.get("worker") == "running", f"heartbeat {s.get('worker_heartbeat_age_s')} s ago")
    if s.get("worker") != "running":
        print("\n  Start the worker first (tracking-worker container / python tracking_worker.py).")
        sys.exit(1)

    print("\n2. Setup (test vehicle + geofence)")
    c.post("/tracking/vehicles", json=[{"id": VID, "name": "Smoke test", "capacity": 1}]).raise_for_status()
    g = c.post("/tracking/geofences", json={"name": "SMOKE restricted", "kind": "restricted",
                                            "alert_on": "both", "center": {"lon": SPOT[0], "lat": SPOT[1]},
                                            "radius_m": 300}).json()
    gid = g["id"]
    check("geofence created", bool(gid), f"id {gid}")

    print("\n3. GPS in → worker → live state")
    path = [(SPOT[0] - 0.010, SPOT[1]), (SPOT[0] - 0.004, SPOT[1]),     # outside
            (SPOT[0], SPOT[1]), (SPOT[0] + 0.0005, SPOT[1]),             # inside
            (SPOT[0] + 0.006, SPOT[1]), (SPOT[0] + 0.012, SPOT[1])]      # outside again
    start_ts = time.time()
    for i, (lon, lat) in enumerate(path):
        fix = {"vehicle_id": VID, "lon": lon, "lat": lat, "ts": start_ts + i * 20, "speed_kmh": 40, "accuracy_m": 5}
        if i == 3:     # one fix through the OsmAnd / Traccar Client endpoint
            r = c.get("/tracking/osmand", params={"id": VID, "lat": lat, "lon": lon, "timestamp": int(fix["ts"]),
                                                  "speed": 21.6, **({"key": a.key} if a.key else {})})
        else:
            r = c.post("/tracking/positions", json={"positions": [fix]})
        r.raise_for_status()
        time.sleep(1.2)                  # let the worker see each fix in order
    time.sleep(2)

    f = c.get("/tracking/fleet").json()
    v = next((x for x in f["vehicles"] if x["id"] == VID), None)
    check("vehicle visible in fleet", bool(v and v["lon"]), v and f"at {v['lon']:.4f}, {v['lat']:.4f}")
    check("latest position is the last fix", bool(v and abs(v["lon"] - path[-1][0]) < 1e-4))
    d = c.get(f"/tracking/vehicles/{VID}", params={"trail_minutes": 30}).json()
    check("history saved (trail)", len(d["trail"]) >= 5, f"{len(d['trail'])} points")

    print("\n4. Geofence events")
    ev = c.get("/tracking/events", params={"vehicle_id": VID, "minutes": 10, "limit": 20}).json()["events"]
    types = [e["type"] for e in ev if e.get("geofence_id") == gid]
    check("enter event (alert)", "geofence_enter" in types,
          next((e["severity"] for e in ev if e["type"] == "geofence_enter"), "missing"))
    check("exit event", "geofence_exit" in types)

    print("\n5. Live stream")
    got = []
    try:
        with httpx.stream("GET", f"{a.base}/tracking/stream", timeout=8) as r:
            t1 = time.time()
            for line in r.iter_lines():
                if line.startswith("data:"):
                    got.append(line)
                if len(got) >= 1 or time.time() - t1 > 6:
                    break
    except httpx.ReadTimeout:
        pass
    ok = bool(got) and '"snapshot"' in got[0]
    check("stream sends a snapshot", ok,
          "" if ok else "behind nginx? check proxy_buffering off on /api/tracking/stream")

    print("\n6. Cleanup")
    c.delete(f"/tracking/geofences/{gid}")
    c.post("/tracking/vehicles", json=[{"id": VID, "name": "Smoke test", "capacity": 1, "active": False}])
    print("  geofence removed, SMOKE-1 deactivated")

    print(f"\n{sum(results)} of {len(results)} checks passed.")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
