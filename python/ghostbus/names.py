"""Which bus and which stop does someone mean? "The 7 at 3rd and Pike, toward Rainier Beach" -> the agency's own route, stops and direction.

The page's search box does the same on the device (deploy/vercel/public/search.js). The words, the places and the way a match is
scored must stay the same in both: python/tests/test_helper.py asks them the same questions and compares the answers.
"""
from __future__ import annotations

import math
import re

SAME = dict(x.split(":") for x in (
    "street:st avenue:ave av:ave road:rd boulevard:blvd drive:dr place:pl highway:hwy parkway:pkwy court:ct lane:ln square:sq north:n south:s east:e west:w "
    "northeast:ne northwest:nw southeast:se southwest:sw first:1st second:2nd third:3rd fourth:4th fifth:5th sixth:6th seventh:7th eighth:8th ninth:9th tenth:10th "
    "saint:st mount:mt international:intl center:ctr centre:ctr station:sta stn:sta university:univ").split())
SKIP = {"and", "at", "the", "near", "stop"}
FILLER = {"corner", "of", "intersection", "by", "on", "in", "from", "seattle", "wa", "washington", "bus", "stops", "area", "between"}  # words an assistant adds that no sign carries

# Names people use that the agency does not print on its stops: (name, other names, latitude, longitude, reach in metres).
PLACES = [
    ("UW Seattle campus", "uw|u dub|udub|university of washington|uw seattle|uw campus|red square|suzzallo|odegaard|kane hall|the hub|husky union building|drumheller fountain", 47.6556, -122.3085, 650),
    ("UW Station and Husky Stadium", "uw station|university of washington station|uw link|uw light rail|husky stadium|alaska airlines arena|hec ed", 47.6498, -122.3038, 380),
    ("UW Medical Center", "uw medical center|uwmc|uw hospital|uw health sciences|magnuson health sciences", 47.6499, -122.3079, 380),
    ("UW computer science (Allen and Gates centers)", "allen center|gates center|bill and melinda gates center|paul allen center|cse building|uw cse|uw engineering", 47.6532, -122.3055, 380),
    ("UW west campus dorms", "west campus|uw west campus|lander hall|alder hall|maple hall|terry hall|poplar hall|elm hall|local point", 47.6556, -122.3150, 380),
    ("UW north campus dorms", "north campus|uw north campus|mccarty hall|hansee hall|denny field|willow hall|oak hall|madrona hall|burke museum", 47.6602, -122.3065, 480),
    ("UW IMA gym", "ima|uw ima|intramural activities", 47.6536, -122.3012, 420),
    ("The Ave", "the ave|university way|u district ave", 47.6605, -122.3131, 380),
    ("U District Station", "u district station|u district link|udistrict|u district|university district", 47.6605, -122.3143, 380),
    ("University Village", "u village|uvillage|u vil|university village", 47.6627, -122.2985, 480),
    ("Seattle Children's Hospital", "childrens hospital|seattle childrens", 47.6627, -122.2817, 420),
    ("UW Bothell and Cascadia College", "uw bothell|uwb|cascadia college", 47.7600, -122.1911, 520),
    ("Seattle University", "seattle u|seattle university|seattleu", 47.6101, -122.3180, 420),
    ("Seattle Pacific University", "spu|seattle pacific university", 47.6500, -122.3617, 420),
    ("Seattle Central College", "seattle central|seattle central college", 47.6163, -122.3215, 320),
    ("Westlake Station", "westlake|westlake station|westlake center|pacific place", 47.6114, -122.3372, 260),
    ("Pike Place Market", "pike place|pike place market|the market", 47.6093, -122.3416, 330),
    ("Seattle Center and Space Needle", "space needle|seattle center|climate pledge|climate pledge arena|mopop", 47.6205, -122.3510, 480),
    ("Capitol Hill Station", "capitol hill station|cap hill|capitol hill link|cal anderson", 47.6191, -122.3203, 330),
    ("Lumen Field and T-Mobile Park", "lumen field|t mobile park|the stadiums|seahawks|mariners", 47.5937, -122.3305, 520),
    ("King Street Station and Chinatown", "king street station|international district station|chinatown station|amtrak|id station", 47.5984, -122.3290, 330),
    ("Sea-Tac Airport", "airport|seatac|sea tac|seatac airport", 47.4446, -122.2968, 750),
    ("Amazon Spheres", "amazon|the spheres|amazon hq|denny triangle", 47.6157, -122.3394, 330),
    ("Harborview Medical Center", "harborview|harborview medical center", 47.6040, -122.3235, 330)]
