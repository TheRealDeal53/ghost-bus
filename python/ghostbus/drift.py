"""Is the live model still as good as it was in its exam, and where is it weakest? Standard library only.

Every 3 hours scripts/monitor.py measures the site's error and the agency's own error on the same buses. The signal is
their ratio, because traffic, weather and the time of day move both while a broken model moves only ours. One check is
noisy, so what counts is the shortfall added up over checks (a one-sided CUSUM): small dips cancel out, a lasting one
does not. EXPECTED, SPREAD and ALARM come from replaying the live check on past days that the scoring model had never
seen (refresh.py --study); data/eval/drift_metrics.json has how fast it notices real faults and how often it cries wolf.
"""
import math

EXPECTED, SPREAD = -0.287, 0.080  # ln(our error / the agency's error) in one check: the average, and how much it varies
SLACK, ALARM = 0.75, 4.0          # in units of SPREAD: a shortfall below SLACK is ignored, and a sum above ALARM is a fault
MIN_TRIPS = 150                   # a night check with fewer buses says too little

DAY_PARTS = [("Night", 20, 6), ("Morning", 6, 10), ("Midday", 10, 15), ("Afternoon", 15, 20)]


def usable(row: dict) -> bool:
    return bool(row.get("official_mae_min") and row.get("ours_mae_min")) and row.get("trips", row.get("scored", 0) / 4) >= MIN_TRIPS


def state(rows: list[dict]) -> dict:
    """What the checks say about the model that is live now. rows: the monitor's history, oldest first."""
    live = rows[-1].get("model") if rows else None
    total, since, used = 0.0, None, 0
    for r in rows:
        if r.get("model") != live or not usable(r):
            continue
        used += 1
        z = (math.log(r["ours_mae_min"] / r["official_mae_min"]) - r.get("expected", EXPECTED)) / SPREAD
        was, total = total, max(0.0, total + z - SLACK)
        since = None if not total else r["t"] if not was else since
    return {"model": live, "checks": used, "shortfall": round(total, 2), "alarm_at": ALARM, "since": since, "drift": total > ALARM}


def part_of_day(hour: int) -> str:
    return next(n for n, a, b in DAY_PARTS if (a <= hour < b if a < b else hour >= a or hour < b))


def where(row: dict) -> dict:
    """The groups one check belongs to."""
    day = row.get("weekday")
    return {"Time of day": part_of_day(row["hour"]) if "hour" in row else None,
            "Day": None if day is None else "Monday to Friday" if day < 5 else "Weekend",
            "Weather": {True: "Rain or snow", False: "Dry"}.get(row.get("wet"))}


def by_condition(rows: list[dict]) -> dict:
    """{kind: {group: accuracy there}} over all checks, weighted by predictions."""
    sums: dict = {}
    for r in rows:
        if not r.get("official_mae_min"):
            continue
        for kind, group in where(r).items():
            if group:
                s = sums.setdefault(kind, {}).setdefault(group, [0, 0, 0.0, 0.0, 0.0])
                for i, v in enumerate((1, r["scored"], r["official_mae_min"] * r["scored"], r["ours_mae_min"] * r["scored"], r["range_coverage_pct"] * r["scored"])):
                    s[i] += v
    return {kind: {g: {"checks": c, "predictions": n, "official_mae_min": round(o / n, 3), "ours_mae_min": round(u / n, 3), "better_pct": round(100 * (1 - u / o), 1), "in_range_pct": round(p / n, 1)}
                   for g, (c, n, o, u, p) in groups.items()} for kind, groups in sums.items()}


def weak_routes(weeks: dict, last: int = 4, least: int = 200) -> list[dict]:
    """Lines where, over the last weeks, the site was no better than the agency. weeks: {"2026-W53": {route: [n, official_s, ours_s, in_range]}}"""
    tot: dict = {}
    for w in sorted(weeks)[-last:]:
        for r, v in weeks[w].items():
            tot[r] = [a + b for a, b in zip(tot.get(r, [0] * 4), v)]
    return sorted(({"route": r, "predictions": n, "official_mae_min": round(o / n / 60, 2), "ours_mae_min": round(u / n / 60, 2)} for r, (n, o, u, _) in tot.items() if n >= least and u >= o),
                  key=lambda x: x["official_mae_min"] - x["ours_mae_min"])
