"""Does a real alert reach a real browser address? Run by hand against the live site.

Registers a throwaway push address with Mozilla's push service (as Firefox does; no account), watches a bus that is late
right now, wakes the job up at once instead of waiting for its schedule, reads the notifications, then deletes everything.

  python scripts/push_probe.py https://ghost-bus-one.vercel.app        (needs websockets, http-ece, and a linked Vercel CLI)
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import http_ece
import websockets
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec

BASE, SITE = sys.argv[1].rstrip("/"), Path(__file__).resolve().parents[1] / "deploy" / "vercel"
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
raw = lambda k: k.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)


def api(path, body=None, **q):
    req = urllib.request.Request(f"{BASE}{path}?{urllib.parse.urlencode(q)}", None if body is None else json.dumps(body).encode(), {"content-type": "application/json", "user-agent": "ghostbus-probe/1.0"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)


def a_late_bus():
    for x in api("/api/late", min_minutes=6)["late"]:
        for s in api("/api/trip", trip=x["trip"])["stops"]:
            if s["ours"] and 120 < s["ours"] - time.time() < 1500:
                want = datetime.fromtimestamp(s["official"] - 60 * x["delay_min"], ZoneInfo("America/Los_Angeles"))
                times = api("/api/commute/times", stop_id=s["stop_id"], route=x["route"])["times"].get((["weekday"] * 5 + ["saturday", "sunday"])[want.weekday()], [])
                for at in sorted(set(times), key=lambda t: abs(int(t[:2]) * 60 + int(t[3:]) - want.hour * 60 - want.minute))[:3]:
                    d = api("/api/commute/check", stop_id=s["stop_id"], route=x["route"], at=at)
                    if d["state"] in ("late", "early") and 0 < d["sched"] - time.time() < 1200:
                        return d
    raise SystemExit("no late bus is about to reach a stop right now: try again in a few minutes")


async def main():
    ua, sign, auth, channel = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1()), os.urandom(16), str(uuid.uuid4())
    async with websockets.connect("wss://push.services.mozilla.com/", subprotocols=["push-notification"]) as ws:
        await ws.send(json.dumps({"messageType": "hello", "broadcasts": {}, "use_webpush": True}))
        assert json.loads(await ws.recv())["status"] == 200
        await ws.send(json.dumps({"messageType": "register", "channelID": channel, "key": b64(raw(sign))}))
        endpoint = json.loads(await ws.recv())["pushEndpoint"]
        sub = {"endpoint": endpoint, "p256dh": b64(raw(ua)), "auth": b64(auth), "vapid": b64(sign.private_numbers().private_value.to_bytes(32, "big"))}

        async def read(wait):
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), wait))
                if m["messageType"] == "notification":
                    await ws.send(json.dumps({"messageType": "ack", "updates": [{"channelID": channel, "version": m["version"], "code": 100}]}))
                    d = m["data"]
                    return json.loads(http_ece.decrypt(base64.urlsafe_b64decode(d + "=" * (-len(d) % 4)), private_key=ua, auth_secret=auth, version="aes128gcm"))

        bus = await asyncio.to_thread(a_late_bus)
        print("watching:", {k: bus[k] for k in ("route", "stop", "at", "state")})
        name = (await asyncio.to_thread(api, "/api/commute/watch", {"stop_id": bus["stop_id"], "route": bus["route"], "at": bus["at"], "days": [0, 1, 2, 3, 4, 5, 6], "subscription": sub}))["id"]
        try:
            print("welcome:", await read(20))
            t = time.time()
            r = await asyncio.to_thread(subprocess.run, ["npx", "-y", "vercel@latest", "schedules", "invoke", name, "--namespace", "commutes"], cwd=SITE, capture_output=True, text=True)
            print("woken:", r.returncode, (r.stdout + r.stderr).strip()[-300:])
            print("alert:", await read(90), f"after {time.time() - t:.1f} s")
        finally:
            print("deleted:", await asyncio.to_thread(api, "/api/commute/unwatch", {"id": name}))


asyncio.run(main())
