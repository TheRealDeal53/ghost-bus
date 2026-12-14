# PostGIS for any architecture (the postgis/postgis image has no arm64 build).
FROM postgres:17
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-17-postgis-3 \
    && rm -rf /var/lib/apt/lists/*
