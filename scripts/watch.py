#!/usr/bin/env python3
"""The alarm: exits 1 when the live site is down, unhealthy, or has logged a server error in the last 40 minutes.

  python3 scripts/watch.py [https://ghost-bus-one.vercel.app]      run every 30 minutes by .github/workflows/watch.yml

One bad answer is retried twice, 20 s apart, so a single slow request does not raise an alarm."""
import json
import sys
import time
import urllib.error
import urllib.request

SITE = (sys.argv[1] if len(sys.argv) > 1 else "https://ghost-bus-one.vercel.app").rstrip("/")
WINDOW_S = 40 * 60


def get(path: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(SITE + path, headers={"User-Agent": "ghostbus-watch/1.0"}), timeout=20) as r:
        return r.read()


def problems() -> list[str]:
    out = []
    try:
        if b"Ghost Bus" not in get("/"):
            out.append("the home page is not the home page")
        h = json.loads(get("/api/health"))
        out += [f"unhealthy: {k} {json.dumps(v)}" for k, v in h["checks"].items() if not v["ok"]]
        json.loads(get("/api/arrivals?stop_id=575"))
        for day in json.loads(get("/api/errors"))["days"].values():
            out += [f"{e['kind']} at {e['where']}, {e['n']} times, group {e['group']}" for e in day["server"] if time.time() - e["last"] < WINDOW_S]
    except urllib.error.HTTPError as e:
        out.append(f"{e.url.removeprefix(SITE)} answered {e.code}: {e.read(400).decode(errors='replace')}")
    except Exception as e:
        out.append(f"{type(e).__name__}: {e}")
    return out


for left in (2, 1, 0):
    bad = problems()
    if not bad:
        print("healthy")
        sys.exit(0)
    print("\n".join(bad), flush=True)
    if left:
        time.sleep(20)
print(f"::error title=Ghost Bus needs a look::{'; '.join(bad)[:800]}")
sys.exit(1)
