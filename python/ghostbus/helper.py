"""What an AI assistant can ask Ghost Bus: three tools, each for something riders really ask.

  next_bus     when it comes, whether it is really coming, how late it is, which of two comes first, when to be at the stop
  line_status  how a whole line is doing right now: buses on GPS, how many are late, trips that probably have no bus
  timetable    the first and the last bus of a day at a stop, and the scheduled times in between

A small model mixes up ids, epoch times and long lists. The first version gave it those and got 20 of 42 questions right. So these
tools take names the way people say them, do the matching and the arithmetic themselves, and put a finished sentence in `answer`,
beside the numbers it was made from. What nobody can know is said there too, never left out (bench/agent_eval.py measures all this).

Everything comes from the site's own functions (deploy/vercel/api/index.py, passed in as `site`): an assistant and the page
cannot disagree. `says` holds the page's wording, from public/verdict.js; test_helper.py checks that the two stay the same.
"""
from __future__ import annotations

import datetime as dt
import math
import re
import statistics
import threading
from urllib.parse import urlencode

try:
    from .names import Names, sign_fits
except ImportError:  # the copy inside the site, where modules sit side by side
    from _names import Names, sign_fits

SITE = "https://ghost-bus-one.vercel.app"
LATE_MIN, QUIET_S = 5, 300  # as on the page
OLD_S = 180
ANOTHER_DAY = re.compile(r"\b(tomorrow|yesterday|later|weeks?|weekend|months?|(mon|tues?|wed(nes)?|thu(rs)?|fri|sat(ur)?|sun)(day)?s?|(jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)[a-z]* \d+)\b", re.I)
NOT_YET = "Nobody can know yet {} {}: Metro's live data only covers right now. Check again shortly before you leave."
NIGHT_H = 4  # a day of service ends around 4 AM: at 1 AM "tonight" still means last evening's buses
ABOUT = ("Live King County Metro buses in and around Seattle: whether a bus is really coming, when, and how late. Every tool returns `answer`, a finished sentence that is already "
         "checked: base the reply on it, and never add a time or a number that is not in the result. It covers King County Metro's buses and streetcars only: no light rail, "
         "ferries, trains, fares or lost property, and nothing about the future beyond the timetable.")
NOT_OURS = [(re.compile(rf"\b({words})\b", re.I), name) for words, name in (
    ("link|light ?rail|(?:1|2|one|two|t) line", "light rail"), ("trains?|sounder|amtrak", "trains"), ("monorail", "the monorail"), ("ferry|ferries|water taxi", "ferries"), ("uber|lyft|taxis?|cabs?", "taxis"))]
TEXT = lambda d: {"type": "string", "description": d}
STOP = TEXT("The stop in the rider's own words, all of it: a corner, a place, or the number on its sign.")
TOWARD = TEXT("Where the rider is going, in their own words. Leave it out if they did not say.")
READS = {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False}
TOOLS = [
    {"name": "next_bus", "title": "Is my bus really coming?", "annotations": READS,
     "description": "The next bus at a stop, live: how many minutes away, whether it is really coming, how late it is, whether only this bus is late or the whole line, when to be at the stop, "
                    "and which of two buses comes first. Not for the first or the last bus of a day.",
     "inputSchema": {"type": "object", "properties": {"route": TEXT('The number or name of the bus ("the next 5 to ..." is route 5). To compare two, both in one call: "5 or 40". "any" for every bus at the stop.'), "stop": STOP, "toward": TOWARD,
                                                      "due": TEXT('Only when the rider says when an app or a sign shows this bus, in their words: "in 26 min", "at 7:10 PM". The answer is then about that very bus.')},
                     "required": ["route", "stop"], "additionalProperties": False}},
    {"name": "line_status", "title": "How is a line doing?", "annotations": READS,
     "description": "A whole bus line right now, when no stop is named: how many of its buses are on GPS, how many are late, how late the latest is, and trips that probably have no bus (ghosts).",
     "inputSchema": {"type": "object", "properties": {"route": TEXT("The number or name of the bus. Leave out for the whole network."),
                                                      "late_minutes": {"type": "integer", "minimum": 1, "maximum": 60, "description": "Count a bus as late from this many minutes, if the rider gave a number. 5 if left out."},
                                                      "toward": TOWARD,
                                                      "when": TEXT("Only if the rider asks about another time than now, in their own words.")},
                     "additionalProperties": False}},
    {"name": "timetable", "title": "First, last and scheduled buses", "annotations": READS,
     "description": "The last bus tonight, the first bus of a day, and the scheduled times of a bus at a stop. Not live.",
     "inputSchema": {"type": "object", "properties": {"route": TEXT("The number or name of the bus."), "stop": STOP, "toward": TOWARD,
                                                      "day": TEXT('"today" (if left out), "tomorrow", a weekday, or a date like 2026-12-31.')},
                     "required": ["route", "stop"], "additionalProperties": False}}]

