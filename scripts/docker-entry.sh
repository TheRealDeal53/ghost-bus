#!/usr/bin/env bash
# Fetch the static GTFS schedule into the data volume on first start, then run the command.
set -e
[ -f data/static/gtfs/trips.txt ] || python -c "from ghostbus.gtfs_static import GTFS; GTFS.download(only_if_missing=True)"
exec "$@"
