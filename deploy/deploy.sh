#!/usr/bin/env bash
# Test, deploy to production, verify the live site, and roll back automatically if it is not healthy.
set -euo pipefail
cd "$(dirname "$0")/.."
URL="${URL:-https://ghost-bus-one.vercel.app}"
PY="${PY:-.venv/bin/python}"
$PY deploy/prepare.py
[ -f deploy/vercel/engine/libghostdb.so ] || deploy/build_engine_linux.sh
export GHOSTDB_LIB="${GHOSTDB_LIB:-$(ls "$PWD"/engine/build/libghostdb.{dylib,so} 2>/dev/null | head -1)}"
T=python/tests
$PY -m pytest -q $T/test_live_api.py $T/test_commute.py & a=$!
$PY -m pytest -q $T/test_ghostbus.py $T/test_ingest.py $T/test_prediction.py $T/test_obs.py $T/test_monitoring.py $T/test_helper.py & b=$!
$PY -m pytest -q $T/test_browser.py & c=$!
wait $a  # each on its own line: with "&&" a failure here would not stop the script
wait $b
wait $c
find deploy/vercel -name __pycache__ -prune -exec rm -rf {} +
(cd deploy/vercel && npx -y vercel@latest deploy --prod --yes >/tmp/ghostbus-deploy.log 2>&1) || { tail -20 /tmp/ghostbus-deploy.log; exit 1; }
sleep 5
if ! $PY scripts/smoke.py "$URL"; then
  echo "unhealthy: rolling back"
  (cd deploy/vercel && npx -y vercel@latest rollback --yes)
  exit 1
fi
