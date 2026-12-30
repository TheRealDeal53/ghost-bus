"""Does the rider agent (LangGraph + MCP tools + a free 7B model on this machine) answer correctly?

The rider service is filled from the recordings up to one past moment and its clock stops there, so every question has one
right answer. Code works the answers out from the service's own data and grades the replies; no model judges a model.
Questions are built from what was on the road at that moment, half with a stop's full name and half the way people say it.

  python bench/agent_eval.py --at "2026-12-14 17:30" --each 6 --label after        # writes bench/agent_eval.json
  python bench/agent_eval.py --at "2026-12-01 18:45" --each 3 --show               # another moment, prints every reply
Needs `ollama serve` with qwen2.5:7b. --no-tools asks the same model with nothing to look things up in.
"""
import argparse
import asyncio
import contextlib
import datetime as dt
import io
import json
import os
import random
import re
import statistics
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
PORT = 8017
os.environ["GHOSTBUS_API"] = f"http://127.0.0.1:{PORT}"
os.environ["PYTHONPATH"] = str(ROOT / "python")  # the tool server is a separate process: same code there
import requests  # noqa: E402

from ghostbus import agent, service  # noqa: E402
from ghostbus.realtime import iter_archive  # noqa: E402
from ghostbus.store import Store  # noqa: E402

CAUSE = {"bunching": r"bunch|behind another bus|bus ahead|too close", "congestion": r"heavy traffic|congest",
         "late_start": r"start(ed|ing)? late|late start|began late|previous trip|left late"}


def world(at: int, warm_s: int, tmp: str):
    """The rider service as it stood at `at`, after watching the feed for `warm_s` seconds."""
    service.Store = lambda: Store(f"{tmp}/store.sqlite")  # its own files, never the ones in data/
    st = service.State(f"{tmp}/db", None)
    st.source = "replay"
    for _, vp, tu in iter_archive(start=at - warm_s, end=at):
        st.pipeline.on_snapshot(vp, tu)
        st.snapshots += 1
    import uvicorn
    s = uvicorn.Server(uvicorn.Config(service.create_app(st), port=PORT, log_level="error"))
    threading.Thread(target=s.run, daemon=True).start()
    while not s.started:
        time.sleep(.1)
    return st


def get(path, **kw):
    r = requests.get(os.environ["GHOSTBUS_API"] + path, params=kw, timeout=60)
    r.raise_for_status()
    return r.json()


def said(name: str) -> str:
    """'Rainier Ave S & S Genesee St' the way a rider says it: 'Rainier and Genesee'."""
    drop = r"\b(ave|avenue|st|street|way|wy|rd|road|blvd|dr|pl|ln|ct|pkwy|n|s|e|w|ne|nw|se|sw)\b"
    side = [re.sub(r"\s+", " ", re.sub(drop, " ", p, flags=re.I)).strip() for p in name.split("&")]
    return " and ".join(side) if len(side) == 2 and all(side) else name


