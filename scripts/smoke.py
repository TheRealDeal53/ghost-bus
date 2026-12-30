"""Is a deployment actually healthy? Exit 1 if not. Run after every deploy (deploy/deploy.sh rolls back on failure).

  python scripts/smoke.py https://ghost-bus-one.vercel.app
"""
import json
import random
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/")
fails = []


def call(path, body=None, headers=None):
    req = urllib.request.Request(BASE + path, headers={"content-type": "application/json", "user-agent": "ghostbus-smoke/1.0", **(headers or {})},
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def finite(x):
    raise ValueError(f"{x} is not JSON")


def check(name, ok, info=""):
    print(("ok   " if ok else "FAIL ") + name, info)
    if not ok:
        fails.append(name)


def get(path):
    code, b = call(path)
    check(path, code == 200, code)
    return json.loads(b, parse_constant=finite) if code == 200 else {}


for p in ("/", "/health", "/app.js", "/search.js", "/commute.js", "/sw.js", "/icon-192.png", "/style.css", "/app.css", "/verdict.js", "/map.js", "/about", "/about.js", "/about.css", "/stops.json", "/routes.json", "/app.webmanifest", "/vendor/maplibre-gl.js"):
    check(p, call(p)[0] == 200)
s = get("/api/summary")
check("feed is fresh", s.get("feed_age_s", 1e9) < 180, s.get("feed_age_s"))
v = get("/api/vehicles").get("vehicles", [])
night = 1 <= time.gmtime(time.time() - 8 * 3600).tm_hour < 5
check("buses on the map", len(v) > (0 if night else 50), len(v))
one = get("/api/arrivals?stop_id=575&route=7&horizon_min=120")
check("one bus at one stop", one.get("route") == "7" and all(a["route"] == "7" for a in one["arrivals"]) and (one["arrivals"] or one["scheduled"]), len(one.get("arrivals", [])))
times = get("/api/commute/times?stop_id=575&route=7").get("times", {})
check("commute times", len(times.get("weekday", [])) > 40, {k: len(x) for k, x in times.items()})
c = get(f"/api/commute/check?stop_id=575&route=7&at={times['weekday'][30]}") if times else {}
check("commute check", c.get("state") in ("waiting", "passed", "on_time", "late", "early", "missing", "canceled", "not_left", "no_service"), c.get("state"))
code, _ = call("/api/commute/watch", {"stop_id": "575", "route": "7", "at": "08:00", "days": [1], "subscription": {"endpoint": "https://example.com/", "p256dh": "x", "auth": "x", "vapid": "x"}})
check("alerts go only to real push services", code == 400, code)
a = next((a for a in get("/api/arrivals?stop_id=575&horizon_min=60").get("arrivals", []) if a.get("day") and a["official"] < time.time() + 540), None)
if a:  # a report marked as a check (eight zeros): it goes the whole way, and is never counted as a rider's
    probe = f"{0:08x}{random.getrandbits(32):08x}"
    code, _ = call("/api/report", {"id": probe, "stop_id": "575", "trip": a["trip"], "day": a["day"], "came": True, "said": a["status"], "due": int(a["official"])})
    check("a rider's report is taken", code == 204, code)
    for _ in range(5):
        back = get(f"/api/reports?probe={probe}").get("reports", [])
        if back:
            break
        time.sleep(2)
    check("and can be read back", [r["id"] for r in back] == [probe], len(back))
mcp = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
code, b = call("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "next_bus", "arguments": {"stop": "3rd and pike", "route": "7", "toward": "downtown"}, "_meta": mcp}},
               {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "next_bus"})
said = json.loads(json.loads(b)["result"]["content"][0]["text"])["answer"] if code == 200 else ""
check("AI assistants get an answer", "7 toward" in said, said[:110] or code)
r = get("/api/reports")
check("rider reports", r.get("days") == 7 and not any(x["id"].startswith("00000000") for x in r["reports"]), len(r.get("reports", [])))
check("errors are listed", "days" in get("/api/errors"))
check("the alert worker is private", all(call(p, {})[0] in (404, 405) for p in ("/worker", "/worker.py", "/_py_subscribers/worker", "/api/worker")))
check("no source on the web", all(call(p)[0] == 404 for p in ("/worker.py", "/pyproject.toml", "/api/_commute.py")))
h = get("/api/health")
check("every health check", h.get("ok") is True, h.get("checks"))
p = get("/api/predictions").get("predictions", [])
check("predictions served", len(p) > (0 if night else 20), len(p))
check("ranges contain the estimate", all(e <= o <= l for *_, o, e, l in p))
check("estimates near the official time", all(abs(o - f) < 1200 for _, _, _, f, o, _, _ in p))
code, b = call("/api/query", {"sql": "SELECT count(*) FROM positions"})
n = json.loads(b)["rows"][0][0] if code == 200 else 0
check("engine sees the whole archive", n > 500_000, n)
check("writes are refused", call("/api/query", {"sql": "DROP TABLE positions"})[0] == 400)
print("FAILED: " + ", ".join(fails) if fails else "healthy")
sys.exit(bool(fails))
