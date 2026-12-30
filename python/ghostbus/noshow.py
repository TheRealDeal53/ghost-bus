"""Will a bus come for this trip at all? One snapshot, plus the memory of today's looks (looks.py).

Like nowcast.py this file is the single source of truth: noshow_train.py learns from exactly what the live site computes.

What gives a missing bus away is its *run*: the chain of trips one bus makes in a day. When nobody showed up for the run's
earlier trips, nobody will for the next one either, and that is known before the next one is even due.

The chance is the average of two simple models on the same columns, which beat either alone (noshow_train.py):
  a table   how often no bus came on past days, by the run's situation (seven of them) and the minutes from the start
  trees     100 small boosted trees, evaluated by trees.py

No GPS is not proof of a missing bus. Two cases are kept apart and never called ghosts:
  * lines where whole trips often go by without a position (the streetcars, small shuttles): `Model.tracked` says which
  * trips the agency has assigned a bus to that is not sending anything: a broken GPS unit looks exactly like that
"""
from __future__ import annotations

import json
import math

import numpy as np

FEATURES = [
    "since_start", "to_end", "agency_delay",                                 # the timetable, and how late the agency expects it
    "run_had_bus", "run_no_show", "run_quiet", "run_ahead", "run_behind",    # the same bus's other trips today
    "layover", "line_rate", "line_now",                                      # and how reliably this line reports, usually and right now
]
SITUATIONS = ("no bus all day, 2+ trips missed", "no bus all day, 1 trip missed", "bus gone, 1+ trips missed", "run not seen yet", "first trip of the run", "bus seen today", "agency expects it late")
STEPS = (-25, -15, -7, -2, 2, 5, 8, 12, 15, 20)  # minutes from the start; each step lasts until the next
EARLY_S = 25 * 60      # looked at from this long before the start
MISSED = 2             # a trip nobody showed up for: at least this many looks while it should have been under way, and never a bus
SETTLE_S, ENDING_S = 240, 60  # under way: from this long after its start until this long before its end
FRESH_S = 600
LATE_MIN = 10          # the agency already expects it this late: its bus is probably still busy elsewhere
TRACKED = 0.90         # a line reports often enough to judge when at least this share of its trips had a bus
BLACKOUT = 0.60        # with fewer buses than this reporting, of those that should, the feed is broken, not the service


class Runs:
    """{run: [(start, end, trip id), ...] in order} for a service day; times in seconds after the day's origin."""

    def __init__(self, pack):
        self.p, self._day, self._ids = pack, {}, list(pack.ix)

    def __call__(self, day: str) -> dict:
        d = self._day.get(day)
        if d is None:
            p, d = self.p, {}
            for i in np.nonzero(p.services(day)[p.trip_svc])[0].tolist():
                a = int(p.trip_start[i])
                d.setdefault(int(p.trip_block[i]), []).append((a, a + int(p.prof_off[p.prof_end[int(p.trip_prof[i]) + 1] - 1]), self._ids[i]))
            for v in d.values():
                v.sort()
            if len(self._day) > 3:
                self._day.clear()
            self._day[day] = d
        return d


