#!/usr/bin/env bash
# =============================================================================
# apply_sql.sh — apply sql/000, 001, 002 to the RUNNING database.
# Needed once after upgrading an existing data volume (the files in sql/ only
# run automatically on an EMPTY volume). Safe to run again at any time.
#
#     docker compose up -d --build postgis
#     scripts/apply_sql.sh
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
PSQL=(docker compose exec -T postgis psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -q)

v=$(docker compose exec -T postgis psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c "SHOW server_version_num")
if [ "${v:0:2}" != "18" ]; then
    echo "This database runs PostgreSQL ${v:0:2}, the new image is 18."
    echo "Do NOT continue: move the data with scripts/migrate_to_timescale.sh (dump + restore) instead."
    exit 1
fi
for f in sql/0*.sql; do
    echo "== $f"
    set +e
    out=$("${PSQL[@]}" < "$f" 2>&1); rc=$?
    set -e
    echo "$out" | grep -iv "already exists\|skipping" | grep -v "^$" || true
    if [ "$rc" -ne 0 ]; then
        echo "FAILED in $f (nothing after the error in this file was applied). Fix the error above and run again."
        exit "$rc"
    fi
done
echo
docker compose exec -T postgis psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
  "SELECT extname, extversion FROM pg_extension WHERE extname IN ('postgis','pgrouting','timescaledb') ORDER BY 1;"
docker compose exec -T postgis psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -c \
  "SELECT 'tracking.positions is a hypertable: ' || (count(*) > 0) FROM timescaledb_information.hypertables WHERE hypertable_name = 'positions';"
