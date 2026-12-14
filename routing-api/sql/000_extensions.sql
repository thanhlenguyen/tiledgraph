-- =============================================================================
-- GeoRouting Lab — 000_extensions.sql
-- Runs FIRST when the database container starts with an EMPTY data volume
-- (docker-entrypoint-initdb.d runs files in name order: 000 → 001 → 002).
-- It never runs again on an existing volume; re-run files by hand if needed:
--   docker compose exec -T postgis psql -U $POSTGRES_USER -d geodb < sql/002_tracking_schema.sql
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pgrouting;      -- used by your other applications
CREATE EXTENSION IF NOT EXISTS timescaledb;

-- -----------------------------------------------------------------------------
-- Facilities used by the Facility tab, coverage and site selection.
-- Same structure app.py expects. If you restore your existing database
-- (scripts/migrate_to_timescale.sh), the restore replaces this empty table.
-- -----------------------------------------------------------------------------
CREATE SCHEMA IF NOT EXISTS topology;
CREATE TABLE IF NOT EXISTS topology.places (
    id      SERIAL PRIMARY KEY,
    name    TEXT,
    type    TEXT,                       -- hospital | clinic | police | fire station
    address TEXT,
    geom    GEOMETRY(Point, 4326)
);
CREATE INDEX IF NOT EXISTS places_geom_idx ON topology.places USING GIST (geom);
CREATE INDEX IF NOT EXISTS places_type_idx ON topology.places (LOWER(type));