whole = lambda x: math.floor(x + .5)  # as JavaScript rounds
clean = lambda head: re.sub(r" (Via|Of|And|The) ", lambda m: m[0].lower(), head)
due = lambda a: a["ours"] or a["official"]
dead = lambda a: a["status"] in ("likely_ghost", "canceled")
live = lambda a, now: a["status"] == "tracked" and now - (a["report_ts"] or 0) <= QUIET_S
listed = lambda l: l[0] if len(l) == 1 else ", ".join(l[:-1]) + " and " + l[-1] if l else ""


def no_show(a: dict) -> str:
    m = a.get("missed") or 0
    return (f"The bus that runs this trip also missed its last {m} trips." if m > 1 else "The bus that runs this trip didn't show up for the one before it." if m
            else "It should have left by now, but no bus has shown up on GPS.")


def says(a: dict, now: float) -> tuple[str, str]:
    """(is it coming, the evidence in one sentence) for one arrival, as the page puts it."""
    st, risk = a["status"], a.get("risk")
    if st == "canceled":
        return "no", "King County Metro canceled this trip."
    if st == "likely_ghost":
        return "probably not", no_show(a)
    if st == "overdue":
        return "not sure", "No bus has shown up on GPS yet." + (" It may still be coming." if risk is None else f" On past days, about {min(9, max(1, whole((1 - risk) * 10)))} in 10 like this still came.")
    if st == "untracked":
        return "not sure", "This line usually runs without sharing its location, so we can't check it."
    if st == "late_start":
        return "yes, but it starts late", "Its bus is still finishing another trip, or Metro expects a late start."
    if st == "no_gps":
        return "not sure", "This bus has stopped sending its location. It may still be coming."
    if st == "tracked":
        seen = now - a["report_ts"] if a["report_ts"] else math.inf
        if seen > QUIET_S:
            return "not sure", f"This bus last sent its location {whole(seen / 60)} min ago. It may still be coming." if seen < math.inf else "This bus has stopped sending its location. It may still be coming."
        return "yes", "The bus is at its first stop, waiting to leave." if a["waiting"] else "We can see it on GPS."
    if st == "upcoming" and (risk or 0) >= .25:
        return "maybe not", f"{no_show(a) if a.get('missed') else 'Trips like this one are often missing.'} It isn't due yet, so check again before you go."
    return "expected", "This is the scheduled plan. We'll know more once the bus starts moving."


class Unclear(Exception):
    """The tool was called in a way it cannot use. The message tells the model what to change."""


class Nothing(Exception):
    """No such bus or stop, or not one of Metro's. The message is the answer."""

    def __init__(self, answer: str, **more):
        super().__init__(answer)
        self.more = more