COMPASS = {k: v for word, v in (("north", (0, 1)), ("south", (0, -1)), ("east", (1, 0)), ("west", (-1, 0))) for k in (word[0], word[0] + "b", word + "bound")} | {"ne": (1, 1), "nw": (-1, 1), "se": (1, -1), "sw": (-1, -1)}
NEAR_M = 400        # the other direction often stops a block away, under another name
ONE_PLACE_M = 250   # stops of one name this close together are one place: two sides of a street, bays of a station


def tokens(text: str) -> list[str]:
    return [SAME.get(w, w) for w in re.split(r"[^a-z0-9]+", re.sub(r"['’.]", "", text.lower())) if w and w not in SKIP]


def near1(a: str, b: str) -> bool:
    """At most one letter wrong, missing or extra."""
    if abs(len(a) - len(b)) > 1:
        return False
    i, x, y = 0, len(a), len(b)
    while i < x and i < y and a[i] == b[i]:
        i += 1
    while x > i and y > i and a[x - 1] == b[y - 1]:
        x, y = x - 1, y - 1
    return x - i <= 1 and y - i <= 1


NO = 1000  # no match


def cost(t: str, w: str) -> int:
    """How badly the typed word t fits the word w of a name."""
    if w == t:
        return 0
    if t.isdigit() and re.sub(r"(st|nd|rd|th)$", "", w) == t:
        return 2
    if w.startswith(t):
        return 10
    return 30 if len(t) > 4 and re.fullmatch("[a-z]+", t) and (near1(t, w) or near1(t, w[:len(t)])) else NO


def misfit(q: list[str], words: list[str], cost=cost) -> int:
    """How badly the typed words fit a name: below 0 is the whole name, NO is no match. Every typed word must match."""
    if q == words:
        return -5
    total, prev = 0, -1
    for t in q:
        best, at = NO, -1
        for i, w in enumerate(words):
            c = cost(t, w)
            if c < best or (c == best and at <= prev < i):
                best, at = c, i
        if best == NO:
            return NO
        total += best + (5 if at < prev else 0)
        prev = at
    return total


def place(text: str):
    """A well-known place by any of its names, or None."""
    k = " ".join(tokens(text))
    if len(k) < 2:
        return None
    return next((p for p in PLACES if k in _KEYS[p[0]]), None) or (next((p for p in PLACES if any(x.startswith(k) for x in _KEYS[p[0]])), None) if len(k) > 3 else None)


_KEYS = {p[0]: [" ".join(tokens(x)) for x in (*p[1].split("|"), p[0])] for p in PLACES}
says_place = lambda text, name: bool(p := place(name)) and any(f" {k} " in f" {' '.join(tokens(text))} " for k in _KEYS[p[0]])  # "is the 44 at u dub late" says "University of Washington"
route_key = lambda t: re.sub(r"^([a-h])line$", r"\1", re.sub(r"[^a-z0-9]+", "", re.sub(r"\b(bus|route|rapidride|rapid ride|metro|line|the)\b", " ", t.lower())))


def heading(text: str | None) -> list[str]:
    """"to downtown", "heading toward Ballard" -> the words that say where."""
    return [t for t in tokens(re.sub(r"\b(towards?|to|heading|going|direction|bound)\b", " ", (text or "").lower())) if t not in FILLER or t == "seattle"]


