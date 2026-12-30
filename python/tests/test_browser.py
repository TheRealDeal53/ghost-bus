"""The site in a real browser, against the synthetic agency, with both clocks stopped: what a rider sees and taps."""
import os
import re
import threading
import time

import pytest

from world import DAY, NOW, SITE, nobody_came

pw = pytest.importorskip("playwright.sync_api")
import uvicorn  # noqa: E402


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        try:
            b = p.chromium.launch(channel="chrome")
        except pw.Error as e:
            pytest.skip(f"Chrome is not installed: {e.message.splitlines()[0]}")
        yield b
        b.close()


@pytest.fixture
def site(w, monkeypatch, browser):
    """(open, w): open(path, **options) gives a page on the site; any script error fails the test."""
    monkeypatch.syspath_prepend(str(SITE))
    import importlib
    import sys
    sys.modules.pop("serve", None)
    serve = importlib.import_module("serve")
    server = uvicorn.Server(uvicorn.Config(serve.app, port=0, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    while not server.started:
        time.sleep(.02)
    base, errors, ctxs = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}", [], []

    def open_(path="/", at=NOW, **o):
        c = browser.new_context(**{"viewport": {"width": 390, "height": 844}, "timezone_id": "America/Los_Angeles", "service_workers": "block", **o})
        ctxs.append(c)
        page = c.new_page()
        page.route(lambda u: not u.startswith(base), lambda r: r.abort())   # no map tiles, no network
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.clock.set_fixed_time(at)
        page.set_default_timeout(8000)
        page.goto(base + path)
        return page
    yield open_, w
    for c in ctxs:
        c.close()
    server.should_exit = True
    th.join(5)
    assert not errors, errors


def ahead(w, t, sched, late=0, by=420):
    """A stop the bus reaches at least `by` seconds from now: (stop id, route name)."""
    i = int((sched + late > NOW + by).argmax())
    P = w.api.PACK
    return P.meta["stops"][int(t.stop[i])], t.route_name


def shot(p, name):
    """SHOTS=folder keeps a picture of the screens the tests reach."""
    if os.environ.get("SHOTS"):
        p.wait_for_timeout(300)
        p.screenshot(path=f"{os.environ['SHOTS']}/{name}.png", full_page=True)


def test_ask_about_a_bus_and_get_an_answer(site):
    open_, w = site
    t, sched = w.pick(-1500, -900, 25)
    w.add(t, sched, late=420)
    stop, route = ahead(w, t, sched, 420)
    p = open_()
    pw.expect(p.get_by_role("heading", level=1)).to_have_text("Is your bus actually coming?")
    p.locator("#q").fill(f"{route} {w.api.NAMES[w.api.PACK.stop_index[stop]]}")
    p.locator("#results .opt").first.click()
    p.wait_for_url(re.compile("stop="))
    p.goto(p.url.split("?")[0] + f"?route={route}&stop={stop}")
    pw.expect(p.locator("#view")).to_contain_text("Yes, but 7 min late")
    pw.expect(p.locator("#view")).to_contain_text(re.compile("Be at the stop"))
    p.reload()
    pw.expect(p.locator("#view")).to_contain_text("Yes, but 7 min late")


def test_a_whole_question_is_a_search_too(site):
    """Typed or dictated: Enter takes the bus and the stop out of it. And what Metro doesn't run is not silently something else."""
    open_, _ = site
    p = open_()
    p.locator("#q").fill("When is the next 7 at third and pike?")
    pw.expect(p.locator("#results .opt").first).to_contain_text("3rd Ave & Pike St")
    p.locator("#q").press("Enter")
    p.wait_for_url(re.compile(r"route=7.*stop=575|stop=575.*route=7"))
    p = open_()
    p.locator("#q").fill("1 line")
    pw.expect(p.locator("#note")).to_contain_text("light rail")


def test_a_ghost_is_never_the_answer(site):
    """The first bus on the board has no GPS and is long overdue: say so, and answer with the next real one."""
    open_, w = site
    P = w.api.PACK
    real = None
    while real is None:   # a trip with another one of the same kind a few minutes behind it
        ghost, gs = w.pick(-1500, -1000, 25)
        real = next((r for r in map(P.trip, P.ix) if (r.route, r.dir, r.svc, r.shape) == (ghost.route, ghost.dir, ghost.svc, ghost.shape) and list(r.stop) == list(ghost.stop)
                     and 300 < r.start - ghost.start < 1300 and gs[0] + r.start - ghost.start < NOW - 60), None)
    rs = gs[0] + real.start - ghost.start + real.off
    w.add(ghost, gs, bus=False, assigned=False)
    nobody_came(w, ghost)
    w.add(real, rs)
    stop, route = ahead(w, ghost, gs, by=240)
    p = open_(f"/?route={route}&stop={stop}")
    pw.expect(p.locator("#view .skip")).to_contain_text("Don't wait for the")
    pw.expect(p.locator("#view .sign")).to_contain_text(re.compile("Take the .+ instead"))
    p.goto(p.url.split("?")[0] + "?view=ghosts")
    pw.expect(p.locator("#more")).to_contain_text(route)


def test_the_page_holds_still_when_the_answer_arrives(site):
    """The map used to be drawn first, and a slow answer then pushed it down under the rider's thumb."""
    open_, w = site
    t, sched = w.pick(-1500, -900, 25)
    w.add(t, sched)
    stop, route = ahead(w, t, sched)
    p = open_("/")

    def slow(r):
        time.sleep(.7)
        r.continue_()
    p.route("**/api/arrivals*", slow)
    p.goto(p.url + f"?route={route}&stop={stop}")
    pw.expect(p.locator("#view .sign")).to_be_visible()
    p.wait_for_timeout(500)
    moved = p.evaluate("""new Promise((done) => new PerformanceObserver((l) => done(l.getEntries().reduce((a, e) => a + e.value, 0))).observe({ type: "layout-shift", buffered: true }))""")
    assert moved < .1, f"things on the page moved by {moved:.2f}; Google calls anything over 0.1 a problem"


def test_nothing_that_works_only_with_a_mouse_and_nothing_sideways(site):
    open_, w = site
    t, sched = w.pick(-1500, -900, 25)
    w.add(t, sched)
    stop, route = ahead(w, t, sched)
    for path in ("/", f"/?route={route}&stop={stop}", f"/?route={route}", "/?view=commute", "/?view=ghosts", "/about", "/health"):
        p = open_(path, viewport={"width": 320, "height": 640})
        p.wait_for_load_state("networkidle")
        assert p.evaluate("document.documentElement.scrollWidth") <= 320, f"{path} scrolls sideways on a small phone"
        assert not p.evaluate("[...document.querySelectorAll('button,a,input,select,textarea')].filter(e => e.checkVisibility() && !(e.innerText || e.ariaLabel || e.title || e.labels?.length || e.getAttribute('aria-labelledby') || '').trim()).map(e => e.outerHTML.slice(0, 120))"), path
    p = open_("/")
    assert p.evaluate("document.activeElement.id") == "q", "on a computer you can start typing at once"
    p.wait_for_load_state("networkidle")
    p.keyboard.press("Tab")
    assert "Show buses near me" in p.evaluate("document.activeElement.innerText")


def test_old_links_and_a_broken_agency(site):
    open_, w = site
    t, sched = w.pick(-1500, -900, 25)
    w.add(t, sched)
    p = open_("/?view=accuracy&route=44")
    p.wait_for_url(re.compile(r"/about\?route=44#accuracy"))
    pw.expect(p.locator("#report")).to_contain_text("min")
    pw.expect(p.locator("#route")).to_have_value("44")
    w.fail = "timeout"
    w.advance(400, feed=False)
    stop, route = ahead(w, t, sched)
    p = open_(f"/?route={route}&stop={stop}", at=NOW + 400)
    pw.expect(p.locator("#feed")).to_contain_text("Metro's live data is 7 min old")
    pw.expect(p.locator("#view .sign")).to_contain_text("We can't tell yet")   # no data is never good news


def test_did_your_bus_come(site, monkeypatch):
    """The one question GPS can't answer, asked once, after the bus was due, and only about a bus this person looked at."""
    open_, w = site
    kept = []
    monkeypatch.setattr(w.api, "report_queue", lambda: type("Q", (), {"send": lambda self, topic, row, **k: kept.append(row)})())
    t, sched = w.pick(-1500, -900, 25)
    w.add(t, sched, late=60)
    stop, route = ahead(w, t, sched, 60, by=240)
    p = open_(f"/?route={route}&stop={stop}")
    pw.expect(p.locator("#view .sign")).to_contain_text("Yes")
    assert not p.locator(".ask").count(), "never before the bus was due"
    due = p.evaluate("JSON.parse(localStorage.watched)[0].due")
    w.t = due + 200
    w.advance(0)
    p.clock.set_fixed_time(due + 200)
    p.goto(p.url.split("?")[0])                                            # they come back to the first page
    pw.expect(p.locator(".ask")).to_contain_text(f"Did your {route} come?")
    shot(p, "ask")
    p.get_by_role("button", name="Yes", exact=True).click()
    pw.expect(p.locator(".ask")).to_have_count(0)
    pw.expect(p.locator("#say")).to_contain_text("Thanks")
    (r,) = kept
    assert (r["trip"], r["stop_id"], r["day"], r["came"], r["said"], r["due"]) == (t.trip_id, stop, DAY, True, "tracked", due) and re.fullmatch("[0-9a-f]{16}", r["id"])
    p.reload()
    pw.expect(p.locator("#hello")).to_be_visible()
    p.wait_for_load_state("networkidle")
    assert not p.locator(".ask").count(), "asked once"


def test_the_words_for_what_gps_cannot_show(site):
    """A bus known to be missing before it is due, one that is overdue, and a line that never shares its location."""
    open_, w = site
    P, o = w.api.PACK, w.api.nc.origin(DAY)
    ghost, gs = w.pick(200, 800, 25)
    w.add(ghost, gs, bus=False, assigned=False)
    nobody_came(w, ghost)
    stop, route = P.meta["stops"][int(ghost.stop[4])], ghost.route_name
    p = open_(f"/?route={route}&stop={stop}")
    pw.expect(p.locator("#view .skip")).to_contain_text(re.compile("Don't wait for the .*also missed its last 2 trips", re.S))
    shot(p, "ghost_known_early")

    over, os_ = w.pick(-560, -400, 25)
    w.add(over, os_, bus=False, assigned=False)
    w.advance(30)
    x = next(x for x in w.api.snapshot()["trips"] if x["trip"] == over.trip_id)   # read here first: the page's own requests may still get the older copy
    assert x["status"] == "overdue"
    stop, route = ahead(w, over, os_, by=120)
    p = open_(f"/?route={route}&stop={stop}", at=NOW + 30)
    pw.expect(p.locator("#view .sign")).to_contain_text(re.compile("It's overdue.*(AM|PM).*Scheduled", re.S))   # a time on a schedule, never a countdown
    shot(p, "overdue")

    on, dark = P.services(DAY), {r for r, share in w.api.NOSHOW.rates.items() if share < w.api.ns.TRACKED}
    t = next(t for t in map(P.trip, P.ix) if t.route in dark and on[t.svc] and o + t.start < NOW - 300 and o + t.start + t.off[-1] > NOW + 400)
    sched = o + t.start + t.off
    w.add(t, sched, bus=False, assigned=False)
    w.advance(30)
    w.api.snapshot()
    stop, route = ahead(w, t, sched, by=200)
    p = open_(f"/?route={route}&stop={stop}", at=NOW + 60)
    pw.expect(p.locator("#view .sign")).to_contain_text("Go by the timetable")
    shot(p, "no_live_location")


def test_buses_near_me_and_the_other_direction(site):
    open_, w = site
    t, sched = w.pick(-1500, -900, 25)
    w.add(t, sched)
    stop, route = ahead(w, t, sched, by=600)
    i = w.api.PACK.stop_index[stop]
    here = {"latitude": float(w.api.PACK.stop_lat[i]), "longitude": float(w.api.PACK.stop_lon[i])}
    p = open_("/", geolocation=here, permissions=["geolocation"])
    p.get_by_role("button", name="Show buses near me").click()
    pw.expect(p.get_by_role("heading", level=1)).to_have_text("Buses near you")
    row = p.locator("#view .item").first
    pw.expect(row).to_contain_text("min walk")
    pw.expect(row).to_contain_text(w.api.PACK.meta["stop_names"][i])
    shot(p, "near_me")
    row.click()
    pw.expect(p.locator("#view .sign")).to_contain_text("Yes")
    shot(p, "answer")
    back = p.get_by_role("button", name=re.compile("instead\\?$"))
    if back.count():
        back.click()
        p.wait_for_url(lambda u: f"stop={stop}" not in u and f"route={route.replace(' ', '+')}" in u)
