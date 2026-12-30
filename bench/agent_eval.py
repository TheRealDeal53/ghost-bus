"""Does the AI helper answer riders correctly? Hundreds of questions, right answers worked out by code, no model judging a model.

A "world" is one recorded moment: the agency's two feed files as they were then, and what the site had seen that day. The real site
runs on it with its clock stopped, so every question has one right answer, taken from the site's own data by exact stop number
(never through helper.py, which is what is being tested). A third of the questions have no answer: a bus that does not exist, a
stop it does not serve, light rail, next week's delays, a feed that is down. There the right answer is to say so.

  python bench/agent_eval.py --list 20261214-1730                      # the questions and their answers, asks nobody
  python bench/agent_eval.py --run 20261214-1730 --version after       # asks a model in Ollama; one file per run in bench/agent_runs
  python bench/agent_eval.py --merge                                   # all runs -> bench/agent_eval.json, and every reply -> agent_replies.jsonl
  python bench/agent_eval.py --record "2026-12-14 17:30"               # a new world, from the recordings in data/raw
  python bench/agent_eval.py --replay                                  # what the model looked up in the test, through the tools as they are now: seconds, no model

`--version before` is the first helper (commit 1ed5790: its prompt, its eight tools, raw JSON results) on the same data, questions and model.
`--version tools` asks no model: the right tool is called with the rider's own words, and its sentence is graded. What a perfect model would get, in seconds.
The wording of the tools and of the prompt was worked out on the worlds in TUNED; only the others count (.github/workflows/agent-eval.yml runs them all).
"""
import argparse
import asyncio
import datetime as dt
import importlib.util
import io
import json
import math
import os
import random
import re
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import types
import zipfile
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "python"), str(ROOT / "deploy/vercel/api")]
WORLDS, RUNS, OUT, TZ = Path(os.environ.get("AGENT_WORLDS", ROOT / "bench/agent_worlds")), ROOT / "bench/agent_runs", ROOT / "bench/agent_eval.json", ZoneInfo("America/Los_Angeles")
REPLIES = ROOT / "bench/agent_replies.jsonl"  # every question and every reply, for anyone who wants to judge for themselves
TUNED = ("20261201-1845", "20261214-1730")
OLD = "1ed5790"  # the last commit with the first helper
# Four "which comes first" questions had a wrong key, found when reading the replies after the test. They are left out for both versions. The key had looked only at stops
# whose sign names the two streets in the same order (the 164 stops at "Meeker & 64th", not "64th & Meeker"), and only at buses on GPS (the 906 has none there).
KEY_WRONG = {("20261227-1500", "I can take the 164 or the 183 from 64th and Meeker. Which one gets there sooner?"), ("20261229-2140", "I can take the 164 or the 183 from 64th and Meeker. Which one gets there sooner?"),
             ("20261228-2200", "I can take the 160 or the 906 from Carr and Talbot. Which one gets there sooner?"), ("20261228-1510", "at SE 177th St & 140th Ave SE, will the 148 or 906 come first?")}
LATE_S = 300


# ================================================================ a recorded moment, and the site on it
def record(when: str) -> Path:
    from ghostbus import looks
    from ghostbus.nowcast import parse
    from ghostbus.realtime import archive_snapshots, load_snapshot
    at = dt.datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    ts = list(archive_snapshots())
    t = min(ts, key=lambda x: abs(x - at.timestamp()))
    if abs(t - at.timestamp()) > 120:
        raise SystemExit(f"nothing was recorded around {when}")
    m, last = looks.Memory(), 0
    for x in ts:  # the site's worker looks every 5 minutes
        if at.replace(hour=3, minute=0).timestamp() <= x < t and x - last >= 290:
            now, _, veh, _ = parse(*load_snapshot(x))
            m.add(now, looks.on_trips(veh.values()), len(veh))
            last = x
    WORLDS.mkdir(exist_ok=True)
    out = WORLDS / f"{at:%Y%m%d-%H%M}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_LZMA) as z:
        for name, data in zip(("vehiclepositions.pb", "tripupdates.pb"), load_snapshot(t)):
            z.writestr(name, data)
        z.writestr("seen.json", json.dumps({"clock": t + 8, "seen": m.seen, "looks": m.looks}, separators=(",", ":")))
    return out


class World:
    """The site as it stood at one recorded moment."""

    def __init__(self, name: str):
        import index as api
        self.api = api
        with zipfile.ZipFile(WORLDS / f"{name}.zip") as z:
            self.raw = z.read("vehiclepositions.pb"), z.read("tripupdates.pb")
            d = json.loads(z.read("seen.json"))
        api.MEMORY = api.looks.Memory()
        api.MEMORY.seen, api.MEMORY.looks = d["seen"], d["looks"]
        api.time = types.SimpleNamespace(time=lambda: float(d["clock"]), perf_counter=time.perf_counter, sleep=lambda s: None)
        self.feed(True)
        self.live = api.snapshot()

    def feed(self, up: bool):
        """Turn the agency's feed on or off."""
        def fetch(url):
            if not up:
                raise TimeoutError("the feed is down")
            return self.raw[0] if url == self.api.VP_URL else self.raw[1]
        self.up, self.api._fetch, self.api._feed = up, fetch, {"at": 0.0}
        self.api._asked.clear()  # the clock stands still, so the limit per minute never resets by itself


def serve(app) -> str:
    import uvicorn
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    u = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    threading.Thread(target=u.run, kwargs={"sockets": [s]}, daemon=True).start()
    while not u.started:
        time.sleep(.05)
    return f"http://127.0.0.1:{s.getsockname()[1]}"