def rows(pack, runs: Runs, origin, now: int, veh: dict, ups: list, memory, rates: dict, tracked=lambda route: True) -> tuple[list, np.ndarray]:
    """([(trip, day)], one feature row each): every listed trip near or past its start that has had no bus and has none assigned.

    rates: {route id: share of its trips that had a bus on past days}."""
    on, last = set(), {}  # (trip, day) with a bus now; (day, run) -> (newest report, start of the trip it came from)
    for v in veh.values():
        k = pack.ix.get(v["trip"]) if v["trip"] else None
        if k is not None:
            on.add((v["trip"], v["start_date"]))
            r = v["start_date"], int(pack.trip_block[k])
            if r not in last or v["ts"] > last[r][0]:
                last[r] = v["ts"], int(pack.trip_start[k])
    line: dict[str, list] = {}  # of the trips a line should be running now: [with a bus, all]
    todo = []
    for u in ups:
        k = pack.ix.get(u["trip"])
        if k is None or not u["start_date"] or u["canceled"]:
            continue
        o, st = origin(u["start_date"]), int(pack.trip_start[k])
        en = st + int(pack.prof_off[pack.prof_end[int(pack.trip_prof[k]) + 1] - 1])
        has = (u["trip"], u["start_date"]) in on
        if o + st + 300 < now < o + en - 60:
            n = line.setdefault(u["route"], [0, 0])
            n[0] += has
            n[1] += 1
        if not has and not u["vehicle"] and now >= o + st - EARLY_S and tracked(u["route"]) and u["trip"] not in memory.seen.get(u["start_date"], ()):
            todo.append((u, k, o, st, en))
    keys, X = [], []
    a, b = (sum(n[i] for n in line.values()) for i in (0, 1))
    if b >= 30 and a / b < BLACKOUT:
        todo = []
    for u, k, o, st, en in todo:
        ahead = [x for x in u["stops"] if x[1] > now]
        if not ahead:
            continue
        day, run, t = u["start_date"], int(pack.trip_block[k]), pack.trip(u["trip"])
        q, eta = min(ahead)
        i = min(len(t.seq) - 1, int(np.searchsorted(t.seq, q)))
        L, mem = runs(day).get(run, []), memory.seen.get(day, {})
        j = next((x for x, z in enumerate(L) if z[2] == u["trip"]), 0)
        had = missed = 0
        for a, b, tid in L[:j]:
            if tid in mem or (tid, day) in on:
                had, missed = had + 1, 0  # only what happened after its last appearance counts against it
            elif memory.between(o + a + SETTLE_S, o + b - ENDING_S) >= MISSED:
                missed += 1
        r = last.get((day, run))
        quiet = max([mem[z[2]] for z in L if mem.get(z[2])] + ([r[0]] if r else []), default=0)
        fresh = r is not None and now - r[0] < FRESH_S
        n = line.get(u["route"], (0, 0))
        keys.append((u["trip"], day))
        X.append(((now - o - st) / 60, (o + en - now) / 60, (eta - (o + st + t.off[i])) / 60,
                  had, missed, (now - quiet) / 60 if quiet else math.nan, float(fresh and r[1] > st), float(fresh and r[1] < st),
                  (st - L[j - 1][1]) / 60 if j else math.nan, rates.get(u["route"], 1.0), n[0] / n[1] if n[1] else math.nan))
    return keys, np.array(X, np.float32).reshape(-1, len(FEATURES))


def situation(X) -> np.ndarray:
    """Index into SITUATIONS for each row; -1 where there is nothing to fear: the run's bus is out on a later trip, or the
    whole line is dark, which says more about its GPS than about one bus."""
    f = lambda n: X[:, FEATURES.index(n)]
    had, missed, quiet, first = f("run_had_bus") > 0, f("run_no_show"), ~np.isnan(f("run_quiet")), np.isnan(f("layover"))
    s = np.select([~had & ~quiet & (missed >= 2), ~had & ~quiet & (missed == 1), missed >= 1, f("agency_delay") >= LATE_MIN, had | quiet, first], [0, 1, 2, 6, 5, 4], 3)
    return np.where((f("run_ahead") > 0) | (f("to_end") <= 2), -1, s)


def step(X) -> np.ndarray:
    return np.clip(np.searchsorted(STEPS, X[:, 0], "right") - 1, 0, len(STEPS) - 1)


def chances(table, trees, predict, X) -> np.ndarray:
    """The chance that no bus comes, for each row. trees: flattened, in log-odds; predict: trees.predict."""
    if not len(X):
        return np.zeros(0)
    s = situation(X)
    return np.where(s < 0, 0.0, (table[s, step(X)] + 1 / (1 + np.exp(-predict(trees, X)))) / 2)


class Model:
    """The exported model, how often each line reports, and the bar for calling a trip a likely ghost."""

    def __init__(self, path, predict):
        z = np.load(path)
        if list(z["features"]) != FEATURES or tuple(z["steps"].tolist()) != STEPS or len(z["table"]) != len(SITUATIONS):
            raise RuntimeError("no-show model and feature code disagree")
        self.table, self.trees, self.predict = z["table"], {k[2:]: z[k] for k in z.files if k.startswith("t.")}, predict
        self.bar, self.info, self.rates = float(z["bar"]), json.loads(str(z["info"])), dict(zip(z["routes"].tolist(), z["rates"].tolist()))

    def tracked(self, route: str) -> bool:
        return self.rates.get(route, 1.0) >= TRACKED

    def chances(self, X) -> np.ndarray:
        return chances(self.table, self.trees, self.predict, X)

    def judge(self, pack, runs, origin, now, veh, ups, memory) -> dict:
        """{(trip, day): (chance that no bus comes, how many trips in a row its bus has already missed)}"""
        keys, X = rows(pack, runs, origin, now, veh, ups, memory, self.rates, self.tracked)
        return {k: (float(p), int(x[FEATURES.index("run_no_show")])) for k, p, x in zip(keys, self.chances(X), X)}
