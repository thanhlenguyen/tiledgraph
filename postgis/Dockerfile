# =============================================================================
# Database image: your pgRouting/PostGIS image + TimescaleDB
#   PostgreSQL 18 · PostGIS 3.6 · pgRouting 4.0 · TimescaleDB 2.30.2
#
# Built automatically by docker compose (service "postgis"). First build ≈ 3-5 min.
# Same PostgreSQL major version as before (18), so your existing data volume
# keeps working: nothing to dump or restore.
#
# Stage 1 compiles TimescaleDB; stage 2 copies only the finished files into
# your original image, so no compilers end up in the database container.
# The build ends with a self-test: if TimescaleDB, PostGIS or pgRouting cannot
# be loaded, the build FAILS instead of producing a broken image.
# =============================================================================
ARG PG_IMAGE=pgrouting/pgrouting:18-3.6-4.0

FROM ${PG_IMAGE} AS build
ARG TIMESCALEDB_VERSION=2.30.2
# Checksum of the release archive: the build stops if the download was changed.
# (Same approach as the pgRouting image this is based on.)
ARG TIMESCALEDB_SHA256=a7003a70836477dc8d575d95a4c515d8a22ed219d0cb03b3640bb813f04e1b42
# Parallel compile jobs. Each uses ~0.5-1 GB RAM: lower it if the build is killed
# (docker compose build --build-arg BUILD_JOBS=2 postgis)
ARG BUILD_JOBS=4
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates curl cmake make gcc libc6-dev libssl-dev libkrb5-dev \
        libicu-dev; \
    # PostgreSQL headers must be EXACTLY the version of the server in this image.
    # Newer headers (the default from apt) can reference functions the older server
    # does not have, e.g. "undefined symbol: palloc0_mul" (added in 18.4).
    server_version="$(dpkg-query -W -f='${Version}' "postgresql-${PG_MAJOR}")"; \
    echo "PostgreSQL server in base image: ${server_version}"; \
    if ! apt-get install -y --no-install-recommends \
            "postgresql-server-dev-${PG_MAJOR}=${server_version}"; then \
        # apt.postgresql.org only keeps the newest version; older ones are on
        # the official archive, signed with the same key the base image uses.
        . /etc/os-release; \
        echo "deb [ signed-by=/usr/local/share/keyrings/postgres.gpg.asc ] https://apt-archive.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg-archive main" \
            > /etc/apt/sources.list.d/pgdg-archive.list; \
        apt-get update; \
        apt-get install -y --no-install-recommends \
            "postgresql-server-dev-${PG_MAJOR}=${server_version}"; \
    fi; \
    headers_version="$(dpkg-query -W -f='${Version}' "postgresql-server-dev-${PG_MAJOR}")"; \
    if [ "${headers_version}" != "${server_version}" ]; then \
        echo "ERROR: headers ${headers_version} do not match server ${server_version}"; exit 1; \
    fi; \
    curl -fsSL -o /tmp/ts.tar.gz \
        "https://github.com/timescale/timescaledb/archive/refs/tags/${TIMESCALEDB_VERSION}.tar.gz"; \
    echo "${TIMESCALEDB_SHA256}  /tmp/ts.tar.gz" | sha256sum -c -; \
    mkdir /src; \
    tar -xzf /tmp/ts.tar.gz -C /src --strip-components 1; \
    cd /src; \
    ./bootstrap -DREGRESS_CHECKS=OFF -DTAP_CHECKS=OFF -DWARNINGS_AS_ERRORS=OFF -DCMAKE_BUILD_TYPE=Release; \
    cd build; \
    make -j"${BUILD_JOBS}"; \
    make install DESTDIR=/out

FROM ${PG_IMAGE}
COPY --from=build /out/ /
# TimescaleDB must be loaded at server start. docker-compose.yml passes
# "-c shared_preload_libraries=timescaledb"; this is a fallback for `docker run`.
RUN echo "shared_preload_libraries = 'timescaledb'" >> /usr/share/postgresql/postgresql.conf.sample

# Self-test: start a throwaway server and load every extension.
# Any problem (missing symbol, wrong version, missing file) stops the build here.
RUN set -eux; \
    d="$(mktemp -d)"; \
    chown postgres:postgres "$d"; \
    gosu postgres initdb -D "$d/data" -U postgres --auth=trust > /dev/null; \
    gosu postgres pg_ctl -D "$d/data" -w -l "$d/log" \
        -o "-c shared_preload_libraries=timescaledb -c timescaledb.telemetry_level=off -c listen_addresses= -c unix_socket_directories=$d" \
        start > /dev/null; \
    gosu postgres psql -h "$d" -U postgres -d postgres -v ON_ERROR_STOP=1 -qAt \
        -c "CREATE EXTENSION timescaledb" \
        -c "CREATE EXTENSION postgis" \
        -c "CREATE EXTENSION pgrouting" \
        -c "SELECT 'SELF-TEST OK: ' || string_agg(extname || ' ' || extversion, ', ' ORDER BY extname) FROM pg_extension WHERE extname <> 'plpgsql'"; \
    gosu postgres pg_ctl -D "$d/data" -m fast -w stop > /dev/null; \
    rm -rf "$d"