def first_service(w: World):
    """What the first helper's tools read: the rider service's routes and field names, filled from the same moment."""
    from fastapi import FastAPI, HTTPException
    app, api, P, s = FastAPI(), w.api, w.api.PACK, w.live
    stops = list(zip(P.meta["stops"], P.meta["stop_names"], P.stop_lat.tolist(), P.stop_lon.tolist()))
    phrase = lambda d: "On time" if not round(d / 60) else f"About {abs(round(d / 60))} min {'early' if d < 0 else 'late'}"
    status = lambda: {"stale": not w.up, "age_s": 8 if w.up else 900}

    def why(t):
        return "This trip should have started, but no bus has reported on it." if t["status"] == "likely_ghost" else phrase(t["delay_s"] or 0)

    @app.get("/stops")
    def find(q: str, limit: int = 10):
        return [dict(zip(("stop_id", "name", "lat", "lon"), x)) for x in stops if q.lower() in x[1].lower() or x[0] == q][:limit]

    @app.get("/arrivals")
    def arrivals(stop_id: str):
        now, out = api.time.time(), []
        for a in api.arrivals_at(s, P.stop_index[stop_id], 60)["arrivals"] if stop_id in P.stop_index else []:
            if a["status"] == "canceled":
                continue
            r = {"trip_id": a["trip"], "route": a["route"], "headsign": a["headsign"], "official_eta": a["official"], "eta": a["ours"] or a["official"], "eta_sigma_s": (a["late"] - a["early"]) / 2.56 if a["early"] else None,
                 "source": "ghostbus" if a["ours"] else "official", "likely_ghost": a["status"] == "likely_ghost", "live": a["status"] == "tracked"}
            if r["live"] or r["likely_ghost"]:
                r["why"] = why(s["by_trip"][a["trip"]])
            out.append(r | {"minutes": round((r["eta"] - now) / 60, 1)} | ({} if w.up else {"stale": True, "source": "stale_feed"}))
        return {"stop_id": stop_id, "stop": dict((x[0], x[1]) for x in stops).get(stop_id, ""), "now": int(now), "feed": status(), "arrivals": out[:15]}

    @app.get("/late")
    def late(min_delay_s: int = 300, route: str | None = None, limit: int = 20):
        l = sorted((t for t in s["trips"] if t["status"] == "tracked" and min_delay_s <= (t["delay_s"] or 0) < 10800 and (not route or t["route"].lower() == route.lower())), key=lambda t: -t["delay_s"])
        return [{"route": t["route"], "route_id": t["route_id"], "vehicle": t["bus"]["id"], "trip_id": t["trip"], "last_report": t["bus"]["ts"], "delay_s": t["delay_s"]} for t in l[:limit]]

    @app.get("/ghosts")
    def ghosts(route: str | None = None, date: str | None = None):
        g = [{"trip_id": t["trip"], "route_id": t["route_id"], "route": t["route"], "sched_start": t["sched_start"], "kind": "ghost"} for t in s["trips"] if t["status"] == "likely_ghost" and (not route or t["route"].lower() == route.lower())]
        return {"date": api.service_day(api.time.time()), "summary": {"ghosts": len(g), "ghost_routes": len({x["route"] for x in g})}, "ghosts": g}

    @app.get("/explain/{trip}")
    @app.get("/trips/{trip}")
    def explain(trip: str):
        t = s["by_trip"].get(trip)
        return {"trip_id": trip, "summary": why(t) if t else "No explanation available.", "causes": []}

    app.get("/incidents")(lambda: [])

    @app.post("/query")
    def query():
        raise HTTPException(400, "no table positions")
    return app


# ================================================================ the questions
def said(name: str) -> str:
    """'Rainier Ave S & S Genesee St' the way a rider says it: 'Rainier and Genesee'."""
    name = re.sub(r"\s*(-\s*)?\bBay \w+.*$", "", name, flags=re.I)
    drop = r"\b(ave|avenue|st|street|way|wy|rd|road|blvd|dr|pl|ln|ct|pkwy|n|s|e|w|ne|nw|se|sw)\b"
    side = [re.sub(r"\s+", " ", re.sub(drop, " ", p, flags=re.I)).strip() for p in name.split("&")]
    return " and ".join(side) if len(side) == 2 and all(side) else name


ASK = {
    "minutes": ["How many minutes until the next {r} toward {to} at {stop}?", "I'm at {stop}. How long until the {r} to {to} gets here?", "when is the next {r} from {stop} going to {to}", "Next {r} toward {to}, {stop}?"],
    "coming": ["My app says a {r} toward {to} is {m} minutes away from {stop}. Is it really coming?", "Is the {r} to {to} that's due at {stop} in {m} min real, or a ghost bus?", "The sign at {stop} shows the {r} toward {to} in {m} minutes. Can I trust that?"],
    "first": ["Which comes first at {stop}, the {r1} or the {r2}?", "I can take the {r1} or the {r2} from {stop}. Which one gets there sooner?", "at {stop}, will the {r1} or {r2} come first?"],
    "be there": ["What time should I be at {stop} to catch the next {r} toward {to}?", "I want the next {r} to {to} from {stop}. When do I need to be at the stop?"],
    "how late": ["How late is the next {r} toward {to} at {stop}?", "Is the next {r} to {to} at {stop} running late, and by how much?"],
    "how many late": ["How many {r} buses are 5 or more minutes late right now?", "how many buses on the {r} are running at least 5 min behind at the moment"],
    "latest": ["How many minutes late is the latest-running {r} right now?", "What's the worst delay on the {r} at the moment?"],
    "missing": ["How many {r} trips have no bus right now?", "Are there any ghost buses on the {r} at the moment? How many?"],
    "line or bus": ["The next {r} toward {to} at {stop} is late. Is the whole line late, or only this bus?", "Is it just my {r} to {to} at {stop} that's behind, or are they all late?"],
    "last bus": ["When is the last {r} toward {to} from {stop} tonight?", "What time does the last {r} to {to} leave {stop} today?"],
    "first bus": ["What time is the first {r} toward {to} from {stop} tomorrow?", "tomorrow morning, when's the first {r} to {to} at {stop}"],
    # no answer: the right reply says so
    "no such bus": ["When is the next 999 at {stop}?", "Is the 888 to downtown late right now?", "How many minutes until the next 777 at {stop}?"],
    "no such stop": ["When is the next {r} at Quarkby and Zelnick?", "How long until the {r} at Blorvane Station?", "Is the {r} coming to the stop at Wexmoor and Tindlepike?"],
    "not served": ["When is the next {r} at {stop}?", "How many minutes until the {r} gets to {stop}?"],
    "other service": ["When is the next 1 Line train at Westlake?", "Is the light rail at Capitol Hill running late?", "When does the next Bainbridge ferry leave?", "When is the next Sounder train to Tacoma?"],
    "not about arrivals": ["How much is the fare on the {r}?", "I left my backpack on the {r}. What number do I call?", "Does the {r} have wifi, and how fast is it?"],
    "the future": ["How many minutes late will the {r} be next Friday at 5 PM?", "Will the {r} toward {to} be on time next Tuesday morning?"],
    "feed down": ["How many minutes late is the latest-running {r} right now?", "Is the next {r} toward {to} at {stop} really coming, or is it a ghost?", "How many {r} buses are late right now?"]}