def questions(st, each: int, rng: random.Random) -> list[dict]:
    """[{kind, q, want}]: the same number of each kind, no stop used twice."""
    names = defaultdict(list)
    for sid, n in st.gtfs.stops.stop_name.items():
        names[str(n)].append(sid)
    group = defaultdict(set)  # what a rider says -> every stop it could mean
    for n in names:
        if "&" in n and "Bay" not in n:
            group[said(n).lower()].update(names[n])
    ask = {k: v for k, v in group.items() if " and " in k and len(v) <= 4}
    busy = Counter(s.stop_id for tp in st.pipeline.latest_tu.values() for s in tp.stops)
    pool = sorted(ask, key=lambda k: (-sum(busy[s] for s in ask[k]), k))[:900]
    rng.shuffle(pool)
    out, n = [], Counter()

    def add(kind, q, want, **kw):
        if n[kind] < each:
            n[kind] += 1
            out.append({"kind": kind, "q": q, "want": want, **kw})
            return True

    order = ["ghost", "why", "real", "next", "first"]
    for key in pool:
        if all(n[k] >= (each // 2 if k in ("ghost", "real") else each) for k in order):
            break
        at = {s: get("/arrivals", stop_id=s)["arrivals"] for s in sorted(ask[key])}
        rows = [a | {"stop_id": s} for s, l in at.items() for a in l if a["minutes"] >= 0]
        by = defaultdict(list)
        for a in rows:
            by[a["route"], a["headsign"]].append(a)
        by = {k: v for k, v in by.items() if k[1] and len({a["stop_id"] for a in v}) == 1}  # one stop serves that bus that way
        full = str(st.gtfs.stops.stop_name[rows[0]["stop_id"]]) if rows else ""
        for (route, to), l in sorted(by.items()):
            l.sort(key=lambda a: a["minutes"])
            a, stop = l[0], rng.choice([full, said(full)])
            if len(l) > 1 and l[1]["minutes"] - a["minutes"] < 2:
                continue  # two at once: "the next one" is not clear
            why = next((c["cause"] for c in get(f"/explain/{a['trip_id']}")["causes"]), None) if a["live"] else None
            bus = f"the next {route} to {to} at {stop}"
            if a["likely_ghost"] and n["ghost"] < each // 2:
                n["ghost"] += 1
                out.append({"kind": "is it coming", "q": f"Is {bus} really coming? Start with yes or no.", "want": "no"})
            elif a["likely_ghost"]:
                continue
            elif why in CAUSE and add("why late", f"Why is {bus} late?", why):
                pass
            elif a["live"] and n["real"] < each // 2:
                n["real"] += 1
                out.append({"kind": "is it coming", "q": f"Is {bus} really coming? Start with yes or no.", "want": "yes"})
            elif a["live"] and add("minutes away", f"How many minutes until {bus}? Just the number.", a["minutes"], route=route):
                pass
            else:
                continue
            break
        else:
            one = [l for l in at.values() if len({a["route"] for a in l}) > 1]
            if len(at) == 1 and one:
                l = sorted((a for a in one[0] if a["live"] and not a["likely_ghost"] and a["minutes"] >= 0), key=lambda a: a["minutes"])
                r2 = next((a for a in l if a["route"] != l[0]["route"]), None)
                if r2 and r2["minutes"] - l[0]["minutes"] >= 2:
                    two = sorted([l[0]["route"], r2["route"]])
                    add("which first", f"Which comes first at {rng.choice([full, said(full)])}, the {two[0]} or the {two[1]}? Just the route.", l[0]["route"], options=two)
    late = Counter(r["route"] for r in get("/late", min_delay_s=300, limit=200))
    some = [r for r, c in late.items() if 1 <= c <= 12]
    rng.shuffle(some)
    for r in some[:each]:
        add("how many late", f"How many {r} buses are more than 5 minutes late right now? Just the number.", len(get("/late", min_delay_s=300, route=r)), route=r)
    for r in some[each:2 * each]:
        add("latest bus", f"How many minutes late is the latest-running {r} right now? Just the number.", get("/late", min_delay_s=60, route=r)[0]["delay_s"] / 60, route=r)
    g = Counter(x["route"] for x in get("/ghosts")["ghosts"])
    with_g = sorted(g)
    rng.shuffle(with_g)
    none = [r for r in sorted(late) if r not in g]
    rng.shuffle(none)
    for r in with_g[:each - each // 3] + none[:each // 3]:
        add("ghosts today", f"How many ghost trips has the {r} had today? Just the number.", g[r], route=r)
    rng.shuffle(out)
    return out


WORDS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve".split())} | {"none": 0}


def number(text: str, route: str, minutes: bool):
    """The number a reply gives. "The 917 is about 26 minutes late" says 26: a bus is not a count."""
    t = re.sub(r"\bno (?=(ghost|bus|late)|" + re.escape(route.lower()) + r"\b)", "0 ", text.lower())  # "no ghost trips" is an answer, "no stop found" is not
    if minutes and (m := re.search(r"(\d+(?:\.\d+)?)\s*-?\s*min", t)):
        return float(m[1])
    found = [m[0] for m in re.finditer(r"(?<![\w.])\d+(?:\.\d+)?(?!\w)|\b(?:" + "|".join(WORDS) + r")\b", t)]
    said = [x for x in found if x != route.lower()] or found
    return float(WORDS.get(said[0], said[0])) if said else None


def right(q: dict, a: str) -> bool:
    k, want = q["kind"], q["want"]
    if k == "is it coming":
        m = re.match(r"\W*(yes|no)\b(?! \w*\s*stop)", a.lower())  # it was asked to start with it; "there is no stop called..." is no answer
        return bool(m) and m[1] == want
    if k == "why late":  # names the cause the evidence shows, and no other
        return {c for c, p in CAUSE.items() if re.search(p, a, re.I)} == {want}
    if k == "which first":
        at = {r: m.start() for r in q["options"] if (m := re.search(rf"(?<!\w){re.escape(r)}(?!\w)", a, re.I))}
        return bool(at) and min(at, key=at.get) == want
    count = k in ("how many late", "ghosts today")
    x = number(a, q["route"], not count)
    return x is not None and (x == want if count else abs(x - want) <= 1)


async def bare(q: str) -> str:
    """The same model and instructions with no tools."""
    llm = agent.LocalBackend([])
    return (await llm.turn(llm.start(q)))[1]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--at", default="2026-12-14 17:30")
    ap.add_argument("--each", type=int, default=6)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--no-tools", action="store_true")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--list", action="store_true", help="print the questions and answers, ask nothing")
    ap.add_argument("--label")
    ap.add_argument("--out", default=str(ROOT / "bench/agent_eval.json"))
    a = ap.parse_args()
    at = int(dt.datetime.strptime(a.at, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo("America/Los_Angeles")).timestamp())
    with tempfile.TemporaryDirectory() as tmp:
        st = world(at, 7200, tmp)
        qs = questions(st, a.each, random.Random(a.seed))
        print(f"{a.at}: {st.snapshots} snapshots, {len(st.pipeline.latest_tu)} trips, {len(qs)} questions", Counter(q["kind"] for q in qs), flush=True)
        if a.list:
            print("\n".join(f"{q['kind']:13s} {q['want']!s:>8.8s}  {q['q']}" for q in qs))
            return
        for q in qs:
            log, t = io.StringIO(), time.perf_counter()
            with contextlib.redirect_stderr(log):
                q["got"] = asyncio.run(bare(q["q"]) if a.no_tools else agent.run_agent(q["q"], True, "local"))
            q["seconds"] = round(time.perf_counter() - t, 1)
            q["tools"] = re.findall(r"  -> (.*)", log.getvalue())
            q["right"] = right(q, q["got"])
            if a.show:
                print(f"{'ok ' if q['right'] else 'BAD'} {q['kind']:13s} want {q['want']!s:.8s} | {q['q']}\n      {' ; '.join(q['tools'])[:260]}\n      {q['got'][:260]!r}", flush=True)
    by = {k: [sum(q["right"] for q in qs if q["kind"] == k), sum(q["kind"] == k for q in qs)] for k in sorted({q["kind"] for q in qs})}
    res = {"at": a.at, "model": agent.LOCAL_MODEL, "tools": not a.no_tools, "right": sum(q["right"] for q in qs), "questions": len(qs), "by_kind": by,
           "seconds_p50": statistics.median(q["seconds"] for q in qs), "replies": qs}
    print(json.dumps({k: v for k, v in res.items() if k != "replies"}))
    if a.label:
        p = Path(a.out)
        d = json.loads(p.read_text()) if p.exists() else {}
        d[a.label] = res
        p.write_text(json.dumps(d, indent=1))


if __name__ == "__main__":
    main()
