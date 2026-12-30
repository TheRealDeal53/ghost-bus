"""Did the bus come? What riders at the stop told us, against what the site had said and what GPS showed. Standard library only.

GPS cannot settle whether a silent bus came; someone standing there can. Reports are anonymous, so a trip gets one verdict
however many reports it has: what most of them say, and none at all when they are split."""
from collections import defaultdict

SAID_NO = ("likely_ghost", "canceled")
SAID_YES = ("tracked",)


def share(k: int, n: int) -> dict:
    """k of n, with the 95% Wilson interval."""
    if not n:
        return {"right": 0, "of": 0}
    p, z = k / n, 1.96
    mid, half = (p + z * z / 2 / n) / (1 + z * z / n), z / (1 + z * z / n) * (p * (1 - p) / n + z * z / 4 / n / n) ** .5
    return {"right": k, "of": n, "pct": round(100 * p, 1), "ci": [round(100 * max(0, mid - half), 1), round(100 * min(1, mid + half), 1)]}


def merge(old: list[dict], new: list[dict]) -> list[dict]:
    return sorted({r["id"]: r for r in old + new}.values(), key=lambda r: r["at"])


def score(reports: list[dict]) -> dict:
    trips = defaultdict(list)
    for r in reports:
        trips[(r["trip"], r["day"])].append(r)
    known = []
    for rs in trips.values():
        yes = sum(r["came"] for r in rs)
        if 2 * yes != len(rs):
            known.append({"came": 2 * yes > len(rs), "said": rs[0]["said"], "gps": any(r["gps_today"] for r in rs)})
    pick = lambda f: [x for x in known if f(x)]
    no, yes, dark = pick(lambda x: x["said"] in SAID_NO), pick(lambda x: x["said"] in SAID_YES), pick(lambda x: not x["gps"])
    return {"reports": len(reports), "trips": len(known), "split": len(trips) - len(known),
            "we_said_no": share(sum(not x["came"] for x in no), len(no)),          # how often "probably not coming" was true for the people waiting
            "we_said_yes": share(sum(x["came"] for x in yes), len(yes)),
            "never_on_gps_and_did_not_come": share(sum(not x["came"] for x in dark), len(dark))}  # how far "no GPS" can be trusted to mean "no bus"
