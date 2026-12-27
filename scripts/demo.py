#!/usr/bin/env python3
"""Record the demo from the live site: real buses, real predictions, nothing staged. Writes docs/demo.mp4 and docs/demo.gif.

  .venv/bin/pip install playwright imageio-ffmpeg && .venv/bin/python scripts/demo.py [https://ghost-bus-one.vercel.app]

Each scene is a run of screenshots of a phone-sized Chrome, played back at the speed they were taken, beside a caption."""
import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import imageio_ffmpeg
from playwright.sync_api import sync_playwright

SITE = (sys.argv[1] if len(sys.argv) > 1 else "https://ghost-bus-one.vercel.app").rstrip("/")
OUT = Path(__file__).resolve().parents[1] / "docs"
W, H, PH = 1280, 720, 656   # the video, and the phone's height in it
CAPTION = """<style>body{margin:0;width:1280px;height:720px;background:#f6f5f2;color:#101216;font:22px/1.4 system-ui}
div{position:absolute;left:84px;top:0;height:720px;width:600px;display:flex;flex-direction:column;justify-content:center}
h1{font-size:58px;line-height:1.04;letter-spacing:-.035em;margin:0 0 20px;font-weight:800}p{margin:0;color:#555b66;font-size:25px;max-width:21em}
i{position:absolute;left:868px;top:22px;width:319px;height:672px;border-radius:16px;background:#101216}</style><div><h1>%s</h1><p>%s</p></div><i></i>"""


def ghost() -> dict | None:
    """A stop whose next bus is a ghost right now, with a real one behind it if there is such a stop. None: the scene is left out."""
    best = None
    get = lambda p: json.load(urllib.request.urlopen(urllib.request.Request(SITE + p, headers={"User-Agent": "ghostbus-demo/1.0"}), timeout=30))
    for g in get("/api/ghosts")["ghosts"][:8]:
        for s in get(f"/api/trip?trip={g['trip']}").get("stops", [])[-12:]:
            a = get(f"/api/arrivals?stop_id={s['stop_id']}&route={g['route']}")["arrivals"]
            if a and a[0]["status"] == "likely_ghost" and a[0]["official"] > time.time() + 90:
                best = {"route": g["route"], "stop": s["stop_id"], "next": any(x["status"] == "tracked" for x in a[1:])}
                if best["next"]:
                    return best
    return best


