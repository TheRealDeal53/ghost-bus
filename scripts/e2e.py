"""End-to-end check of the running docker compose stack: agency feed -> Kafka -> GhostDB -> API -> Prometheus -> Grafana.

  docker compose up -d --build kafka producer service prometheus grafana && python scripts/e2e.py

Then it restarts the Kafka broker and requires new positions to flow again without touching anything else.
"""
import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

DASH = json.load(open(Path(__file__).resolve().parents[1] / "monitoring/grafana/dashboards/ghostbus.json"))


def get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.load(r)


def prom(q):
    return get("http://localhost:9090/api/v1/query?" + urllib.parse.urlencode({"query": q}))["data"]["result"]


def value(q):
    r = prom(q)
    return float(r[0]["value"][1]) if r else 0.0


def wait(what, ok, seconds):
    t = time.time()
    while time.time() - t < seconds:
        try:
            if ok():
                print(f"ok   {what} ({time.time() - t:.0f} s)", flush=True)
                return
        except OSError:
            pass
        time.sleep(3)
    sys.exit(f"FAIL {what}: not within {seconds} s")


wait("rider API answers", lambda: get("http://localhost:8000/health")["ok"], 240)
wait("live positions stored", lambda: value("ghostbus_ingest_rows_total") > 0, 180)
wait("Prometheus scrapes the pipeline", lambda: value('up{job="pipeline"}') == 1, 60)
rules = get("http://localhost:9090/api/v1/rules")["data"]["groups"][0]["rules"]
assert len(rules) >= 5 and all(r["health"] in ("ok", "unknown") for r in rules), rules
print(f"ok   {len(rules)} alert rules loaded")
wait("Grafana has the dashboard", lambda: len(get("http://localhost:3000/api/dashboards/uid/ghostbus")["dashboard"]["panels"]) == len(DASH["panels"]), 60)
before = value("ghostbus_ingest_rows_total")
subprocess.run(["docker", "compose", "restart", "-t", "2", "kafka"], check=True)
wait("ingest resumes by itself after a broker restart", lambda: value("ghostbus_ingest_rows_total") > before + 50, 240)
for p in DASH["panels"]:
    for t in p["targets"]:
        assert prom(t["expr"]), f"panel {p['title']!r}: no data for {t['expr']}"
print(f"ok   all {len(DASH['panels'])} dashboard panels have data")