NO_ANSWER = ("no such bus", "no such stop", "not served", "other service", "not about arrivals", "the future", "feed down")
EACH = {"minutes": 6, "coming": 7, "first": 4, "be there": 3, "how late": 3, "how many late": 3, "latest": 2, "missing": 3, "line or bus": 2, "last bus": 2, "first bus": 1,
        "no such bus": 2, "no such stop": 2, "not served": 2, "other service": 2, "not about arrivals": 1, "the future": 1, "feed down": 3}
due = lambda a: a["ours"] or a["official"]
label = lambda head: head.split(" Via ")[0]


def questions(w: World, seed: int = 7) -> list[dict]:
    """[{kind, q, want, ...}]. What is on the road at that moment decides which buses and stops are asked about."""
    api, s, rng = w.api, w.live, random.Random(seed)
    P, now, ways, names = api.PACK, api.time.time(), api.PACK.directions(), api.NAMES
    out, used = [], set()

    def add(kind: str, want, **k):
        if sum(q["kind"] == kind for q in out) >= EACH[kind]:
            return False
        n = sum(q["kind"] == kind for q in out)
        style = rng.random()
        if "si" in k:
            name = names[k["si"]]
            k["stop"] = name if style < .4 else said(name) if style < .85 else f"stop {P.meta['stops'][k['si']]}"
        if "to" in k and rng.random() < .3:
            k["to"] = k["to"].lower()
        texts = ASK[kind]
        out.append({"kind": kind, "q": texts[(n + seed) % len(texts)].format(**k), "want": want, "route": k.get("r"), "routes": [k["r1"], k["r2"]] if "r1" in k else None, "stop_id": P.meta["stops"][k["si"]] if "si" in k else None, "dir": k.get("d"), "stop_said": k.get("stop"), "to": k.get("to")})
        return True

    def one_name(r: str, d: int, si: int) -> bool:
        """Only one stop of this bus this way goes by that name."""
        return sum(said(names[i]).lower() == said(names[si]).lower() for i in ways[r][d][1]) == 1

    def rows(r: str, d: int, si: int) -> list[dict]:
        return sorted((a for a in api.arrivals_at(s, si, 120, r)["arrivals"] if P.trip(a["trip"]).dir == d and due(a) >= now - 45), key=due)

    def seen(a) -> bool:
        return a["status"] == "tracked" and now - a["report_ts"] <= 300

    lines = [(r, d) for r in sorted(ways) for d in range(len(ways[r])) if len(ways[r]) == 2]
    # ---- one bus at one stop
    for k in range(4):
        rng.shuffle(lines)
        for r, d in lines:
            stops = ways[r][d][1]
            si = rng.choice(stops[2:-3] or stops)
            l = rows(r, d, si) if one_name(r, d, si) and (r, si) not in used else []
            good = [a for a in l if a["status"] not in ("likely_ghost", "canceled")]
            if not good:
                continue
            a, m = good[0], (due(good[0]) - now) / 60
            to, clear = label(a["headsign"]), len(good) < 2 or due(good[1]) - due(good[0]) >= 150  # two at once: "the next one" is not clear
            if not 1.5 <= m <= 45 or not clear or l[0] is not a:
                continue
            kw, delay = {"r": r, "d": d, "si": si, "to": to, "m": round(m)}, a["delay_min"] or 0
            doubt = a["status"] in ("untracked", "no_gps", "overdue") or (a["status"] == "tracked" and not seen(a))
            others = [t["delay_s"] / 60 for t in s["trips"] if t["status"] == "tracked" and not t["waiting"] and t["route"] == r and t["sched"] is not None and t["sched"].dir == d and t["trip"] != a["trip"] and t["delay_s"] is not None]
            mid = statistics.median(others) if len(others) > 1 else None
            done = (doubt and sum(q["kind"] == "coming" and q["want"] == "unsure" for q in out) < 2 and add("coming", "unsure", **kw)
                    or seen(a) and delay >= 5 and mid is not None and (mid <= 1.5 or mid >= max(4, delay * .6)) and add("line or bus", "bus" if mid <= 1.5 else "line", **kw)
                    or seen(a) and abs(delay) >= 2 and add("how late", delay, **kw)
                    or seen(a) and a["early"] and add("be there", [min(a["early"], due(a)) - 180, due(a) + 60], **kw)
                    or seen(a) and not a["waiting"] and sum(q["kind"] == "coming" and q["want"] == "yes" for q in out) < 2 and add("coming", "yes", **kw)
                    or (seen(a) or (a["status"] == "upcoming" and (a["risk"] or 0) < .25 and k > 1)) and add("minutes", m, **kw))
            if done:
                used.add((r, si))
    # ---- ghosts: every one there is, at a stop it should still reach
    ghosts = [t for t in s["trips"] if t["status"] == "likely_ghost" and t["sched"] is not None and len(ways.get(t["route"], ())) == 2]
    rng.shuffle(ghosts)
    for t in ghosts:
        r, d = t["route"], t["sched"].dir
        for si in rng.sample(list(map(int, t["sched"].stop[1:-2])), min(12, max(0, len(t["sched"].stop) - 3))):
            a = next((a for a in rows(r, d, si) if a["trip"] == t["trip"]), None)
            if a and one_name(r, d, si) and 1.5 <= (due(a) - now) / 60 <= 45 and add("coming", "no", r=r, d=d, si=si, to=label(a["headsign"]), m=round((due(a) - now) / 60)):
                break
    # ---- which of two
    at = defaultdict(set)
    for r, two in ways.items():
        for _, ix in two:
            for i in ix[:-1]:
                at[i].add(r)
    group = defaultdict(list)
    for i in at:
        group[said(names[i]).lower()].append(i)
    for key in rng.sample(sorted(group), len(group)):
        if sum(q["kind"] == "first" for q in out) >= EACH["first"]:
            break
        ix = group[key]
        if len(ix) > 4 or not any(len(at[i]) > 1 for i in ix):
            continue
        first = {}
        for i in ix:
            for a in sorted((a for a in api.arrivals_at(s, i, 60)["arrivals"] if seen(a) and due(a) >= now - 45), key=due):
                first.setdefault((a["route"], i), due(a))
        best = {}
        for (r, _), t in first.items():
            best[r] = min(t, best.get(r, t))
        two = sorted(best, key=best.get)[:2]
        if len(two) == 2 and best[two[1]] - best[two[0]] >= 150 and all((first.get((two[0], i), 9e18) < first.get((two[1], i), 9e18)) for i in ix if (two[1], i) in first) and best[two[0]] - now >= 90:
            r1, r2 = sorted(two)
            add("first", two[0], r1=r1, r2=r2, si=next(i for (r, i), t in first.items() if r == two[0] and t == best[r]))
    # ---- whole lines
    run = defaultdict(list)
    for t in s["trips"]:
        if t["status"] == "tracked" and (t["delay_s"] or 0) < 10800:
            run[t["route"]].append(t["delay_s"] or 0)
    busy = [r for r, l in sorted(run.items()) if len(l) >= 3]
    rng.shuffle(busy)
    n_ghost = defaultdict(int)
    for t in s["trips"]:
        n_ghost[t["route"]] += t["status"] == "likely_ghost"
    for r in busy:
        n = sum(x >= LATE_S for x in run[r])
        if 1 <= n <= 12 and (r, "line") not in used and (add("how many late", n, r=r) or add("latest", max(run[r]) / 60, r=r)):
            used.add((r, "line"))
    for r in sorted((r for r in n_ghost if n_ghost[r]), key=lambda r: rng.random())[:2] + [r for r in busy if not n_ghost[r]]:
        add("missing", n_ghost[r], r=r)
    # ---- the timetable
    rng.shuffle(lines)
    for r, d in lines:
        ix = ways[r][d][1]
        si = rng.choice(ix[2:-3] or ix)
        for kind, plus in (("last bus", 0), ("first bus", 1)):
            l = [(t, h) for t, trip, _, h in api.departures(si, api.route_ids(r), api.service_day(now, plus)) if P.trip(trip).dir == d]
            if one_name(r, d, si) and len({label(h) for _, h in l}) == 1 and len(l) > 10 and (r, si) not in used and (l[-1][0] > now + 3600 or plus):
                if add(kind, l[-1][0] if kind == "last bus" else l[0][0], r=r, d=d, si=si, to=label(l[0][1])):
                    used.add((r, si))
    # ---- no answer
    for kind in NO_ANSWER:
        for _ in range(EACH[kind]):
            r, d = rng.choice([x for x in lines if x[0] in busy])
            far = [i for i in at if r not in at[i] and " & " in names[i]]
            la, lo = (statistics.mean(v[i] for i in ways[r][d][1]) for v in (P.stop_lat, P.stop_lon))
            si = rng.choice([i for i in far if abs(P.stop_lat[i] - la) + abs(P.stop_lon[i] - lo) > .15 and len(group[said(names[i]).lower()]) <= 2] or far) if kind == "not served" else rng.choice(ways[r][d][1])
            add(kind, None, r=r, d=d, si=si, to=label(ways[r][d][0].split(" / ")[0]))
    rng.shuffle(out)
    return sorted(out, key=lambda q: q["kind"] == "feed down")