with tempfile.TemporaryDirectory() as tmp, sync_playwright() as p:
    tmp, shots, caps = Path(tmp), [], []
    b = p.chromium.launch(channel="chrome")
    cap = b.new_page(viewport={"width": W, "height": H})
    c = b.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=1.6, timezone_id="America/Los_Angeles", locale="en-US", color_scheme="light", has_touch=True)
    g = c.new_page()

    def scene(title, text):
        cap.set_content(CAPTION % (title, text))
        f = tmp / f"c{len(caps)}.png"
        cap.screenshot(path=f)
        caps.append([f, time.time()])

    def hold(s):
        end = time.time() + s
        while time.time() < end:
            f = tmp / f"s{len(shots)}.jpg"
            shots.append((f, time.time()))
            g.screenshot(path=f, type="jpeg", quality=88)
            time.sleep(max(0, .08 - (time.time() - shots[-1][1])))

    def go(path, wait=None):
        """Load a page off camera, so the video has no blank frames."""
        g.goto(SITE + path)
        g.wait_for_selector(wait or "#view")
        g.wait_for_timeout(1500)

    def cut():
        if shots:
            shots.append((None, time.time()))

    def slide(sel, s=.9):
        g.evaluate("s => document.querySelector(s).scrollIntoView({behavior: 'smooth', block: 'center'})", sel)
        hold(s)

    ghosted = ghost()
    go("/")
    scene("Is your bus actually coming?", "Transit apps keep counting down to buses that never show up. Ghost Bus checks yours against live GPS.")
    hold(2.2)
    g.locator("#q").tap()
    for ch in "7 3rd and pike":
        g.keyboard.type(ch)
        hold(.12)
    hold(1)
    cut()
    g.locator("#results .opt").first.tap()
    g.wait_for_selector(".sign .big, .pick, #view a.row, #view button", timeout=20000)
    if "stop=" not in g.url or "route=" not in g.url:
        go("/?route=7&stop=575", ".sign")
    g.wait_for_selector(".sign")
    g.wait_for_timeout(2500)
    scene("One answer.", "Is it coming, how long, and when to be at the stop.")
    hold(3.4)
    g.locator("#whys").tap()
    scene("With the evidence.", "When the bus was last seen, the agency's own time, and ours. The range holds about 8 times in 10.")
    hold(3.2)
    slide("#mapbox")
    scene("The bus, live.", "Real positions, refreshed every 20 seconds.")
    hold(3)
    if ghosted:
        cut()
        go(f"/?route={ghosted['route']}&stop={ghosted['stop']}", ".sign")
        scene("A ghost, caught.", "This trip is on the schedule, but no bus has ever shown up for it. " + ("You're told which one to take instead." if ghosted["next"] else "You're told not to wait for it."))
        hold(4)
    cut()
    go("/?view=commute&route=7&stop=575", "form, select")
    scene("Know before you leave.", "Your phone warns you when your usual bus is missing, canceled, late or early. If it's fine, it stays quiet.")
    hold(3.4)
    cut()
    go("/about", "#proof b")
    g.evaluate("document.querySelector('#proof').scrollIntoView()")
    scene("Measured, not promised.", "13.7% less error than the agency's own times, on 5,025 trips the model never saw.")
    hold(3.6)
    cut()
    g.evaluate("document.querySelector('#database').scrollIntoView()")
    g.wait_for_timeout(700)
    scene("On a database built from scratch.", "C++20. 62× faster than indexed PostgreSQL at p95. This query runs live, inside the site.")
    hold(1.4)
    g.locator("#examples button").first.tap()
    hold(1.5)
    slide("#qout", 2.4)
    scene("<span style='font-size:45px;white-space:nowrap'>ghost-bus-one.vercel.app</span>", "Live for Seattle and King County.")
    hold(2)
    end = time.time()
    b.close()

    # screenshots keep the times they were taken; cuts remove the loading between scenes
    t, lines, start_of = 0.0, ["ffconcat version 1.0"], []
    for (f, a), (_, z) in zip(shots, shots[1:] + [(None, end)]):
        if f is None:
            continue
        start_of.append((a, t))
        lines += [f"file '{f}'", f"duration {z - a:.3f}"]
        t += z - a
    (tmp / "s.txt").write_text("\n".join(lines + [f"file '{[x for x, _ in shots if x][-1]}'"]))
    at = [next((v for a, v in start_of if a >= x - .001), t) for _, x in caps] + [t]
    (tmp / "c.txt").write_text("\n".join(["ffconcat version 1.0"] + [f"file '{f}'\nduration {z - a:.3f}" for (f, _), a, z in zip(caps, [0] + at[1:], at[1:])] + [f"file '{caps[-1][0]}'"]))
    ff = lambda *a: subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-y", *map(str, a)], check=True)
    ff("-f", "concat", "-safe", 0, "-i", tmp / "c.txt", "-f", "concat", "-safe", 0, "-i", tmp / "s.txt", "-filter_complex",
       f"[0:v]fps=25,format=yuv420p[c];[1:v]fps=25,scale=-2:{PH}:flags=lanczos[s];[c][s]overlay=876:{(H - PH) // 2 - 2}", "-t", f"{t:.2f}", "-c:v", "libx264", "-crf", 21, "-pix_fmt", "yuv420p", "-movflags", "+faststart", OUT / "demo.mp4")
    ff("-i", OUT / "demo.mp4", "-vf", "fps=8,scale=800:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=96[p];[b][p]paletteuse=dither=none:diff_mode=rectangle", OUT / "demo.gif")
    print(f"{t:.0f} s,", ", ".join(f"{f}: {(OUT / f).stat().st_size / 1e6:.1f} MB" for f in ("demo.mp4", "demo.gif")), "| ghost:", ghosted)
