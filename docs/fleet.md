# TiledGraph Fleet — Feature Guide

*As of 12 November 2026*

## Overview

Fleet shows every vehicle live on the TiledGraph map, warns dispatchers when something goes wrong, and re-plans routes from where vehicles are right now. It is built for dispatchers and operations staff; drivers only need a phone app that sends GPS.

What it does:

- **Live tracking** — positions, speed and status (moving, stopped, offline) update on the map within about 2 seconds.
- **Stop detection** — a stop is marked *arrived* when a vehicle stands within 60 m of it, and *done* when it drives away.
- **ETAs and late warnings** — every vehicle's remaining stops get an arrival time from Valhalla; a stop that will miss its delivery window raises a warning.
- **Geofences** — zones on the map raise alerts when vehicles enter or leave them (restricted areas, assigned zones, depots, customer sites).
- **Dynamic re-planning** — after a breakdown or new orders, VROOM re-plans all open stops from current positions. The result is a draft; nothing changes for drivers until a dispatcher approves it.
- **GPS history** — 90 days of GPS in TimescaleDB, plus a permanent daily archive (Parquet files) queried with DuckDB for long-term reports.
- **Map assistant** — questions such as “who is late?” or “how far did V2 drive this week?” can be asked in plain English or Arabic.

The feature lives in the **Fleet** tab of the sidebar and in five services of the Docker Compose stack: routing-api, tracking-worker, redis, postgis (with TimescaleDB) and gps-archive.

## How it works

```mermaid
flowchart TB
    phones["<b>Phones and trackers</b><br/>Traccar Client or own app<br/>GPS every 5–10 s"]
    browser["<b>Dispatcher's browser</b><br/>Fleet tab, live map<br/>approves re-plans"]
    vroom["<b>VROOM</b><br/>plans all open stops<br/>from live positions"]
    api["<b>routing-api</b><br/>checks keys, queues GPS<br/>live stream, re-planning"]
    redis["<b>Redis</b><br/>GPS queue<br/>latest positions"]
    worker["<b>tracking-worker (one)</b><br/>geofences, stops, offline<br/>ETAs, late warnings"]
    valhalla["<b>Valhalla</b><br/>road routes for ETAs"]
    pg["<b>PostgreSQL 18</b><br/>TimescaleDB: 90 days GPS<br/>stops, plans, events"]
    archiver["<b>gps-archive</b><br/>writes finished days<br/>late GPS rewritten"]
    parquet["<b>Parquet archive</b><br/>every day, kept for good<br/>DuckDB reports, assistant"]

    phones -- GPS --> api
    api -- live stream --> browser
    api -- re-plan --> vroom
    api -- queue GPS --> redis
    redis -- live updates --> api
    redis -- GPS batches --> worker
    worker -- live updates --> redis
    worker -- ETAs --> valhalla
    worker -- writes --> pg
    pg -- finished days --> archiver
    archiver -- Parquet --> parquet

    style worker stroke-width:3px
```

Phones send GPS to routing-api, which only checks it and puts it on the Redis queue, so receiving GPS stays fast even when the database is busy. The single tracking-worker turns each batch into positions, geofence alerts, stop arrivals and ETAs, stores them in PostgreSQL, and publishes updates that routing-api streams to every open Fleet tab. VROOM runs only when a dispatcher re-plans, and gps-archive copies each finished day to Parquet files that DuckDB reads for long-term reports.

## Using the Fleet tab

Open the **Fleet** tab in the sidebar; the header shows **● Live** when updates are streaming and **Reconnecting…** while the connection recovers on its own.

**At the top** — four numbers: vehicles moving, stopped, offline, and stops that will be late. A red border on *late stops* means action is needed.

**Vehicles list** — late vehicles first. Each row shows status, speed, the next stop with its ETA (Riyadh time), and **+N min** in red when that stop will miss its window. An *unavailable* tag marks a vehicle left out of planning.

**Vehicle details** — click a row or a marker:

- last GPS time and battery level
- remaining stops with ETA; late stops in red, the stop it is standing at marked 📍
- a grey line for where it has been (last 60 min) and a coloured line for the route ahead
- **Re-plan without …** (or **Make available again** if it was left out)