def sign_fits(sign: str, text: str | None) -> float:
    """How much of "downtown" or "UW" is on a bus's sign, 0 to 1. A place counts under any of its names."""
    on, p = tokens(sign), place(text or "")
    return max((sum(any(cost(t, w) < 20 for w in on) for t in q) / len(q) for q in [heading(text), *([k.split() for k in _KEYS[p[0]]] if p else [])] if q), default=0)


class Names:
    """The routes and stops of one schedule. pack: schedpack.Pack."""

    def __init__(self, pack):
        self.pack, self.name, self.busy = pack, pack.meta["stop_names"], pack.busy()
        self.routes = pack.directions()  # {route: [(where it goes, [stop, ...] in order)]}
        self.serves: dict[int, list[str]] = {}
        for r, ways in self.routes.items():
            for i in {i for _, ix in ways for i in ix}:
                self.serves.setdefault(int(i), []).append(r)
        self.words = {i: tokens(self.name[i]) for i in self.serves}
        self.keys = {route_key(r): r for r in self.routes}

    def route(self, text: str) -> str | None:
        """'the 7', 'RapidRide E', '7 toward downtown' -> the route's own name."""
        w = text.split()
        return next((r for n in range(len(w), 0, -1) if (r := self.keys.get(route_key(" ".join(w[:n]))))), None)

    def routes_in(self, text: str, stop: str | None = None) -> tuple[list[str], list[str]]:
        """(routes named in '7 or 14', the parts that are no route). "The streetcar" is two: the one at that stop, if it says."""
        if whole := self.keys.get(route_key(text)):
            return [whole], []
        got = [(p, [r] if (r := self.route(p)) else self._called(p, stop)) for p in re.split(r"\s*(?:,|/|&|\bor\b|\band\b|\bvs\b)\s*", text, flags=re.I) if p.strip()]
        return list(dict.fromkeys(r for _, l in got for r in l)), [p for p, l in got if not l]

    def _called(self, text: str, stop: str | None) -> list[str]:
        """Routes with a name instead of a number, by a part of it."""
        q = [t for t in tokens(text) if len(t) > 3]
        l = [r for r in self.routes if q and not re.search(r"\d|^[A-H] Line$", r) and all(any(w.startswith(t) for w in tokens(r)) for t in q)]
        return [r for r in l if self.stops_of(r, stop)] or l if stop and len(l) > 1 else l

    def metres(self, i: int, lat: float, lon: float) -> int:
        return math.floor(111132 * math.hypot(self.pack.stop_lat[i] - lat, (self.pack.stop_lon[i] - lon) * math.cos(math.radians(lat))) + .5)

    def _rank(self, text: str, among) -> list[tuple[int, int]]:
        """[(misfit, stop)], best first; of equally good ones the busier stop."""
        num = re.sub(r"^\s*(stop)?\s*#?\s*", "", text, flags=re.I).strip()
        by_id = self.pack.stop_index.get(num)
        q = tokens(text)
        known: dict[tuple[str, str], int] = {}  # thousands of stops share a few hundred words

        def once(t, w):
            c = known.get((t, w))
            if c is None:
                c = known[t, w] = cost(t, w)
            return c
        out = [(-10 if i == by_id else misfit(q, self.words[i], once) if q else NO, i) for i in among]
        return sorted((x for x in out if x[0] < NO), key=lambda x: (x[0], -self.busy[x[1]]))

    def toward(self, route: str, text: str | None, at: dict | None = None) -> list[int] | None:
        """Which of a route's directions "downtown", "northbound" or a place further along means; None when that is not clear.
        at: where the rider gets on, from stops_of."""
        ways, p, q = self.routes[route], self.pack, heading(text)
        if not q or len(ways) < 2:
            return list(range(len(ways)))
        if len(q) == 1 and q[0] in COMPASS:
            x, y = COMPASS[q[0]]
            run = [(p.stop_lon[ix[-1]] - p.stop_lon[ix[0]]) * .67 * x + (p.stop_lat[ix[-1]] - p.stop_lat[ix[0]]) * y for _, ix in ways]
            return [int(run[1] > run[0])] if run[0] * run[1] < 0 else None
        fit = [sign_fits(head, text) for head, _ in ways]
        if max(fit):
            return [d for d, f in enumerate(fit) if f == max(fit)]
        there = self.stops_of(route, " ".join(q)) if at else {}
        return [d for d, (_, ix) in enumerate(ways) if d in there and d in at and ix.index(there[d][0][0]) > ix.index(at[d][0][0])] or None

    def _nearby(self, text: str, among, most: int) -> list[int]:
        p = place(text)
        near = sorted((d, i) for i in among if (d := self.metres(i, p[2], p[3])) <= p[4]) if p else []
        return [i for _, i in near[:most]]

    def stops_of(self, route: str, text: str) -> dict[int, tuple[list[int], bool]]:
        """{direction: (its stops that the words mean, best first; were they named)}. A direction without such a stop gets its closest one, a block over."""
        ways, p = self.routes[route], self.pack
        for said in (text, " ".join(t for t in re.split(r"\s+", text) if t.lower().strip(",.") not in FILLER)):
            near = {d: (l, True) for d, (_, ix) in enumerate(ways) if (l := self._nearby(said, ix, 3))}
            if near:
                return near
            hits = {d: r for d, (_, ix) in enumerate(ways) if (r := self._rank(said, ix))}
            if not hits:
                continue
            best, first = min((r[0][0], -self.busy[r[0][1]], r[0][1]) for r in hits.values())[::2]
            named = {d: ([i for c, i in h if c <= h[0][0] + 5], True) for d, h in hits.items() if h[0][0] <= best + 5 or self.metres(h[0][1], p.stop_lat[first], p.stop_lon[first]) < NEAR_M}
            return self.beside(route, first) | named
        return {}

    def beside(self, route: str, i: int) -> dict[int, tuple[list[int], bool]]:
        """{direction: ([the route's stop closest to stop i], not named)}, no further than a rider would walk."""
        gap = lambda j: self.metres(j, self.pack.stop_lat[i], self.pack.stop_lon[i])
        return {d: ([n], False) for d, (_, ix) in enumerate(self.routes[route]) if gap(n := min(ix, key=gap)) < NEAR_M}

    def stops(self, text: str) -> list[int]:
        """The stops one name means: both sides of the street, every bay of a station. Where a name exists twice, the busier place."""
        every = list(self.serves)
        for said in (text, " ".join(t for t in re.split(r"\s+", text) if t.lower().strip(",.") not in FILLER)):
            near = self._nearby(said, every, 8)
            if near:
                return near
            r = self._rank(said, every)
            if r:
                left, groups = [i for c, i in r if c <= r[0][0] + 5][:200], []
                while left:
                    la, lo = self.pack.stop_lat[left[0]], self.pack.stop_lon[left[0]]
                    g = [i for i in left if self.metres(i, la, lo) <= ONE_PLACE_M]
                    left = [i for i in left if i not in g]
                    groups.append(g)
                return max(groups, key=lambda g: sum(self.busy[i] for i in g))[:8]
        return []

    def like(self, text: str, n: int = 3) -> list[str]:
        """Names close to one that was not found, to offer instead: those that share its rarest known word."""
        q = tokens(text)
        have = {t: [i for i, w in self.words.items() if any(cost(t, x) < 20 for x in w)] for t in q}
        have = {t: l for t, l in have.items() if l}
        if not have:
            return []
        l = min(have.values(), key=len)
        l.sort(key=lambda i: -self.busy[i])
        return list(dict.fromkeys(self.name[i] for i in l))[:n]
