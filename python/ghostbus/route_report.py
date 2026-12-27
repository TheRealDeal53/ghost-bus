"""Accuracy for every route: how far off are the official feed and Ghost Bus, about 10 minutes ahead?

Same test as the headline number (nowcast_train.py): 2026-12-14, a day the model never saw (it is trained on Dec 1-2).
A route is listed when at least MIN_TRIPS different buses of it were scored; the interval resamples whole trips, because
predictions for one bus are not independent. A route's interval that includes 0 means: no proven difference on this route.

  python -m ghostbus.route_report      -> data/eval/route_metrics.json   (needs `alerts_eval --early` once for the model)
"""
from __future__ import annotations

import json

import numpy as np

from . import DATA
from .alerts_eval import EARLY
from .nowcast_train import boot, load, load_model, resolvable, run_model
from .schedpack import Pack

DAY, MIN_TRIPS = "20261214", 15
OUT = DATA / "eval" / "route_metrics.json"


def main():
    d = resolvable(load(DAY))
    m = (d["h"] >= 9) & (d["h"] < 11)
    d = {k: v[m] for k, v in d.items()}
    c, lo, hi = run_model(load_model(EARLY), d["X"], d["h"])
    y, e0, e1 = d["y"], np.abs(d["y"]), np.abs(d["y"] - c)
    meta = Pack(DATA / "models" / "schedpack.npz").meta
    name = dict(zip(meta["routes"], meta["route_names"]))
    late = (d["agency"] - d["sched"]) / 60
    rows, few = [], 0
    for r in np.unique(d["route"]):
        i = d["route"] == r
        b = boot(d["trip"][i], e0[i], e1[i])
        if b["trips"] < MIN_TRIPS:
            few += 1
            continue
        rows.append({"route": name.get(str(r), str(r)), "trips": b["trips"], "official": round(b["official_mae_min"], 2), "ours": round(b["ours_mae_min"], 2),
                     "better_pct": b["improvement_pct"], "ci": b["improvement_ci"], "in_range_pct": round(100 * float(((y >= lo) & (y <= hi))[i].mean()), 1),
                     "typical_delay": round(float(np.median(late[i])), 1), "late5_pct": round(100 * float((late[i] >= 5).mean()), 1)})
    rows.sort(key=lambda x: -x["trips"])
    out = {"test_day": DAY, "minutes_ahead": "9-11", "min_trips": MIN_TRIPS, "all": boot(d["trip"], e0, e1), "routes_listed": len(rows), "routes_with_too_few_trips": few,
           "better": sum(x["ci"][0] > 0 for x in rows), "worse": sum(x["ci"][1] < 0 for x in rows), "routes": rows}
    OUT.write_text(json.dumps(out, indent=1))
    print({k: v for k, v in out.items() if k != "routes"})
    for x in rows[:6] + sorted(rows, key=lambda x: x["better_pct"])[:6]:
        print(x)


if __name__ == "__main__":
    main()