**Events** — newest first: amber = warning, red = alert. Click an event to jump to its vehicle. When you are on another tab, a red counter on **Fleet** shows new warnings and alerts.

**Map layers** — tick *Stops* and *Geofences* on or off. Untick *Vehicles on map* to hide the vehicles; otherwise they stay visible on every tab.

**Add geofence** — type a name, choose the kind and a radius (50–3,000 m), press **Click map to place**, then click the map. Click a geofence on the map to see it or delete it.

| On the map | Meaning |
| --- | --- |
| Vehicle circle, green ring | Moving |
| Vehicle circle, plain | Stopped |
| Vehicle circle, grey and faded | Offline (no GPS for 5 min) |
| Vehicle circle, pulsing red ring | Has late stops |
| Vehicle circle, white ring, larger | Selected |
| Stop dot: grey / blue / amber / green / red | Pending / assigned / arrived / done / failed |
| Geofence: red / blue / green / amber dashed | Restricted / zone / customer / depot |

Leaving the Fleet tab clears the selected vehicle; a draft plan waiting for approval stays until you approve or discard it.

## Stops, arrivals, ETAs and late warnings

A stop (a *job*) moves from pending to done on its own, from GPS alone: the driver does not have to press anything, though a driver app can also close stops itself.

```mermaid
stateDiagram-v2
    direction LR
    Pending --> Assigned: plan approved
    Assigned --> Arrived: within 60 m, stopped
    Arrived --> Done: drove 120 m away, or driver app
    Assigned --> Cancelled: dispatcher
    Arrived --> Failed: driver app
```

A stop VROOM cannot fit in an approved plan goes back to pending until the next re-plan.

**Arrival** — a stop becomes *arrived* when a vehicle reports a position within **60 m** of it while moving slower than **5 km/h**. The next three planned stops are checked, so a driver who swaps two stops is still detected; the event then says *out of planned order*.

**Completion** — the stop becomes *done* when the vehicle drives more than **120 m** away (setting `TRACKING_AUTO_COMPLETE=0` turns this off so that only the driver app closes stops). The event records how long the vehicle stayed.

