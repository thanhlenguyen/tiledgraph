-- =============================================================================
-- GeoRouting Lab — 002_tracking_schema.sql
-- Phase 1 (real-time tracking) + Phase 4 (geofences, ETA, dynamic re-planning)
--
-- Run once (safe to re-run):
--   docker compose exec -T postgis psql -U $POSTGRES_USER -d geodb < sql/002_tracking_schema.sql
--
-- If the TimescaleDB extension is installed in your database image, the
-- positions table becomes a hypertable automatically (faster time queries,
-- compression, automatic retention). Without it everything still works.
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE SCHEMA IF NOT EXISTS tracking;

-- -----------------------------------------------------------------------------
-- VEHICLES
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tracking.vehicles (
    id          TEXT PRIMARY KEY,                 -- e.g. plate number or device id
    name        TEXT,
    depot       GEOMETRY(Point, 4326),            -- where the route starts/ends
    capacity    INT  NOT NULL DEFAULT 100,        -- parcels (VROOM capacity)
    profile     TEXT NOT NULL DEFAULT 'auto',
    active      BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- -----------------------------------------------------------------------------
-- POSITIONS (GPS history) — one row per GPS fix
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tracking.positions (
    vehicle_id  TEXT NOT NULL,
    ts          TIMESTAMPTZ NOT NULL,             -- time on the device
    geom        GEOMETRY(Point, 4326) NOT NULL,
    speed_kmh   REAL,
    heading     REAL,
    accuracy_m  REAL,
    battery     REAL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS positions_vehicle_ts_idx ON tracking.positions (vehicle_id, ts DESC);
CREATE INDEX IF NOT EXISTS positions_geom_idx       ON tracking.positions USING GIST (geom);

-- Use TimescaleDB when available (it is in the PoC docker-compose):
--   • hypertable        positions split into 1-day chunks → fast time-range queries
--   • compression       chunks older than 7 days compressed (typically 90%+ smaller)
--   • retention         raw GPS older than 90 days deleted automatically
--   • positions_hourly  per-vehicle hourly summary, refreshed every 30 min, kept 2 years
--                       (so you keep fleet statistics after raw GPS is deleted)
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb') THEN
        RAISE NOTICE 'TimescaleDB not installed: tracking.positions is a normal table. '
                     'Delete old rows yourself, e.g. nightly: DELETE FROM tracking.positions WHERE ts < now() - interval ''90 days'';';
        RETURN;
    END IF;

    CREATE EXTENSION IF NOT EXISTS timescaledb;
    PERFORM create_hypertable('tracking.positions', 'ts', chunk_time_interval => interval '1 day',
                              if_not_exists => true, migrate_data => true);

    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.hypertables
                   WHERE hypertable_schema = 'tracking' AND hypertable_name = 'positions' AND compression_enabled) THEN
        ALTER TABLE tracking.positions SET (timescaledb.compress,
                                            timescaledb.compress_segmentby = 'vehicle_id',
                                            timescaledb.compress_orderby = 'ts DESC');
    END IF;
    PERFORM add_compression_policy('tracking.positions', interval '7 days', if_not_exists => true);
    PERFORM add_retention_policy('tracking.positions', interval '90 days', if_not_exists => true);

    IF NOT EXISTS (SELECT 1 FROM timescaledb_information.continuous_aggregates
                   WHERE view_schema = 'tracking' AND view_name = 'positions_hourly') THEN
        EXECUTE $v$
            CREATE MATERIALIZED VIEW tracking.positions_hourly
            WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS  -- real-time: includes the newest GPS
            SELECT vehicle_id,
                   time_bucket(interval '1 hour', ts)                AS hour,
                   COUNT(*)                                          AS fixes,
                   COUNT(*) FILTER (WHERE speed_kmh >= 5)            AS moving_fixes,
                   AVG(speed_kmh) FILTER (WHERE speed_kmh >= 5)      AS avg_moving_speed_kmh,
                   MAX(speed_kmh)                                    AS max_speed_kmh,
                   MIN(ts)                                           AS first_fix,
                   MAX(ts)                                           AS last_fix
            FROM tracking.positions
            GROUP BY vehicle_id, time_bucket(interval '1 hour', ts)
            WITH NO DATA $v$;
    END IF;
    -- Real-time mode (also fixes a summary created earlier without it)
    ALTER MATERIALIZED VIEW tracking.positions_hourly SET (timescaledb.materialized_only = false);
    PERFORM add_continuous_aggregate_policy('tracking.positions_hourly',
                                            start_offset => interval '3 days', end_offset => interval '1 hour',
                                            schedule_interval => interval '30 minutes', if_not_exists => true);
    PERFORM add_retention_policy('tracking.positions_hourly', interval '730 days', if_not_exists => true);

    RAISE NOTICE 'TimescaleDB: tracking.positions is a hypertable (compress after 7 days, delete after 90 days); '
                 'tracking.positions_hourly summary kept 2 years.';
END $$;

-- -----------------------------------------------------------------------------
-- GEOFENCES
--   kind     depot | customer | restricted | zone
--   alert_on enter | exit | both | none   (which crossings create an event)
--   Typical use: restricted → alert on enter; zone (assigned area) → alert on exit
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tracking.geofences (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'zone'
                CHECK (kind IN ('depot', 'customer', 'restricted', 'zone')),
    alert_on    TEXT NOT NULL DEFAULT 'both'
                CHECK (alert_on IN ('enter', 'exit', 'both', 'none')),
    geom        GEOMETRY(MultiPolygon, 4326) NOT NULL,
    active      BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS geofences_geom_idx ON tracking.geofences USING GIST (geom);

-- -----------------------------------------------------------------------------
-- JOBS (deliveries / visits to make)
--   pending   → not in the active plan
--   assigned  → in the active plan, not reached yet
--   arrived   → vehicle is at the stop now
--   done / failed / cancelled → finished
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tracking.jobs (
    id               TEXT PRIMARY KEY,            -- your order / shipment id
    name             TEXT,
    geom             GEOMETRY(Point, 4326) NOT NULL,
    service_s        INT NOT NULL DEFAULT 120,    -- time spent at the stop
    demand           INT NOT NULL DEFAULT 1,      -- parcels
    tw_start         TIMESTAMPTZ,                 -- delivery window (optional)
    tw_end           TIMESTAMPTZ,
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'assigned', 'arrived', 'done', 'failed', 'cancelled')),
    assigned_vehicle TEXT REFERENCES tracking.vehicles(id) ON DELETE SET NULL,
    arrived_at       TIMESTAMPTZ,
    done_at          TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS jobs_status_idx ON tracking.jobs (status);
CREATE INDEX IF NOT EXISTS jobs_geom_idx   ON tracking.jobs USING GIST (geom);

-- -----------------------------------------------------------------------------
-- PLANS — a VROOM result. Only ONE plan is 'active' at a time.
-- Re-planning creates a 'draft'; a dispatcher approves it (→ active) or discards it.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tracking.plans (
    id           SERIAL PRIMARY KEY,
    status       TEXT NOT NULL DEFAULT 'draft'
                 CHECK (status IN ('draft', 'active', 'archived', 'discarded')),
    reason       TEXT,                            -- why it was created
    summary      JSONB,                           -- before/after comparison
    geometry     JSONB,                           -- {vehicle_id: [[lon,lat], ...]}
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    approved_at  TIMESTAMPTZ,
    approved_by  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS plans_one_active ON tracking.plans (status) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS tracking.plan_stops (
    plan_id          INT  NOT NULL REFERENCES tracking.plans(id) ON DELETE CASCADE,
    vehicle_id       TEXT NOT NULL,
    seq              INT  NOT NULL,
    job_id           TEXT NOT NULL REFERENCES tracking.jobs(id) ON DELETE CASCADE,
    planned_arrival  TIMESTAMPTZ,
    PRIMARY KEY (plan_id, job_id)
);
CREATE INDEX IF NOT EXISTS plan_stops_vehicle_idx ON tracking.plan_stops (plan_id, vehicle_id, seq);

-- -----------------------------------------------------------------------------
-- EVENTS — everything the dispatcher should know about
--   geofence_enter, geofence_exit, stop_arrived, stop_completed, stop_late,
--   vehicle_offline, vehicle_online, plan_activated, job_status
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS tracking.events (
    id            BIGSERIAL PRIMARY KEY,
    ts            TIMESTAMPTZ NOT NULL DEFAULT now(),
    type          TEXT NOT NULL,
    severity      TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info', 'warn', 'alert')),
    vehicle_id    TEXT,
    job_id        TEXT,
    geofence_id   INT,
    message       TEXT NOT NULL,
    data          JSONB,
    acknowledged  BOOLEAN NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS events_ts_idx      ON tracking.events (ts DESC);
CREATE INDEX IF NOT EXISTS events_vehicle_idx ON tracking.events (vehicle_id, ts DESC);