class Helper:
    def __init__(self, site):
        self.site, self._names, self._lock = site, None, threading.Lock()

    @property
    def names(self) -> Names:
        with self._lock:
            if self._names is None:
                self._names = Names(self.site.PACK)
        return self._names

    def call(self, name: str, args: dict) -> dict:
        """Run one tool by its name."""
        tool = {t["name"]: t for t in TOOLS}[name]["inputSchema"]
        args, takes = {k: v for k, v in args.items() if v not in (None, "", [])}, tool["properties"]
        if wrong := sorted(set(args) - set(takes)):
            raise Unclear(f"{name} has no argument {listed(wrong)}. It takes {listed(list(takes))}.")
        for k, v in args.items():
            if takes[k]["type"] == "integer":
                try:
                    args[k] = max(takes[k]["minimum"], min(takes[k]["maximum"], int(float(v))))
                except (TypeError, ValueError, OverflowError):
                    raise Unclear(f"{k} is a whole number of minutes.")
            else:
                args[k] = " ".join((" or ".join(map(str, v)) if isinstance(v, list) else str(v)).split())[:120]
        if "stop" in tool.get("required", ()) and "stop" not in args and "route" in args and "toward" in args:  # "toward Fremont, Roosevelt and 45th" holds both
            stop, way = self._where(self.names.routes_in(args["route"])[0], args["toward"], None)
            if way and self.names.stops(stop):
                args |= {"stop": stop, "toward": way}
        if missing := [k for k in tool.get("required", ()) if k not in args and (k, name) != ("route", "next_bus")]:  # no route is every bus
            raise Unclear({"stop": "Which stop? A street corner, a place, or the number on the stop's sign.", "route": "Which bus? A route such as 7 or E Line."}[missing[0]])
        try:
            return getattr(self, name)(**{"due_said" if k == "due" else k: v for k, v in args.items()})
        except Nothing as e:
            return {"found": False, "answer": str(e), **e.more}

    # ------------------------------------------------------------ small things
    def clock(self, t: float, now: float | None = None) -> str:
        """5:42 PM; when that is not today, 1:09 AM tonight or 5:42 PM on Tuesday."""
        at = dt.datetime.fromtimestamp(t, self.site.nc.TZ)
        day = ""
        if now is not None:
            here, shift = dt.datetime.fromtimestamp(now, self.site.nc.TZ), dt.timedelta(hours=NIGHT_H)
            if at.date() != here.date():
                day = " tonight" if (at - shift).date() == (here - shift).date() else f" on {at:%A}"
        return f"{at:%I:%M %p}".lstrip("0") + day

    def link(self, route=None, stop=None) -> str:
        q = {k: v for k, v in (("route", route), ("stop", stop is not None and self.site.PACK.meta["stops"][stop])) if v}
        return f"{SITE}/{'?' + urlencode(q) if q else ''}"

    def _snapshot(self) -> tuple[dict, bool]:
        """(the network now, is it live)."""
        try:
            return self.site.snapshot(), True
        except self.site.HTTPException:  # the agency's feed is down: only the timetable is left
            return self.site.EMPTY, False

    def _old(self, s: dict, now: float) -> list[str]:
        return [f"Metro's live data is {whole((now - s['feed_ts']) / 60)} min old, so this may be off."] if now - s["feed_ts"] > OLD_S else []

    def _routes(self, said: str, stop: str | None = None) -> tuple[list[str], list[str]]:
        """(the routes meant, what to say about names that are none)."""
        if name := next((n for p, n in NOT_OURS if p.search(said)), None):
            raise Nothing(f"I only have King County Metro's buses and streetcars, so I can't check {name}.")
        got, no = self.names.routes_in(said, stop)
        told = [f'King County Metro has no bus called "{x}", so I can\'t check it.' for x in no]
        if not got:
            raise Nothing(" ".join(told) or "Which bus? A route such as 7 or E Line.")
        return got, told

    def _stops(self, said: str) -> list[int]:
        ix = self.names.stops(said)
        if not ix:
            like = self.names.like(said)
            raise Nothing(f'I can\'t find a King County Metro stop called "{said}".' + (f" Did you mean {' or '.join(like)}?" if like else "") + " A street corner or the number on the stop's sign works best.")
        return ix

    def _where(self, routes: list[str], stop: str, toward: str | None) -> tuple[str, str | None]:
        """(stop, direction) as the rider meant them. A small model puts both into one, or swaps them; what a bus says on its sign is no stop."""
        N, sign = self.names, lambda text: sum(sign_fits(head, text) == 1 for r in routes for head, _ in self.names.routes[r])  # on how many of the signs
        if not toward and (m := re.match(r"(.+?),?\s+(?:towards?|heading)\s+(.+)", stop, re.I)):
            stop, toward = m[1], m[2]
        if not N.stops(stop):
            if toward and sign(stop) and N.stops(toward):
                return toward, stop
            for m in re.finditer(r"\s*,\s*|\s+(?:at|from|on|and)\s+", stop, re.I):  # "Downtown Seattle at 3rd and Pike", "3rd and Pike, Downtown Seattle"
                for corner, head in ((stop[m.end():], stop[:m.start()]), (stop[:m.start()], stop[m.end():])):
                    if corner and head and sign(head) and N.stops(corner):
                        return corner, min((t for t in (toward, head) if t and sign(t)), key=sign)  # "Kirkland" can be on both signs of a line
        return stop, toward

    def _boards(self, routes: list[str], stop: str, toward: str | None, told: list[str]) -> list[tuple]:
        """[(route, direction, its stops here, best first; were they named)]. What the rider should know about the match goes into told."""
        N, out, none, here = self.names, [], [], None
        for r in routes:
            at = N.stops_of(r, stop)
            if not at:  # not one of its stops: maybe a corner a block off the line
                here = here or self._stops(stop)
                if not (at := N.beside(r, here[0])):
                    none.append(r)
                    continue
                told.append(f"The {r} does not stop at {N.name[here[0]]} itself, only close by.")
            way = N.toward(r, toward, at)
            keep = [d for d in at if way is None or d in way]
            if toward and (way is None or not keep):
                told.append(f'I can\'t tell which way "{toward}" is on the {r}, so this is every way.' if way is None else f"The {r} toward {toward} does not stop there, only the other way.")
            keep = keep or list(at)
            if len(routes) > 1 and any(at[d][1] for d in keep):
                keep = [d for d in keep if at[d][1]]  # comparing buses at one stop: only those that stop right there
            out += [(r, d, *at[d]) for d in keep]
        if none:
            lines = sorted({x for i in here for x in N.serves[i]}, key=lambda x: (len(x), x))
            no = f"The {listed(none)} {'does' if len(none) == 1 else 'do'} not stop at {N.name[here[0]]}."
            if not out:
                raise Nothing(f"{no} These do: {', '.join(lines[:12])}.", link=self.link(stop=here[0]))
            told.append(no)
        return out

    # ------------------------------------------------------------ next_bus
    def _bus(self, a: dict, si: int, now: float) -> dict:
        """One bus, as numbers a rider would use."""
        t, (coming, why), seen = due(a), says(a, now), live(a, now)
        out = {"route": a["route"], "toward": clean(a["headsign"]), "stop": self.names.name[si], "coming": coming, "time": self.clock(t, now), "minutes": max(0, whole((t - now) / 60))}
        if seen:
            d, by = a["delay_min"] or 0, min(a["early"] or t, t)
            out |= {"minutes_late": max(0, d), "be_at_stop_by": self.clock(by, now) if by - now > 60 else "now"}
            if a["early"]:
                out["likely_between"] = f"{self.clock(a['early'], now)} and {self.clock(a['late'], now)}"
            if d < 0:
                out["minutes_early"] = -d
        else:
            out["not_live"] = "timetable" if a["status"] in ("upcoming", "untracked", "overdue") else "Metro's estimate"
        return out | {"why": why}

    def _others(self, a: dict, s: dict) -> str:
        """Is the whole line late, or only this bus? Judged by the others on the road the same way."""
        t, late = self.site.PACK.trip(a["trip"]), a["delay_min"] or 0
        if late < LATE_MIN:
            return ""
        rest = [p[1] / 60 for p in s.get("ctx", {}).get("route", {}).get((t.route, t.dir), ()) if p[2] != a["trip"]]
        if not rest:
            return f"No other {a['route']} that way is on GPS, so we can't tell whether the whole line is late."
        m, one = whole(statistics.median(rest)), len(rest) == 1
        others = f"The {'only other' if one else 'other'} {a['route']}{'' if one else ' buses'} that way {'is' if one else 'are'}"
        if m < 3:
            return f"{others} about on time, so it is only this bus."
        return f"{others} about {m} min late" + (" too, so it is the whole line, not only this bus." if m >= late / 2 else ", so it is mostly this bus.")

    def _tell(self, a: dict, si: int, now: float, s: dict, first="The next", short=False) -> str:
        """One bus in a sentence or two. short: the slower one of two, where a second "be at the stop by" would only be mixed up with the first."""
        b = self._bus(a, si, now)
        who, m = f"{a['route']} toward {b['toward']}", b["minutes"]
        away = "now" if m == 0 else f"in about {m} min"
        if live(a, now):
            d = a["delay_min"] or 0
            how = f"{d} min late" if d >= 2 else f"{-d} min early" if d <= -2 else "on time"
            if short:
                return f"{first} {who} is coming {away}, at {b['time']}, running {how}."
            where = b["why"] if a["waiting"] else f"We can see it on GPS, running {how}."
            return " ".join(x for x in (f"{first} {who} is coming {away}, at {b['time']}.", where, self._others(a, s), f"Be at {b['stop']} {'now' if b['be_at_stop_by'] == 'now' else 'by ' + b['be_at_stop_by']}.") if x)
        if b["coming"] == "expected":
            return f"{first} {who} is scheduled for {b['time']}, {away}, at {b['stop']}. It hasn't left yet, so there is no live position."
        if b["coming"] == "maybe not":
            return f"{first} {who}, scheduled for {b['time']} at {b['stop']}, might not come. {b['why']}"
        if a["status"] == "late_start":
            return f"{first} {who} is starting late. Metro expects it {away}, at {b['time']}, at {b['stop']}."
        return f"We can't tell whether the {b['time']} {who} is coming to {b['stop']}. {b['why']}"

    def _when(self, said: str, now: float) -> float | None:
        """"26 min" or "7:10 PM" as a moment, the closest one to now."""
        if m := re.search(r"(\d{1,2}):(\d{2})\s*([ap])?", said.lower()):
            day = dt.datetime.fromtimestamp(now, self.site.nc.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
            hours = [int(m[1]) % 12 + 12 * (m[3] == "p")] if m[3] else [int(m[1]) % 24, (int(m[1]) + 12) % 24]
            return min(((day + dt.timedelta(days=k, hours=h, minutes=int(m[2]))).timestamp() for h in hours for k in (0, 1)), key=lambda t: abs(t - now))
        return now + 60 * int(m[0]) if (m := re.search(r"\d{1,3}", said)) else None

    def next_bus(self, stop: str, route: str | None = None, toward: str | None = None, due_said: str | None = None) -> dict:
        N, site, told = self.names, self.site, []
        if due_said and ANOTHER_DAY.search(due_said):
            raise Nothing(NOT_YET.format("whether a bus will really come, or how late,", due_said), hint="timetable has the scheduled times of another day.")
        if route and not re.fullmatch(r"(any|all|every|each)( bus(es)?| route| of them)?", route.lower()):
            routes, told = self._routes(route, stop)
            stop, toward = self._where(routes, stop, toward)
            boards = self._boards(routes, stop, toward, told)
        else:
            routes, boards = [], [(None, None, self._stops(self._where([], stop, toward)[0]), True)]
        s, on = self._snapshot()
        now, groups, plan, beside = site.time.time(), {}, {}, {(r, d) for r, d, _, named in boards if not named}
        for r, d, ix, _ in boards:
            seen = set()
            for si in ix[:3] if r else ix:
                got = site.arrivals_at(s, si, 120 if r else 60, r)
                for a in got["arrivals"]:
                    way = site.PACK.trip(a["trip"]).dir
                    if a["trip"] in seen or due(a) < now - 45 or (r and len(N.routes[r]) == 2 and way != d):
                        continue
                    seen.add(a["trip"])
                    groups.setdefault((a["route"], way), []).append((a, si))
                for x in got.get("scheduled", ()):
                    if x["dir"] == d or len(N.routes[r]) != 2:
                        plan.setdefault((r, d), (x, si))
        told += self._old(s, now) if on else ["Metro's live feed is down right now, so nobody can say where the buses are or whether one is really coming. This is only the timetable."]
        ahead, buses = [], []  # ahead: one entry a direction, (when the bus to count on comes, its route and direction, buses not to wait for, buses to count on, one of another branch that is sooner)
        for k, rows in groups.items():
            rows.sort(key=lambda x: due(x[0]))
            sooner, fit = None, [sign_fits(a["headsign"], toward) for a, _ in rows]
            if len(set(fit)) > 1:
                mine = [x for x, f in zip(rows, fit) if f == max(fit)]
                sooner = next((x for x in rows if x not in mine and not dead(x[0]) and due(x[0]) < due(mine[0][0]) - 60), None)
                rows = mine
            i = next((i for i, (a, _) in enumerate(rows) if not dead(a)), len(rows))
            ahead.append((due(rows[i][0]) if i < len(rows) else math.inf, k, rows[:i], rows[i:], sooner))
        ahead.sort(key=lambda x: x[0])
        if not route:
            return {"now": self.clock(now)} | self._board(ahead, boards[0][2], now, told)
        good, asked = [x for x in ahead if x[3]], None
        if due_said and (t := self._when(due_said, now)) is not None:
            off = lambda x: min(abs(v - t) for v in (x[0]["official"], due(x[0])))
            asked = min((x for _, _, skip, rest, _ in ahead for x in (*skip, *rest)), key=off, default=None)
            if asked and off(asked) > max(240, .25 * (t - now)):
                asked = None
        if asked:  # first the very bus the rider asked about
            a, si = asked
            b = self._bus(a, si, now)
            told.append(self._tell(a, si, now, s, "Yes, the" if live(a, now) else "The") if not dead(a) else f"The {a['route']} toward {b['toward']} due in {b['minutes']} min, at {b['time']}, is {'canceled' if a['status'] == 'canceled' else 'probably not coming'}. {b['why']}")
            if dead(a) and good:
                told.append(self._tell(*good[0][3][0], now, s, "The next one you can count on: the"))
                b2 = self._bus(*good[0][3][0], now)
                return {"now": self.clock(now), "answer": " ".join(told), "buses": [b, b2], "link": self.link(a["route"], si)}
            if not dead(a):
                return {"now": self.clock(now), "answer": " ".join(told), "buses": [b], "link": self.link(a["route"], si)}
        if len(routes) > 1 and good:
            other = next((x for x in good if x[1][0] != good[0][1][0]), None)
            told.append(f"The {good[0][1][0]} comes first." if other is None or other[0] - good[0][0] >= 60 else f"The {good[0][1][0]} and the {other[1][0]} come at about the same time.")
        for _, (r, d), skip, rest, sooner in ahead:
            for a, si in skip:
                b = self._bus(a, si, now)
                told.append(f"The {b['time']} {r} toward {b['toward']} " + ("is canceled." if a["status"] == "canceled" else f"is probably not coming. {b['why']}"))
                buses.append(b)
            if rest:
                told.append(self._tell(*rest[0], now, s, "After it, the" if skip else "The next", len(routes) > 1 and rest is not good[0][3]))
                buses += [self._bus(a, si, now) for a, si in rest[:2]]
                if (r, d) in beside:
                    told.append(f"It stops at {N.name[rest[0][1]]}, a short walk from there.")
                for a, si in [x for x in rest[1:5] if dead(x[0])][:2]:  # one further on that an app may still be promising
                    b = self._bus(a, si, now)
                    told.append(f"The one due in {b['minutes']} min, at {b['time']}, " + ("is canceled." if a["status"] == "canceled" else f"is probably not coming. {b['why']}"))
                    buses += [b] * (b not in buses)
            if sooner:
                b = self._bus(*sooner, now)
                told.append(f"A {r} signed \"{b['toward']}\" comes sooner, at {b['time']}; check that it goes where you need.")
                buses.append(b)
        for (r, d), (x, si) in plan.items():
            if any(k[0] == r and (len(routes) > 1 or k == (r, d) or len(N.routes[r]) != 2) for _, k, *_ in good):
                continue
            t, to = self.clock(x["time"], now), clean(x["headsign"])
            told.append(f"No {r} toward {to} is on its way to {N.name[si]} right now. The next one on the timetable is at {t}." if on else f"The next {r} toward {to} is scheduled at {N.name[si]} for {t}.")
            buses.append({"route": r, "toward": to, "stop": N.name[si], "coming": "not sure", "time": t, "not_live": "timetable"})
        r, _, ix, _ = boards[0]
        if not buses:
            told.append(f"No {listed(routes)} is scheduled at {N.name[ix[0]]} in the next few days.")
        return {"now": self.clock(now), "answer": " ".join(told), "buses": buses, "link": self.link(r if len(routes) == 1 else None, ix[0])}

    def _board(self, ahead: list, here: list[int], now: float, told: list[str]) -> dict:
        """Every bus at one stop, the next of each line."""
        N, buses, line, off = self.names, [], [], []
        for _, (r, _), skip, rest, _ in ahead:
            off += [self._bus(a, si, now) for a, si in skip]
            if rest:
                a, si = rest[0]
                b = self._bus(a, si, now)
                buses.append(b)
                line.append(f"{r} toward {b['toward']} " + ("now" if live(a, now) and not b["minutes"] else f"in {b['minutes']} min" if live(a, now) else f"at {b['time']} ({'timetable' if b['coming'] == 'expected' else 'not sure it is coming'})"))
        name = N.name[here[0]]
        told.append(f"Next at {name}: {'; '.join(line[:8])}." if line else f"No bus is due at {name} in the next hour.")
        if off:
            told.append(f"Probably not coming: {'; '.join(b['route'] + ' at ' + b['time'] for b in off[:4])}.")
        return {"answer": " ".join(told), "buses": buses[:8] + off[:4], "lines_here": sorted({x for i in here for x in N.serves[i]}, key=lambda x: (len(x), x)), "link": self.link(stop=here[0])}

    # ------------------------------------------------------------ line_status
    def line_status(self, route: str | None = None, late_minutes: int = LATE_MIN, when: str | None = None, toward: str | None = None) -> dict:
        routes, told = self._routes(route) if route else ([], [])
        if when and ANOTHER_DAY.search(when):
            raise Nothing(NOT_YET.format(f"how late {'the ' + listed(routes) if routes else 'the buses'} will be", when))
        s, on = self._snapshot()
        now = self.site.time.time()
        if not on:
            raise Nothing("Metro's live feed is down right now, so nobody can say where the buses are, how late they are or which are missing. Try again in a few minutes.")
        way = self.names.toward(routes[0], toward) if toward and len(routes) == 1 else None
        way = way[0] if way and len(way) == 1 and len(self.names.routes[routes[0]]) > 1 else None  # None: not asked, not clear, or there is only one
        mine = [t for t in s["trips"] if (not routes or t["route"] in routes) and (way is None or (t["sched"] is not None and t["sched"].dir == way))]
        run = [t for t in mine if t["status"] == "tracked" and (t["delay_s"] or 0) < 3 * 3600]
        late = sorted((t for t in run if (t["delay_s"] or 0) >= late_minutes * 60), key=lambda t: -t["delay_s"])
        gone, off = ([t for t in mine if t["status"] == k] for k in ("likely_ghost", "canceled"))
        to = "" if way is None else " toward " + clean(self.names.routes[routes[0]][way][0])
        who, many = f"the {listed(routes)}{to}" if routes else "the whole network", lambda n, w="bus", ws="buses": f"{n} {w if n == 1 else ws}"
        quiet = routes and all(not self.site.NOSHOW.tracked(i) for i in self.site.PACK.meta["routes"] if self.site.ROUTE_NAME[i] in routes)
        blind = quiet and not run and not gone  # nothing seen on a line that hides: no reason to say that no bus is missing
        ghosts = f"{many(len(gone), 'ghost bus', 'ghost buses')}: " + "; ".join(f"the {self.clock(t['sched_start'], now)}{'' if routes else ' ' + t['route']} toward {clean(t['headsign'])}" for t in gone[:5]) + (
            f"; and {len(gone) - 5} more" if len(gone) > 5 else "") + f" probably {'has' if len(gone) == 1 else 'have'} no bus" if gone else "no ghost buses"
        told.append(f"Right now {who} has {many(len(run))} on GPS{'' if blind else ' and ' + ghosts}.")  # the ghosts come first: said last, a small model took the late buses for them
        worst = max(run, key=lambda t: t["delay_s"] or 0, default=None)
        top = whole((worst["delay_s"] or 0) / 60) if run else 0
        if run:
            ways: dict = {}
            for t in run:
                ways.setdefault(t["sched"].dir if t["sched"] is not None else None, []).append(t)
            each = "" if len(routes) != 1 or not late or len(ways) < 2 else ": " + ", ".join(  # late one way says nothing about the other
                f"{sum(t in late for t in l) or 'none'} of {len(l)} toward {clean(statistics.mode(t['headsign'] for t in l))}" for l in sorted(ways.values(), key=len, reverse=True))
            them = f" of the {len(run)} buses on GPS" if len(run) > 1 else ""
            told.append((f"{len(late)}{them} {'is' if len(late) == 1 else 'are'} {late_minutes} or more minutes late{each}." if late else f"None{them} is {late_minutes} or more minutes late.")
                        + (f" The latest is {'almost ' if not late and top >= late_minutes else ''}{top} min late, toward {clean(worst['headsign'])}{'' if routes else ' on the ' + worst['route']}." if top >= 1 else ""))
            if late and len(routes) == len(ways) == 1 < len(run):  # is it the whole line? As next_bus says it
                m = whole(statistics.median((t["delay_s"] or 0) / 60 for t in run if t is not worst))
                told.append(("The others are about on time, so it is only that bus." if len(late) == 1 else "Most of the others are about on time, so it is not the whole line.") if m < 3
                            else f"The others are about {m} min late" + (" too, so it is the whole line." if m >= top / 2 else ", so it is mostly that bus."))
        elif quiet:
            told.append("This line usually runs without sharing its location, so I can't see how it is doing or whether a bus is missing. Go by the timetable.")
        if off:
            told.append(f"Metro canceled {many(len(off), 'trip', 'trips')}.")
        told += self._old(s, now)
        return {"now": self.clock(now), "answer": " ".join(told), "buses_on_gps": len(run), "late_buses": len(late), "late_means_minutes": late_minutes, "latest_minutes_late": max(0, top), "latest_buses": [{"route": t["route"], "toward": clean(t["headsign"]), "minutes_late": whole(t["delay_s"] / 60)} for t in late[:3]],
                "trips_without_a_bus": len(gone), "canceled_trips": len(off), "link": self.link(routes[0]) if len(routes) == 1 else f"{SITE}/?view=ghosts"}

    # ------------------------------------------------------------ timetable
    def _days(self, said: str, now: float) -> list[tuple[str, str]]:
        """[('20261231', 'on Thursday, December 31')]: the service days meant. In the small hours "today" is two: the night still running, and the day ahead."""
        here = dt.datetime.fromtimestamp(now, self.site.nc.TZ)
        today, w, week = here.date(), said.lower(), ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        named = next((i for i, n in enumerate(week) if n in w or w == n[:3]), None)
        if w in ("today", "tonight", "now", "this evening", "this morning"):
            return [((today - dt.timedelta(days=1)).strftime("%Y%m%d"), "tonight")] * (here.hour < NIGHT_H) + [(today.strftime("%Y%m%d"), "today")]
        d = today + dt.timedelta(days=1) if w.startswith("tomorrow") else today + dt.timedelta(days=(named - today.weekday()) % 7 or 7 * ("next" in w)) if named is not None else None
        for form in ("%Y-%m-%d", "%Y%m%d", "%B %d", "%b %d", "%m/%d"):
            if d is None:
                try:
                    d = dt.datetime.strptime(w if "%Y" in form else f"{today.year} {w}", form if "%Y" in form else "%Y " + form).date()
                except ValueError:
                    continue
                if "%Y" not in form and d < today:
                    d = d.replace(year=d.year + 1)
        if d is None:
            raise Unclear('day is "today", "tomorrow", a weekday such as "Saturday", or a date such as 2026-12-31.')
        last = dt.datetime.strptime(self.site.PACK.last_day(), "%Y%m%d").date()
        if not today <= d <= last:
            raise Nothing(f"I have Metro's timetable from today until {last:%B} {last.day}, {last.year}, not for {d:%B} {d.day}, {d.year}.")
        return [(d.strftime("%Y%m%d"), "today" if d == today else f"on {d:%A, %B} {d.day}")]

    def timetable(self, stop: str, route: str, toward: str | None = None, day: str = "today") -> dict:
        N, site, now = self.names, self.site, self.site.time.time()
        routes, told = self._routes(route, stop)
        days, rows = self._days(day, now), []
        stop, toward = self._where(routes, stop, toward)
        boards = self._boards(routes, stop, toward, told)
        for r, d, ix, _ in boards:
            for when, name in days:
                for si in ix[:3]:
                    l = [(t, h) for t, trip, _, h in site.departures(si, site.route_ids(r), when) if len(N.routes[r]) != 2 or site.PACK.trip(trip).dir == d]
                    if l:
                        break
                else:
                    continue
                first, last, to = l[0][0], l[-1][0], clean(N.routes[r][d][0])
                after = " (after midnight)" if last >= site.nc.origin(when) + 86400 and name != "tonight" else ""
                told.append(f"{r} toward {to} at {N.name[si]}, {name}: " + (f"the last bus is at {self.clock(last)}." if name == "tonight" else f"the first bus is at {self.clock(first)} and the last one at {self.clock(last)}{after}."))
                rows.append({"route": r, "toward": to, "stop": N.name[si], "day": name, **({} if name == "tonight" else {"first_bus": self.clock(first)}), "last_bus": self.clock(last),
                             "buses_that_day": len(l), "next_scheduled": [self.clock(t) for t, _ in l if t > now][:6] if name in ("today", "tonight") else []})
        r, _, ix, _ = boards[0]
        if not rows:
            raise Nothing(f"The {listed(routes)} does not run at {N.name[ix[0]]} {days[-1][1]}.", link=self.link(r, ix[0]))
        return {"now": self.clock(now), "answer": " ".join(told) + " These are timetable times, not live ones.", "timetable": rows, "link": self.link(r, ix[0])}