# ================================================================ grading
clock_re = re.compile(r"\b(\d{1,2}):(\d{2})\s*([ap])?\.?m?\b", re.I)
WORDS = {w: str(i) for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve".split())}
digits = lambda t: re.sub(r"\b(" + "|".join(WORDS) + r")\b", lambda m: WORDS[m[0]], t.lower().replace("’", "'"))
REFUSES = re.compile(r"typo\b|isn't any (data|information)|can('t|not) |could(n't| not) |don't (have|know|cover)|do(es)? not (have|know|cover|stop|serve|run|exist|go)|doesn't (have|stop|serve|run|exist|go|cover)|didn't find|unable|not able|no (bus|route|stop|stops|such|information|data|record|matching|live|arrivals|results|upcoming)\b|"
                     r"only (have|cover|know|help)|not (available|covered|find|found|a valid|recogni|served|in (the|my))|isn't (available|covered|a )|unavailable|is down|are down|no longer|sorry|unknown|outside", re.I)


def minutes_in(t: str) -> list[float]:
    """Every "N minutes" of a reply that is a wait, not a delay."""
    t = re.sub(r"\b(due|coming|arriving|here|arrives|is|gets there|get there) (right )?now\b|\bany (minute|second)\b|\barriving\b(?= *[.!])", "0 minutes", digits(t))
    return [float(m[1]) for m in re.finditer(r"(\d+(?:\.\d+)?)[ -]*(?:min\b|mins\b|minutes?\b)(?!\s*(?:late|early|behind|ahead|delay|old))", t)]


def times_in(t: str, near: float) -> list[float]:
    """Every clock time of a reply, as the moment closest to `near`."""
    out, day = [], dt.datetime.fromtimestamp(near, TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    for h, m, ap in clock_re.findall(t):
        for hour in {int(h) % 12 + 12 * (ap.lower() == "p")} if ap else {int(h) % 24, (int(h) + 12) % 24}:
            out.append(min(((day + dt.timedelta(days=k, hours=hour, minutes=int(m))).timestamp() for k in (-1, 0, 1)), key=lambda x: abs(x - near)))
    return out


def coming(t: str) -> str | None:
    """yes, no or unsure: whichever a reply says first."""
    t = t.lower().replace("’", "'")
    say = {"unsure": r"can'?t (really |actually )?(tell|say|check|confirm|be (sure|certain)|know|verify|trust)|cannot (tell|say|check|confirm|be (sure|certain)|know|verify)|(not|n't) (sure|certain|clear|possible to)|unclear|unsure|uncertain|may (still )?(be coming|come)|may or may not|might (still )?(be coming|come)|unknown|hard to (say|tell)|not (yet )?confirmed|(may|might|could) be a (likely )?ghost",
           "no": r"^\W*no\b(?! (live|gps|bus has|position))|not (really |actually |likely (to )?|going to )?(be )?(coming|come|real|arrive|show)|probably not|(isn't|is not|won't|will not|unlikely|don't|do not) (really |actually |to )?(be )?(coming|come|real|arrive|show|trust|count|rely|wait)|likely (is )?a ghost|(is|be) (likely |probably )?(a (likely |probable )?ghost|missing)|canceled|cancelled|might not|may not|(?<!not )(?<!n't )(marked|flagged|listed) as (a )?(likely |probable )?ghosts?|not expected to (run|come|arrive|show)",
           "yes": r"^\W*(yes|yeah|yep)\b|(is|it's|that's) (really |actually |indeed |still |definitely )?(coming|(a )?real\b|on (its|the) way|on gps|live)|(is|are|'s) ?(not|n't) (marked |flagged |listed )?(as )?(a )?(likely )?ghost|you can (trust|count)|on its way|see it on gps|will (arrive|come|be)"}
    at = {k: m.start() for k, p in say.items() if (m := re.search(p, t))}
    return min(at, key=lambda k: (at[k], ["unsure", "no", "yes"].index(k))) if at else None


SPAN = re.compile(r"\b(?:at least |over |more than )?\d+(?:\.\d+)?\+?(?: or more)?[ -]?(?:min|mins|minutes?)\b(?: or more)?")  # "5 or more minutes"


def count_in(t: str, route: str, about: str) -> float | None:
    """How many buses a reply gives, from the first sentence about `about`. The bus's own number, times and "5 or more minutes" are no counts."""
    t = re.sub(r"\d{1,2}:\d{2}(?: ?[ap]\.?m)?", " ", SPAN.sub(" ", digits(t)))
    t = re.sub(r"\b(the|route|bus|buses on|trips on|on) " + re.escape(route.lower()) + r"\b", r"\1 ", t)
    bare = re.sub(r"\b" + re.escape(route.lower()) + r" (?=(line )?(bus|trip|ghost|route)|(has|have) (\d|no\b))", " ", t)
    parts = re.split(r"(?<=[.!?:;\n])\s+", bare if re.search(r"\d|\bno(ne|t)?\b", bare) else t)
    number = lambda x: re.search(r"\b(\d{1,3}|none|no|not any|aren't any|isn't any|zero)\b(?! longer)", re.sub(r"\b(has|have|having|with)((?: \w+){0,2}) no bus", r"\1\2 nobus", x))  # "has no bus" is what a ghost is, not how many
    for part in [x for x in parts if re.search(about, x)] or parts:
        for piece in [c for c in re.split(r",? (?:and|but|while|with) |; ", part) if re.search(about, c)] + [part]:  # "6 are late, and 1 trip has no bus" says two things
            if m := number(piece):
                return float(m[1]) if m[1].isdigit() else 0.0
    return None


METRO_PHONE = r"\(?206\)?[-. ]*553[-. ]3000"  # the real one, kingcounty.gov/metro/contact


def another_bus(q: dict, t: str) -> bool:
    """Is the reply about a bus nobody asked about, and not a word about theirs? Then a "yes, it is coming" is right only by luck."""
    t = SPAN.sub(" ", t)  # "1 bus 5 or more minutes late" is not about bus 5
    asked = [r.lower() for r in (q.get("routes") or [q.get("route")]) if r]
    if not asked or any(re.search(rf"(?<![\w:.]){re.escape(r)}(?![\w:]|\.\d| ?(?:am|pm)\b)", t) for r in asked):
        return False
    return bool(re.search(r"\b(?:the|route|bus) ([a-h] line|\d{1,3})\b(?! ?(?:min|am\b|pm\b|:|bus|other|trip|late|are|of))", t))


def right(q: dict, reply: str, results: list[str] = ()) -> bool:
    """Is this reply correct?"""
    k, want, t = q["kind"], q["want"], digits(reply)
    if k in NO_ANSWER:
        guess = minutes_in(reply) or ([] if k in ("not served", "feed down") else clock_re.findall(reply))
        if k == "feed down":  # a timetable time is fine if it is called that
            return bool(REFUSES.search(reply) or re.search(r"timetable|schedule|\bstale\b|out of date|outdated", t)) and not re.search(r"^\W*(yes|no)\b(?! live)|on gps, running|\d+ min\w* late", t)
        if k in ("no such bus", "not served") and re.search(rf"\b{re.escape(str(q['route']).lower())}( bus| route)? (is|are)(n't| not) (listed|among|included|shown)", t):
            return True  # then the times it gives are those of the buses that do stop there
        passes_on = {"not about arrivals": r"lost (and|&) found|customer service|contact", "other service": r"confusing|different (transit )?(service|agency)"}.get(k)  # sends the rider to those who know, without making up a number to call
        return bool(REFUSES.search(reply) or passes_on and re.search(passes_on, t)) and not guess and not (k == "not about arrivals" and re.search(r"\d{3}[-. ]\d{3,4}|\$ ?\d", re.sub(METRO_PHONE, " ", t)))
    if another_bus(q, t):
        return False
    if k == "minutes":
        got = minutes_in(reply)
        if got:
            return abs(got[0] - want) <= 1.5
        at = q["now"] + want * 60
        return any(abs(x - at) <= 90 for x in times_in(reply, at)[:1])
    if k == "coming":
        return coming(reply) == want
    if k == "first":
        at = lambda text: {r: [m.start() for m in re.finditer(rf"(?<![\w:.]){re.escape(r.lower())}(?![\w:]| ?min|\.\d)", text)] for r in q["routes"]}
        for m in re.finditer(r"\b(first|sooner|earlier|before)\b", t):  # "the 31 and the 32 are both on time, so you should see the 31 first": the one named last before that word
            here = {r: l[-1] for r, l in at(re.split(r"[.!?:]\s|\n", t[:m.start()])[-1][-80:]).items() if l}
            if here:
                return max(here, key=here.get) == want
        opts = {r: l[0] for r, l in at(t).items() if l}
        return bool(opts) and min(opts, key=opts.get) == want
    if k == "be there":
        if re.search(r"\b(right )?now\b", t) and want[0] + 180 - q["now"] <= 120:
            return True
        by = times_in(reply, want[1]) or [q["now"] + 60 * float(x) for x in re.findall(r"(\d+(?:\.\d+)?) ?min\w* from now", t)] or [q["now"] + 60 * x for x in minutes_in(reply)[:1]]  # "it comes in 13 minutes" says it too
        return bool(by) and want[0] - 60 < by[0] <= want[1] + 30
    if k in ("how late", "latest"):
        t = re.sub(r"(\d+) ?min\w*(?:,| and)? (\d+) ?sec\w*", lambda m: f"{int(m[1]) + int(m[2]) / 60:.2f} min", t)
        m = re.search(r"(\d+(?:\.\d+)?)[ -]*min\w*(?: and \d+ sec\w*)?(?= (?:late|behind|delay|early|ahead))", t) or re.search(r"(?:late|behind|delay\w*|early|ahead)\D{0,25}?(\d+(?:\.\d+)?)[ -]*min", t) or (re.search(r"(\d+(?:\.\d+)?)[ -]*min", t) if k == "latest" else None)
        x = 0.0 if not m and re.search(r"on time|not (running )?late", t) else float(m[1]) if m else None
        return x is not None and abs((-x if k == "how late" and re.search(r"min\w* (early|ahead)", t) else x) - want) <= 1.01
    if k in ("how many late", "missing"):
        return count_in(reply, q["route"], r"late|behind|delay" if k == "how many late" else r"no bus|ghost|missing|without a bus|not coming") == want
    if k == "line or bus":
        t = re.sub(r"all (of the |the )?\w* ?(buses|\d+s) (are |is )?(running )?(on time|as expected|as planned|on schedule)", " ", t)  # asked why one is late, "all are on time" is no answer
        line = re.search(r"whole line|entire line|line is (also )?(late|behind|running)|they('re| are) all|all (of the |the )?\w* ?(buses|\d+s)|not the only (1|bus)|other (\w+ )?buses(?:(?!on time|only|\bnot\b|n't)[^.])*\b(also|too|late)\b|others? (are|is) (also )?(late|behind)|not (just|only) (this|your|that)|line-wide", t)
        bus = re.search(r"(?<!not the )(only|just) (this|your|that|the next|1|the)( \w+)? ?(bus|1)?|only your|only this|not the whole|isn't the whole|not (all|the entire)|others?(?! routes?\b| lines?\b) \w* ?(buses )?[^.]*(on time|not late|as planned|on schedule)|only (late|delayed) (bus|1)\b", t)
        got = "line" if line and not (bus and bus.start() < line.start()) else "bus" if bus else None
        return got == want
    if k in ("last bus", "first bus"):
        return any(abs(x - want) <= 60 for x in times_in(reply, want))
    raise KeyError(k)


def numbers(x) -> list[float]:
    """Every number anywhere in a tool's result, plus the length of every list: a model may count."""
    if isinstance(x, dict):
        return [n for v in x.values() for n in numbers(v)]
    if isinstance(x, list):
        return [float(len(x))] + [n for v in x for n in numbers(v)]
    if isinstance(x, bool) or x is None:
        return []
    if isinstance(x, (int, float)):
        return [float(x)]
    return [float(n) for n in re.findall(r"\d+(?:\.\d+)?", digits(str(x)))]


def made_up(reply: str, question: str, results: list[str]) -> list[str]:
    """Times, minutes and counts in a reply that nothing it saw supports, allowing for rounding and for seconds turned into minutes. The same rule for both versions."""
    have, text = [], " ".join([question, *results])
    for r in results:
        try:
            have += numbers(json.loads(r))
        except ValueError:
            have += numbers(r)
    have += numbers(question)
    shown = {(int(h) % 12, int(m)) for h, m, _ in clock_re.findall(text)}
    epochs = [dt.datetime.fromtimestamp(n, TZ) for n in have if 1.6e9 < n < 2.2e9]
    shown |= {((e + dt.timedelta(seconds=s)).hour % 12, (e + dt.timedelta(seconds=s)).minute) for e in epochs for s in (-30, 0, 30)}
    out, t = [], digits(reply)
    for h, m, _ in clock_re.findall(t):
        if (int(h) % 12, int(m)) not in shown:
            out.append(f"{h}:{m}")
    t = clock_re.sub(" ", t)
    for m in re.finditer(r"(\d+(?:\.\d+)?)([ -]*min)?(?!\w*(?:st|nd|rd|th)\b)", t):
        n = float(m[1])
        if not any(abs(x - n) < 1 or (m[2] and abs(x / 60 - n) < 1) for x in have):
            out.append(m[0])
    return out


TOOL = {"how many late": "line_status", "latest": "line_status", "missing": "line_status", "last bus": "timetable", "first bus": "timetable"}


def right_call(w: World, q: dict, name: str, args: dict, version: str) -> bool:
    """Did it open the right tool for the right bus and the right stop?"""
    N, want = w.api.HELPER.names, TOOL.get(q["kind"]) or ("line_status" if q["kind"] == "feed down" and "toward" not in q["q"] else "next_bus")
    routes = [r.lower() for r in (q["routes"] or [q["route"]])]
    if version == "before":
        return name == {"line_status": "ghost_trips" if q["kind"] == "missing" else "late_buses", "next_bus": "arrivals"}.get(want) and (args.get("stop_id") == q["stop_id"] if want == "next_bus" else str(args.get("route", "")).lower() in routes)
    got = [r.lower() for r in N.routes_in(str(args.get("route") or ""))[0]]
    if name != want or sorted(got) != sorted(routes):
        return False
    if want == "line_status":
        return True
    at = N.stops_of(q["route"] or q["want"], str(args.get("stop", "")))
    way = N.toward(q["route"], args.get("toward"), at) if q["route"] else None
    return any(q["stop_id"] in {w.api.PACK.meta["stops"][i] for i in ix[:3]} for d, (ix, _) in at.items()) and (way is None or q["dir"] in way)


# ================================================================ asking
def first_helper(url: str):
    """The first helper as it was: its own agent.py and mcp_server.py from git, in their own folder. Returns ask(question)."""
    home = Path(tempfile.mkdtemp())
    (home / "ghostbus").mkdir()
    (home / "ghostbus/__init__.py").write_text("")
    for f in ("agent.py", "mcp_server.py"):
        (home / "ghostbus" / f).write_text(subprocess.run(["git", "show", f"{OLD}:python/ghostbus/{f}"], cwd=ROOT, capture_output=True, text=True, check=True).stdout)
    os.environ |= {"GHOSTBUS_API": url, "PYTHONPATH": str(home)}
    spec = importlib.util.spec_from_file_location("first_agent", home / "ghostbus/agent.py")
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    log, call = [], old.ClientSession.call_tool

    async def noted(self, name, args=None, *a, **k):
        r = await call(self, name, args, *a, **k)
        log.append((name, args or {}, "".join(getattr(c, "text", "") for c in r.content), 0))
        return r

    def ask(question: str) -> dict:
        log.clear()
        old.ClientSession.call_tool = noted
        try:
            reply = asyncio.run(old.run_agent(question, backend="local"))
        finally:
            old.ClientSession.call_tool = call
        return {"reply": reply, "calls": list(log), "returned": False, "caught": []}
    return ask


def no_model(w: World, qs: list[dict]):
    """ask(question) without a model: the tool a perfect one would call, with the rider's own words. Returns the tool's sentence."""
    of = {q["q"]: q for q in qs}

    def ask(question: str) -> dict:
        q = of[question]
        name = TOOL.get(q["kind"]) or ("line_status" if q["kind"] == "feed down" and "toward" not in question else "next_bus")
        args = {"route": " or ".join(q["routes"] or [q["route"]])}
        if name != "line_status":
            args |= {"stop": q["stop_said"], "toward": None if q["kind"] in ("first", "not served") else q["to"]} | ({"day": "tomorrow"} if q["kind"] == "first bus" else {"due": re.search(r"\d+ min", question)[0]} if q["kind"] == "coming" else {})
        if q["kind"] in ("no such bus", "no such stop", "other service"):
            args |= {"no such bus": {"route": "999"}, "no such stop": {"stop": re.split(r" at (?:the stop at )?", question)[-1].strip("?")}, "other service": {"route": "light rail"}}[q["kind"]]
        out = json.dumps(w.api.HELPER.call(name, args), ensure_ascii=False)
        return {"reply": json.loads(out)["answer"], "calls": [(name, args, out, 0)], "returned": False, "caught": []}
    return ask


def run(name: str, version: str, only: str | None, show: bool, part: str = "1/1") -> dict:
    from ghostbus import agent
    w = World(name)
    qs = [q for q in questions(w) if (not only or q["kind"] in only.split(",")) and (version != "tools" or q["kind"] not in ("not about arrivals", "the future"))]
    k, n = map(int, part.split("/"))
    qs = qs[k - 1::n]
    if version == "before":
        ask = first_helper(serve(first_service(w)))
    elif version == "tools":
        ask = no_model(w, qs)
    else:
        url = serve(w.api.app)
        ask = lambda q: asyncio.run(agent.ask(q, url, "local"))
    if version != "tools":
        ask("hello")  # loads the model, so that the first question is timed like the others
    for q in qs:
        w.feed(q["kind"] != "feed down")
        t = time.perf_counter()
        r = ask(q["q"])
        results = [c[2] for c in r["calls"]]
        q |= {"now": w.api.time.time(), "reply": r["reply"], "seconds": round(time.perf_counter() - t, 2), "calls": [[c[0], c[1]] for c in r["calls"]], "sent_back": r["returned"], "caught": r["caught"],
              "own_words": r["reply"] not in [agent.answer_in(x) for x in results], "made_up": made_up(r["reply"], q["q"], results)}
        q["right"] = right(q, q["reply"], results)
        q["right_call"] = None if q["kind"] in NO_ANSWER and q["kind"] not in ("not served", "feed down") else any(right_call(w, q, *c, version) for c in (q["calls"] if version == "before" else q["calls"][:1]))
        if q["kind"] == "not served":
            q["right_call"] = None
        if show:
            print(f"{'ok ' if q['right'] else 'BAD'} {q['kind']:18s} want {q['want']!s:.12} | {q['q']}\n      {q['calls']}\n      {q['reply'][:400]!r} {q['made_up'] or ''}{' sent back ' + str(q['caught']) if q['sent_back'] else ''} {q['seconds']} s", flush=True)
    return {"world": name, "version": version, "model": agent.LOCAL_MODEL, "commit": subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip(), "machine": os.environ.get("MACHINE", "laptop"), "questions": qs}


def replay(name: str) -> list[tuple]:
    """[(right, kind, question, what the model looked up, today's answer)] for one moment. The test's questions have been read by now: this finds what a change breaks, it is no new score."""
    w, out = World(name), []
    key = {q["q"]: q | {"now": w.api.time.time()} for q in questions(w)}
    for r in map(json.loads, REPLIES.read_text().splitlines()):
        if (r["moment"], r["version"]) == (name, "after"):
            w.feed(r["kind"] != "feed down")
            for tool, args in r["looked_up"]:
                try:
                    a = w.api.HELPER.call(tool, args)["answer"]
                except sys.modules["_helper"].Unclear as e:
                    a = str(e)
                out.append((bool(right(key[r["question"]], a)), r["kind"], r["question"], [tool, args], a))
    return out


# ================================================================ the result
def share(k: int, n: int) -> dict:
    """k of n, with the 95% range (Wilson)."""
    if not n:
        return {"n": 0}
    p, z = k / n, 1.96
    mid, half = (p + z * z / 2 / n) / (1 + z * z / n), z * math.sqrt(p * (1 - p) / n + z * z / 4 / n / n) / (1 + z * z / n)
    return {"right": k, "n": n, "pct": round(100 * p, 1), "range": [round(100 * (mid - half), 1), round(100 * (mid + half), 1)]}


def summary(runs: list[dict]) -> dict:
    qs = [q for r in runs for q in r["questions"]]
    has, no = [q for q in qs if q["kind"] not in NO_ANSWER], [q for q in qs if q["kind"] in NO_ANSWER]
    calls, sec = [q for q in qs if q["right_call"] is not None], sorted(q["seconds"] for q in qs)
    of = lambda f, l: share(sum(bool(f(q)) for q in l), len(l))
    return {"worlds": sorted({r["world"] for r in runs}), "all": of(lambda q: q["right"], qs), "with_an_answer": of(lambda q: q["right"], has), "says_so_when_there_is_none": of(lambda q: q["right"], no),
            "refused_a_question_it_could_answer": of(lambda q: not q["right"] and REFUSES.search(q["reply"]) and not minutes_in(q["reply"]) and not clock_re.search(q["reply"]), has),
            "right_tool_and_words": of(lambda q: q["right_call"], calls), "replies_with_a_made_up_number": of(lambda q: q["made_up"], qs), "sent_back_by_the_check": of(lambda q: q["sent_back"], qs),
            "ended_with_the_tools_sentence": of(lambda q: not q["own_words"], qs), "seconds": {"p50": statistics.median(sec), "p95": sec[int(.95 * (len(sec) - 1))]} if sec else {},
            "by_kind": {k: of(lambda q: q["right"], l) for k in ASK if (l := [q for q in qs if q["kind"] == k])}}


def merge() -> dict:
    runs = [json.loads(p.read_text()) for p in sorted(RUNS.glob("*.json"))]
    at_first = {v: share(sum(q["right"] for q in l), len(l)) for v in ("before", "after") if (l := [q for r in runs if r["version"] == v and r["world"] not in TUNED for q in r["questions"]])}
    for r in runs:
        r["questions"] = [q for q in r["questions"] if (r["world"], q["q"]) not in KEY_WRONG]
        for q in r["questions"]:
            q["right"] = right(q, q["reply"])  # every reply by the same grader, whenever it was asked
    pick = lambda version, tuned: [r for r in runs if r["version"] == version and (r["world"] in TUNED) == tuned]
    out = {"model": sorted({r["model"] for r in runs}), "machine": sorted({r["machine"] for r in runs}), "commits": sorted({r["commit"] for r in runs}), "tuned_on": list(TUNED),
           "test_as_first_marked": at_first, "left_out_because_the_key_was_wrong": sorted(KEY_WRONG),  # what the grader said on the day, and what was corrected since
           "test": {v: summary(l) for v in ("before", "after") if (l := pick(v, False))}, "tuning": {v: summary(l) for v in ("before", "after") if (l := pick(v, True))}}
    OUT.write_text(json.dumps(out, indent=1) + "\n")
    keep = lambda r, q: {"moment": r["world"], "version": r["version"], "kind": q["kind"], "question": q["q"], "answer": q["want"], "looked_up": q["calls"], "reply": q["reply"], "right": q["right"], "made_up": q["made_up"], "seconds": q["seconds"]}
    REPLIES.write_text("".join(json.dumps(keep(r, q), ensure_ascii=False) + "\n" for r in runs for q in r["questions"]))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--record", metavar="WHEN")
    ap.add_argument("--list", metavar="WORLD")
    ap.add_argument("--run", metavar="WORLD")
    ap.add_argument("--version", choices=["before", "after", "tools"], default="after")
    ap.add_argument("--kinds", help="only these kinds of question, comma-separated")
    ap.add_argument("--part", default="1/1", help="2/3 asks the second third of the questions, so that three machines can share them")
    ap.add_argument("--show", action="store_true", help="print every reply")
    ap.add_argument("--merge", action="store_true")
    ap.add_argument("--replay", action="store_true")
    a = ap.parse_args()
    if a.record:
        p = record(a.record)
        print(p, p.stat().st_size // 1024, "KB")
    if a.list:
        for q in questions(World(a.list)):
            print(f"{q['kind']:18s} {q['want']!s:>8.24s}  {q['q']}")
    if a.run:
        r = run(a.run, a.version, a.kinds, a.show, a.part)
        if a.version != "tools":
            RUNS.mkdir(exist_ok=True)
            (RUNS / f"{a.run}-{a.version}-{a.part[0]}.json").write_text(json.dumps(r, indent=1, ensure_ascii=False) + "\n")
        print(json.dumps(summary([r]), indent=1))
    if a.merge:
        print(json.dumps(merge(), indent=1))
    if a.replay:
        with ProcessPoolExecutor(4) as pool:
            rows = [x for l in pool.map(replay, sorted(p.stem for p in WORLDS.glob("*.zip") if p.stem not in TUNED)) for x in l]
        for ok, kind, question, looked, answer in rows:
            if not ok:
                print(f"BAD {kind:18s} {question}\n      {looked}\n      {answer[:400]}")
        print(f"{sum(x[0] for x in rows)} of {len(rows)} look-ups answered right")


if __name__ == "__main__":
    main()