**Driver app** — can mark a stop *done*, *failed* or *cancelled* at any time (see [Connecting vehicles](#connecting-vehicles)). A failed stop raises a warning.

**ETA** — for each vehicle, Valhalla routes from its current position through its remaining stops (up to 20). ETA of a stop = now + driving time to it + service time at every stop before it.

- recomputed every **60 s**, after the vehicle has moved **300 m**, and whenever its stops change
- shown in Riyadh time (`TRACKING_TZ`)
- if Valhalla cannot be reached, a rough estimate is used (straight line × 1.4 at 30 km/h) and the vehicle panel says *ETA estimated*

**Late warning** — when a stop's ETA is more than **2 minutes** past the end of its delivery window, a *stop late* warning is raised, once per stop. Approving a new plan resets this, so the stop is judged again under the new plan. Stops without a window are never late.

**Offline** — a vehicle that sends no GPS for **5 minutes** becomes offline (warning); a *vehicle online* event follows when it reports again. Offline vehicles keep their last position on the map, greyed out.

## Geofences and alerts

A geofence is a zone on the map; every GPS position is checked against all zones, and crossing a zone's edge creates an event. The kind decides which crossings matter:

| Kind | Typical use | Alerts on | Severity |
| --- | --- | --- | --- |
| Restricted | Road works, no-go areas | Enter | Alert (red) |
| Zone | A driver's assigned area | Exit | Warning (amber) |
| Depot | Warehouse, yard | Enter and exit | Info |
| Customer | Large customer site | Enter and exit | Info |

The Fleet tab creates circles; the API also accepts any GeoJSON polygon and lets you override which crossings alert (`enter`, `exit`, `both`, `none`). Positions reported with GPS accuracy worse than 100 m are not used for geofences, to avoid false alarms. A new or deleted geofence takes effect for all vehicles at once.

All events, by type:

| Event | Severity | When |
| --- | --- | --- |
| `geofence_enter` | Alert for restricted, else info | Vehicle enters a zone |
| `geofence_exit` | Warning for zone, else info | Vehicle leaves a zone |
| `stop_arrived` | Info | Within 60 m of a stop and stopped |
| `stop_completed` | Info | Drove 120 m away from an arrived stop |
| `stop_late` | Warning | ETA more than 2 min past the window end |
| `job_status` | Warning if failed, else info | Driver app or dispatcher closed a stop |
| `vehicle_offline` | Warning | No GPS for 5 minutes |
| `vehicle_online` | Info | Reporting again after being offline |
| `plan_activated` | Info | A dispatcher approved a plan |
| `vehicle_availability` | Info | Vehicle made available or unavailable |

Events are stored in `tracking.events` and pushed to the Fleet tab instantly. To forward warnings and alerts to Slack, Teams or another system, set `TRACKING_EVENT_WEBHOOK_URL`: each warning or alert is sent there as a JSON `POST`.

## Dynamic re-planning

Re-planning never changes anything by itself: it produces a draft, and drivers' routes change only when a dispatcher approves it.

1. Press **Re-plan open stops**, or **Re-plan without …** in a vehicle's panel after a breakdown or end of shift.
2. VROOM plans every open stop (pending or assigned). Each vehicle starts where it is now (or at its depot if it is offline or has never reported) and ends at its depot; capacities and delivery windows are respected. A stop a vehicle is standing at stays with that vehicle.
3. The draft card shows what would change, and the map shows the draft routes as dashed lines with numbered stops.
4. **Approve plan** makes it active: stops are reassigned, ETAs are recomputed within a minute, and the old plan is archived. **Discard** throws the draft away.

How to read the draft card:

| Line | Meaning |
| --- | --- |
| Late stops *before → after* | Stops expected to miss their window now vs. with the draft (green when it improves) |
| Stops moved between vehicles | Stops that would change driver |
| New stops added | Pending stops not yet in any plan, e.g. new orders |
| Could not fit | Stops VROOM could not place (capacity, windows, unreachable); they go back to pending |
| Total driving | Sum of driving time across all vehicles |

**Unavailable vehicles** — a vehicle left out of an approved plan stays out of every later re-plan, so a broken-down van does not quietly get stops back. It shows an *unavailable* tag; **Make available again** in its panel brings it back for the next re-plan.

**Stale drafts** — approving a draft older than 15 minutes shows a warning, because vehicles have moved since it was made; re-plan again to be safe.

Only one plan is active at a time. The map assistant can create drafts but can never approve them. If a dispatcher key is set (`TRACKING_DISPATCH_KEY`), the Fleet tab asks for it once before the first approval.

## Connecting vehicles

A vehicle needs two things: a record (its id, name, depot and capacity) and a device that sends GPS under that id. Positions from an unknown id are still stored, but the vehicle appears in the Fleet tab only once its record exists.

**1. Create the vehicles** (once):

```bash
curl -X POST https://<server>/api/tracking/vehicles \
  -H "Content-Type: application/json" -H "X-Dispatch-Key: <dispatch key>" \
  -d '[{"id":"TRK-204","name":"Van 204","depot":{"lon":46.68,"lat":24.71},"capacity":120,"profile":"auto"}]'
```

**2a. Your own driver app** — send GPS in batches of up to 1,000 positions:

```bash
curl -X POST https://<server>/api/tracking/positions \
  -H "Content-Type: application/json" -H "X-Device-Key: <ingest key>" \
  -d '{"positions":[{"vehicle_id":"TRK-204","lon":46.6812,"lat":24.7134,"ts":"2026-11-12T08:15:02Z","speed_kmh":38,"heading":92,"accuracy_m":6,"battery":81}]}'
```

- `ts` may be ISO-8601, Unix seconds or Unix milliseconds; a time more than 2 minutes in the future is replaced by the server time.
- Only `vehicle_id`, `lon` and `lat` are required; speed matters for stop detection, accuracy for geofences.
- Send every 5–10 seconds while driving. When the phone has no signal, keep the positions and send them later: late GPS is stored and added to the history archive.
- Close a stop from the app: `POST /api/tracking/jobs/{id}/status` with `{"status":"done"}` (or `failed`, `cancelled`, plus an optional `note`).

**2b. Traccar Client (free, Android and iOS)** — no app development needed:

1. Install Traccar Client on the driver's phone.
2. Device identifier: the vehicle id, e.g. `TRK-204`.
3. Server URL: `https://<server>/api/tracking/osmand?key=<ingest key>`
4. Frequency: 10 seconds; enable the service.

Both the classic OsmAnd format (speed in knots) and Traccar's newer JSON format (speed in m/s) are converted automatically.

**Adding stops** — jobs come from your order system:

```bash
curl -X POST https://<server>/api/tracking/jobs -H "Content-Type: application/json" -H "X-Dispatch-Key: <dispatch key>" \
  -d '[{"id":"ORD-88231","name":"Al Olaya, building 12","lon":46.6853,"lat":24.6941,"service_s":180,"demand":1,"tw_start":"2026-11-12T09:00:00+03:00","tw_end":"2026-11-12T12:00:00+03:00"}]'
```

New jobs start as *pending*; they get a vehicle at the next approved re-plan.

**Bad GPS is filtered** — a jump that would mean driving faster than 250 km/h is dropped as a glitch. If the next position agrees with the jumped-to place, the vehicle really moved there and is accepted, so a single bad reading never freezes a vehicle.

## API reference

All paths below are served under `/api/tracking` through nginx (port 3001 in the PoC). *Device* = header `X-Device-Key` (or `?key=`) when `TRACKING_INGEST_KEY` is set; *Dispatch* = header `X-Dispatch-Key` when `TRACKING_DISPATCH_KEY` is set; *—* = no key checked.

| Method | Path | Purpose | Key |
| --- | --- | --- | --- |
| POST | `/positions` | GPS in, batches of up to 1,000 | Device |
| GET, POST | `/osmand` | GPS from Traccar Client / OsmAnd | Device |
| GET | `/stream` | Live updates (Server-Sent Events) | — |
| GET | `/fleet` | All vehicles: position, status, next stop, ETA | — |
| GET | `/vehicles/{id}` | One vehicle: stops + ETAs, trail, route ahead, events | — |
| POST | `/vehicles` | Create or update vehicles | Dispatch |
| POST | `/vehicles/{id}/availability` | Include or exclude a vehicle from planning | Dispatch |
| GET | `/geofences` | Active geofences (GeoJSON) | — |
| POST | `/geofences` | Create a circle or polygon geofence | Dispatch |
| DELETE | `/geofences/{id}` | Deactivate a geofence | Dispatch |
| GET | `/jobs?scope=open\|today\|all` | Stops (GeoJSON) | — |
| POST | `/jobs` | Create or update stops | Dispatch |
| POST | `/jobs/{id}/status` | Mark done / failed / cancelled / pending | Device or Dispatch |
| POST | `/replan` | Create a draft plan (`exclude_vehicles`, `include_vehicles`) | — |
| GET | `/plans` | Active plan and recent drafts | — |
| GET | `/plans/{id}` | One plan: summary, stops, map layers | — |
| POST | `/plans/{id}/approve` | Make a draft the active plan | Dispatch |
| POST | `/plans/{id}/discard` | Throw a draft away | — |
| GET | `/events?limit&vehicle_id&minutes&min_severity` | Event history | — |
| POST | `/events/{id}/ack` | Mark an event acknowledged | — |
| GET | `/stats/hourly?vehicle_id&days` | Hourly activity per vehicle (TimescaleDB) | — |
| GET | `/history/daily?date_from&date_to&vehicle_id` | Daily km, moving hours, max speed (DuckDB) | — |
| GET | `/history/speed_grid?bbox&hour_from&hour_to` | Average speed per map cell and hour (DuckDB) | — |
| GET | `/history/status` | Archive coverage and size | — |
| GET | `/status` | Health: queue length, worker heartbeat | — |

FastAPI also lists every endpoint with its parameters at `/docs` on the routing-api container. Port 5000 is not published to the host in the PoC compose file, so open it from inside the Docker network or add a `127.0.0.1:5000:5000` port mapping while developing.

## Map assistant

The **Ask the map** assistant answers fleet questions in English or Arabic and draws the answer on the map. It can read everything and create draft plans, but it can never approve a plan, change a stop or edit a geofence.

| Ask, for example | What it does |
| --- | --- |
| “Fleet status”, “Who is late?” | Counts by status, late stops, each vehicle's next stop and ETA |
| “Where is TRK-204?” | That vehicle's status, remaining stops with ETAs, recent events, route ahead on the map |
| “Any alerts in the last hour?” | Recent events, optionally warnings and alerts only |
| “Which vehicle can reach my point fastest?” (after **Pick point**) | Live vehicles ranked by real driving time |
| “Re-plan without TRK-204” | Creates a draft and reports late stops before → after; you approve it in the Fleet tab |
| “How far did TRK-204 drive this week?” | Daily km and moving hours from the GPS archive |

Times in the answers are already Riyadh time. With `AGENT_PROVIDER=mock` (no AI model, for testing) only keyword phrasings work: “fleet status”, “who is late”, “alerts”, “nearest vehicle”, “replan without TRK-204”, a vehicle id such as “TRK-204”, and “how far did TRK-204 drive”.

## GPS history and analytics

GPS is kept in two places: the last 90 days in TimescaleDB for live work, and every finished day forever in compressed Parquet files that DuckDB reads for long-term reports.

| | TimescaleDB (in PostgreSQL) | Parquet archive (DuckDB) |
| --- | --- | --- |
| Holds | Every fix of the last 90 days | Every finished UTC day, kept until you delete it |
| Stored in | `tracking.positions` (1-day chunks) | `${DATA_DIR}/gps-archive/date=YYYY-MM-DD/` |
| Compression | Chunks older than 7 days | zstd Parquet |
| Used by | Trails, ETAs, hourly stats | Daily reports, speed grid, assistant |
| Written by | tracking-worker, continuously | gps-archive, every hour |

**Hourly summary** — `tracking.positions_hourly` keeps, per vehicle and hour, the number of fixes, moving time, average moving speed and top speed. It updates itself every 30 minutes, includes the newest GPS immediately, and is kept for 2 years, so statistics survive after the raw GPS is deleted. Read it with `GET /api/tracking/stats/hourly`.

**Daily archive** — the gps-archive service writes each UTC day 6 hours after it ends, as two files: `positions.parquet` (every fix) and `daily.parquet` (per vehicle: fixes, km, moving hours, top speed). Distance ignores gaps over 5 minutes and GPS jumps over 200 km/h.

**Late GPS** — a phone that uploads days later is handled: the worker flags the day and the archiver rewrites it with the late fixes. An archived day is never replaced by an empty export, even after the database has deleted that day.

**Reports** — `GET /api/tracking/history/daily` (km, moving hours, top speed per vehicle and day) and `/history/speed_grid` (average speed per small map cell for chosen hours of the day: the starting point for road speed profiles).

Useful commands:

```bash
docker compose exec gps-archive python gps_archive.py --status          # days archived, size
docker compose exec gps-archive python gps_archive.py --once            # archive now instead of waiting
docker compose exec gps-archive python gps_archive.py --day 2026-11-10  # (re)write one day
```

Plan on roughly 10–20 bytes per GPS fix in the archive for real data; synthetic test data compresses far more.

## Configuration

Every setting has a working default; set only what you want to change, in `.env` or in the service's `environment` in `docker-compose.yml`, then restart routing-api, tracking-worker and gps-archive.

| Variable | Default | What it controls |
| --- | --- | --- |
| `TRACKING_INGEST_KEY` | *(empty = open)* | Key devices must send with GPS |
| `TRACKING_DISPATCH_KEY` | *(empty = open)* | Key needed to approve plans and edit vehicles, stops, geofences |
| `TRACKING_TZ` | `Asia/Riyadh` | Time zone of ETAs and times shown |
| `TRACKING_OFFLINE_AFTER_S` | 300 | Seconds without GPS before a vehicle is offline |
| `TRACKING_ARRIVE_RADIUS_M` | 60 | Distance to a stop that counts as arrived |
| `TRACKING_DEPART_RADIUS_M` | 120 | Distance that counts as having left a stop |
| `TRACKING_AUTO_COMPLETE` | 1 | 1 = leaving a stop marks it done; 0 = only the driver app closes stops |
| `TRACKING_LATE_GRACE_S` | 120 | Tolerance past a window's end before a stop is late |
| `TRACKING_ETA_INTERVAL_S` | 60 | Recompute ETAs at least this often (seconds) |
| `TRACKING_ETA_MOVE_M` | 300 | … or after the vehicle moved this far (metres) |
| `TRACKING_MAX_SPEED_KMH` | 250 | Faster jumps are dropped as GPS glitches |
| `TRACKING_EVENT_WEBHOOK_URL` | *(empty)* | Where warnings and alerts are POSTed |
| `TRACKING_ETA_THREADS` | 4 | ETAs computed in parallel by the worker |
| `TRACKING_BATCH` | 2000 | GPS fixes the worker takes from the queue at once |
| `TRACKING_WORKER_NAME` | `worker-1` | Fixed name: a restarted worker resumes its own backlog |
| `GPS_ARCHIVE_AFTER_HOURS` | 6 | Hours after midnight UTC before a day is archived |
| `GPS_ARCHIVE_DIR` | `/archive` | Archive folder inside the containers (`${DATA_DIR}/gps-archive` on the host) |
| `GPS_DB_RETENTION_DAYS` | 90 | Days of raw GPS in the database; older reports read the archive |
| `DUCKDB_MEMORY_LIMIT` | `2GB` | Memory one history query may use |
| `DUCKDB_THREADS` | 4 | CPU threads per history query |
| `DUCKDB_CONCURRENT_QUERIES` | 2 | History queries run at the same time |
| `REDIS_URL` | `redis://redis:6379/0` | Queue and live state |
| `VALHALLA_URL` | `http://valhalla:8002` | Routing for ETAs |
| `VROOM_URL` | `http://vroom:3000` | Route optimisation for re-planning |

The database keeps raw GPS for 90 days and compresses it after 7 days. Those two periods are set in `sql/002_tracking_schema.sql`; changing them means editing the retention and compression policies in the database, not an environment variable.

## Deployment and operations

Fleet runs as five services of the TiledGraph Docker Compose stack; nothing else needs installing.

| Service | Image | Role |
| --- | --- | --- |
| postgis | `tiledgraph/postgis:18-timescale` | PostgreSQL 18 + PostGIS 3.6 + pgRouting 4.0 + TimescaleDB 2.30.2 |
| redis | `redis:7.4-alpine` | GPS queue, latest positions, live updates; data kept across restarts |
| routing-api | `tiledgraph/routing-api:local` | API, live stream, re-planning, assistant |
| tracking-worker | `tiledgraph/routing-api:local` | Turns GPS into status, stops, ETAs and events — **exactly one** |
| gps-archive | `tiledgraph/routing-api:local` | Writes finished days to Parquet, hourly |

**First-time setup** (existing database: nothing to dump or restore, same PostgreSQL 18 data):

1. Back up: `docker compose exec postgis pg_dump -U <user> -Fc <db> > backup.dump`
2. Build the database image: `docker compose build postgis`. The build ends with `SELF-TEST OK: pgrouting 4.0.1, postgis 3.6.4, timescaledb 2.30.2`; without that line, do not continue.
3. Restart it: `docker compose up -d postgis`
4. Create TimescaleDB and the tracking tables: `scripts/apply_sql.sh` (safe to run again; stops at the first error).
5. Start everything: `docker compose up -d --build`
6. Check: `docker compose exec routing-api python /scripts/smoke_test_tracking.py --base http://localhost:5000` → 9 of 9 checks.

**Health** — `GET /api/tracking/status` should show `"worker": "running"`, a heartbeat under 30 seconds and `waiting_for_worker` near 0. A growing `waiting_for_worker` means GPS is arriving faster than the worker processes it. A stale heartbeat means the worker is stuck or stopped: check `docker compose logs tracking-worker`, then `docker compose restart tracking-worker` (Docker Compose does not restart an unhealthy container by itself).

**One worker only** — the worker keeps per-vehicle state (which zone it is in, which stop it is at). Never scale tracking-worker above 1; GPS that arrives while it restarts waits safely in the Redis queue.

**Backups** — back up the database and the `${DATA_DIR}/gps-archive` folder (the archive is the only copy of GPS older than 90 days). When restoring a dump into a TimescaleDB database, run `SELECT timescaledb_pre_restore();` before `pg_restore` and `SELECT timescaledb_post_restore();` after it.

**Upgrading TimescaleDB** — change `TIMESCALEDB_VERSION` and its `TIMESCALEDB_SHA256` in `postgis/Dockerfile`, rebuild (wait for the self-test line), restart postgis, then run `ALTER EXTENSION timescaledb UPDATE;` as the first command of a fresh `psql -X` session.

**Do not** switch back to the plain `pgrouting/pgrouting` image once TimescaleDB is installed: the GPS tables cannot be read without it. Restore the backup instead.

## Testing

Test in four steps, from a quick automatic check to a real phone on the road.

**1. Smoke test (30 seconds, safe on a live system)** — uses its own vehicle SMOKE-1 and a geofence in empty desert, never re-plans, and cleans up after itself:

```bash
docker compose exec routing-api python /scripts/smoke_test_tracking.py --base http://localhost:5000
```

It checks Redis, the worker, GPS in, history, geofence enter and exit, and the live stream: expect *9 of 9 checks passed*.

**2. Fleet simulator** — 6 virtual vans drive real roads from Valhalla and deliver 36 stops, sending GPS every 2 seconds. After 2 minutes SIM-3 breaks down; after 3 minutes 4 urgent orders arrive. Watch the Fleet tab, then press **Re-plan without SIM-3** and approve.

```bash
python scripts/simulate_fleet.py --base http://localhost:3001/api
```

| Option | Default | Use |
| --- | --- | --- |
| `--center lon,lat` | 46.68,24.71 (Riyadh) | Depot; must be inside your Valhalla tiles |
| `--radius-km` | 10 | How far from the depot stops are placed |
| `--jobs-file file.csv` | *(random)* | Real addresses instead of random stops: `lon,lat[,name]` |
| `--vehicles` / `--jobs` | 6 / 36 | Fleet size and number of stops |
| `--speed` | 5 | Time runs 5× faster; keep speed × 40 km/h under 250 |
| `--no-breakdown`, `--no-new-jobs` | | Switch off the scripted incidents |
| `--duration` | 0 (until Ctrl+C) | Stop after N seconds |
| `--key`, `--dispatch-key` | | When the security keys are set |
| `--reset` | | Print the commands that remove all simulation data |

The simulator places every stop on a road reachable from the depot and back, cancels any stop VROOM still cannot reach, and cancels open stops from earlier simulator runs (ids starting `SIM-` only). ETAs assume real driving speed, so simulated vans arrive earlier than their ETA.

**3. Real addresses** — export addresses as CSV and pass them with `--jobs-file`, for example from your facilities table:

```bash
docker compose exec -T postgis psql -U $POSTGRES_USER -d $POSTGRES_DB -c \
  "\copy (SELECT ST_X(geom), ST_Y(geom), name FROM topology.places ORDER BY random() LIMIT 40) TO STDOUT CSV HEADER" > addresses.csv
```

**4. A real phone** — the most realistic test:

1. Create vehicle `PHONE-1` (see [Connecting vehicles](#connecting-vehicles)).
2. In Traccar Client: identifier `PHONE-1`, server `http://<PC Wi-Fi IP>:3001/api/tracking/osmand`, frequency 10 s.
3. On a Windows PC with WSL, allow inbound port 3001 in Windows Firewall and use the Windows IP from `ipconfig`.
4. Walk or drive: the phone appears live. Add a geofence around a nearby street and walk in and out of it to trigger alerts.

Tracking and geofences work anywhere; ETAs and re-planning need Valhalla tiles that cover where the phone is.

## Troubleshooting

Most problems show up first in `GET /api/tracking/status` or in `docker compose logs tracking-worker`; check those two before anything else.

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Fleet tab says *No vehicles yet* | No vehicle records, or no GPS sent yet | Create vehicles, or run the simulator; new vehicles appear without reloading |
| Header stays on *Reconnecting…* | routing-api down, or nginx buffering the stream | Check routing-api health; `/api/tracking/stream` in `config/nginx.conf` needs `proxy_buffering off` |
| Vehicles on the map do not move | Worker not running | `/api/tracking/status`; `docker compose restart tracking-worker` |
| Re-plan fails: *Unfound route(s) from location [lon,lat]* | A stop Valhalla cannot reach (outside the tiles, private compound, cut-off road) | Fix or cancel that stop (`POST /jobs/{id}/status` `cancelled`); the simulator does this itself |
| Simulator: *Valhalla cannot route around the depot* | Your tiles do not cover the depot area | `--center lon,lat` inside your tiles; check the `.pbf` in `${DATA_DIR}/pbf` |
| Vehicle panel says *ETA estimated* | Worker cannot reach Valhalla | Check the valhalla container and `VALHALLA_URL` |
| No late warnings | Stops have no window end, or the warning was already sent once | Send `tw_end` with jobs; a new approved plan re-arms the warning |
| A vehicle freezes, then jumps | Fixes rejected as faster than 250 km/h | Real GPS: recovers on the next agreeing fix. Simulator: keep `--speed` × 40 under 250 |
| History report is empty for today | Days are archived 6 h after midnight UTC | Today's data is in `/stats/hourly`; `gps_archive.py --once` to archive finished days now |
| Build: *unicode/ucol.h: No such file* | ICU headers missing | Fixed in `postgis/Dockerfile` (`libicu-dev`) |
| Build stops with *Killed* | Docker out of memory while compiling | `docker compose build --build-arg BUILD_JOBS=2 postgis` |
| *undefined symbol: palloc0_mul* on `CREATE EXTENSION timescaledb` | TimescaleDB compiled against newer PostgreSQL headers than the server | Fixed: the Dockerfile matches header and server versions; rebuild and look for the *SELF-TEST OK* line |

## Security checklist

The PoC runs open so it is easy to test; before real drivers or anyone outside the team can reach it, work through this list. Live vehicle locations are personal data about drivers.

- [ ] Set `TRACKING_INGEST_KEY`, so nobody can send fake GPS.
- [ ] Set `TRACKING_DISPATCH_KEY`, so only dispatchers can approve plans and edit vehicles, stops and geofences.
- [ ] Put the TiledGraph site behind a login. Reading endpoints (`/fleet`, `/stream`, `/vehicles/{id}`, `/events`, history) show live and past locations with no key, and `/replan`, `/plans/{id}/discard` and `/events/{id}/ack` also accept requests without one.
- [ ] Serve the site over HTTPS, so phones send GPS and keys encrypted.
- [ ] Bind the database and internal services to `127.0.0.1` in `docker-compose.yml`: PostgreSQL 5432, Elasticsearch 9200, Valhalla 8002, VROOM 3003, Martin 3000, Typesense 8108. Elasticsearch is the most urgent: anyone who reaches it can delete your indices.
- [ ] Replace default passwords: pgAdmin (`admin`), Typesense API key (`xyz`).
- [ ] Set `AGENT_DEBUG_TOOLS=0` so the assistant's test endpoint is off.
- [ ] Tell drivers what is tracked and for how long (raw GPS 90 days in the database, the daily archive until you delete it), and decide how long to keep the archive. Saudi Arabia's Personal Data Protection Law (PDPL) applies to this data; confirm the exact obligations with your legal team.

## Limits and roadmap

One worker processed about 14,000 GPS fixes per second in testing (500 vehicles, 300 geofences, on a test machine), roughly 70 times what 1,000 vehicles reporting every 5 seconds produce (200 per second).

Current limits:

- ETAs cover the next 20 stops of each vehicle.
- Arrival needs at least one GPS report while the vehicle stands within 60 m of the stop; a phone reporting every 60 s at a 30-second stop can miss it, and the driver app should then close the stop.
- Only the end of a delivery window decides lateness; arriving too early is not flagged.
- Each vehicle has one depot, where every re-planned route starts (if it has no live position) and ends.
- ETAs use Valhalla's general road speeds, not real traffic, so rush hours are not reflected yet.
- The simulator's vans arrive earlier than their ETAs, because time runs faster in the simulation.

Next, Phase 2 uses the GPS now being collected:

1. **Map matching** — snap each trip to the roads actually driven (Valhalla `trace_attributes`).
2. **Speed profiles** — average real speed per road segment and hour of the day, starting from the speed grid already in the archive.
3. **Better ETAs and plans** — feed those speeds back into Valhalla, so ETAs, isochrones and VROOM plans reflect Riyadh traffic.

Other candidates: a simple driver app (stop list, proof of delivery, buffered GPS), customer arrival notifications from the ETAs, and a weekly report of km, moving hours and late stops per vehicle.
