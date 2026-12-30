"""How fast, light and tidy is the live site? Lighthouse on the home page and on one bus's page, saved in bench/lighthouse.json.

  python bench/lighthouse.py [URL]      # needs Node and Chrome, about two minutes, nothing else running
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

URL, OUT, VERSION = (sys.argv[1:] or ["https://ghost-bus-one.vercel.app"])[0].rstrip("/"), Path(__file__).with_name("lighthouse.json"), "13.9.1"
TOOL = [os.environ["LIGHTHOUSE"]] if os.environ.get("LIGHTHOUSE") else ["npx", "-y", f"lighthouse@{VERSION}"]


def run(path: str, *more: str) -> dict:
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "r.json"
        subprocess.run([*TOOL, URL + path, "--quiet", "--no-enable-error-reporting", "--chrome-flags=--headless=new", "--output=json", f"--output-path={f}", *more], check=True, capture_output=True)
        r = json.loads(f.read_text())
    a, v = r["audits"], lambda k: r["audits"][k]["numericValue"]
    assert r["lighthouseVersion"] == VERSION and not r.get("runtimeError"), (r["lighthouseVersion"], r.get("runtimeError"))
    out = {"scores": {k: round(100 * (c["score"] or 0)) for k, c in r["categories"].items()}, "first_paint_s": round(v("first-contentful-paint") / 1000, 2), "main_content_s": round(v("largest-contentful-paint") / 1000, 2),
           "blocked_ms": round(v("total-blocking-time")), "layout_shift": round(v("cumulative-layout-shift"), 3), "kib": round(v("total-byte-weight") / 1024), "at": r["fetchTime"][:16]}
    lost = [f"{c['title']}: {a[x['id']]['title']}" for c in r["categories"].values() for x in c["auditRefs"] if x["weight"] and a[x["id"]].get("score") is not None and a[x["id"]]["score"] < .9]
    print(path, *more, json.dumps(out), "| not full marks:" if lost else "", *lost, flush=True)
    return out


if __name__ == "__main__":
    old = json.loads(OUT.read_text()) if OUT.exists() else {}
    new = {"tool": f"Lighthouse {VERSION}", "site": URL, "profile": "mobile, 150 ms round trip, 1.6 Mbit/s, CPU slowed 4x (simulated)", "home": [run("/") for _ in range(3)], "home_desktop": [run("/", "--preset=desktop")],
           "answer": [run("/?stop=575&route=7") for _ in range(9)]}  # nine: one in nine was slow on Dec 30
    OUT.write_text(json.dumps(new | {k: v for k, v in old.items() if k not in new}, indent=1) + "\n")
