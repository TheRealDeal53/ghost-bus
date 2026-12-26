#!/usr/bin/env bash
# Test, deploy to production, verify the live site, and roll back automatically if it is not healthy.
set -euo pipefail
cd "$(dirname "$0")/.."
URL="${URL:-https://ghost-bus-one.vercel.app}"
PY="${PY:-.venv/bin/python}"
$PY deploy/prepare.py
[ -f deploy/vercel/engine/libghostdb.so ] || deploy/build_engine_linux.sh
$PY -m pytest -q python/tests
find deploy/vercel -name __pycache__ -prune -exec rm -rf {} +
(cd deploy/vercel && vercel deploy --prod --yes >/tmp/ghostbus-deploy.log 2>&1) || { tail -20 /tmp/ghostbus-deploy.log; exit 1; }
sleep 5
if ! $PY scripts/smoke.py "$URL"; then
  echo "unhealthy: rolling back"
  (cd deploy/vercel && vercel rollback --yes)
  exit 1
fi
