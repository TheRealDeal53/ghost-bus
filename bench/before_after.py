"""What two changes bought: the code just before each one against today's code, on the same inputs.

site     Requests stopped waiting for a feed refresh (b4eacdc). Both servers get the same open-loop load, 200 requests/s for
         a minute, at the same time, on the live feed. Needs k6 and `python deploy/prepare.py` run once; ~80 s.
riders   The same two servers, taking turns, each keeping 5,000 simulated riders up to date (bench/riders.js); medians of 3 rounds, ~8 min.
engine   Whole blocks answered from their stored sums, grouping by runs of equal keys (fd9842a), picked with a perf profile.
         Both builds load the same 30 M rows, must give the same answers, then take turns. Needs cmake; ~6 min, 3.5 GB of temporary files.

  python bench/before_after.py [site] [riders] [engine]      -> bench/before_after.json
"""
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from ghostbus.db import GhostDB  # noqa: E402

OUT = ROOT / "bench" / "before_after.json"
NEW_SITE = ROOT / "deploy" / "vercel" / "api"
RATE, SECS, ROUNDS, RUNS = 200, 62, 6, 15
RIDERS, ARRIVE, RIDER_SECS, RIDER_ROUNDS = 5000, 30, 40, 3


def checkout(commit: str, paths: list[str], to: Path) -> Path:
    tar = subprocess.run(["git", "archive", commit, *paths], cwd=ROOT, capture_output=True, check=True).stdout
    to.mkdir(parents=True)
    subprocess.run(["tar", "-x", "-C", str(to)], input=tar, check=True)
    return to


def old_site(tmp: Path) -> Path:
    old = checkout("b4eacdc^", ["deploy/vercel", "python/ghostbus", "data/models"], tmp / "site") / "deploy" / "vercel"
    (old / "data").mkdir()
    for f in ("schedpack.npz", "nowcast.npz"):
        shutil.copy(tmp / "site" / "data" / "models" / f, old / "data")
    for f in ("nowcast", "schedpack", "trees"):  # what deploy/prepare.py did then
        shutil.copy(tmp / "site" / "python" / "ghostbus" / f"{f}.py", old / "api" / f"_{f}.py")
    return old / "api"


@contextmanager
def serving(*apps):
    servers = [subprocess.Popen([sys.executable, "-m", "uvicorn", "index:app", "--port", str(p), "--log-level", "error"], cwd=d) for d, p in apps]
    try:
        for _, p in apps:
            for i in range(60):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{p}/api/summary", timeout=20).read()
                    break
                except OSError:
                    time.sleep(.5)
            else:
                raise RuntimeError(f"nothing answers on port {p}")
        yield
    finally:
        for s in servers:
            s.terminate()
            s.wait()


def site(tmp: Path) -> dict:
    apps = {"before": (old_site(tmp), 8791), "after": (NEW_SITE, 8792)}
    with serving(*apps.values()):
        load = {n: subprocess.Popen(["k6", "run", "-q", "-e", f"BASE=http://127.0.0.1:{p}", "-e", f"RATES={RATE}", "-e", f"SECS={SECS}", "-e", f"OUT={tmp / n}.json",
                                     str(ROOT / "bench" / "load.js")], stdout=subprocess.DEVNULL) for n, (_, p) in apps.items()}
        for k in load.values():
            k.wait()
    out = {"requests_per_s": RATE, "seconds": SECS}
    for n in apps:
        m = json.loads((tmp / f"{n}.json").read_text())["metrics"]
        g = lambda k: m.get(f"{k}{{scenario:r{RATE}}}", {}).get("values", {})
        t = g("http_req_duration")
        out[n] = {**{f"p{q}_ms": round(t[f"p({q})"], 1) for q in (50, 95, 99)}, "max_ms": round(t["max"], 1), "requests": g("http_reqs")["count"],
                  "failed": g("http_reqs")["count"] - round(g("checks")["rate"] * g("http_reqs")["count"]), "dropped": g("dropped_iterations").get("count", 0)}
    return out


def riders(tmp: Path) -> dict:
    apps, seen = {"before": (old_site(tmp), 8791), "after": (NEW_SITE, 8792)}, {"before": [], "after": []}
    for _ in range(RIDER_ROUNDS):
        for n, (d, p) in apps.items():
            with serving((d, p)):
                subprocess.run(["k6", "run", "-q", "-e", f"BASE=http://127.0.0.1:{p}", "-e", f"RIDERS={RIDERS}", "-e", f"ARRIVE={ARRIVE}", "-e", f"SECS={RIDER_SECS}", "-e", f"OUT={tmp / n}.json",
                                str(ROOT / "bench" / "riders.js")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            seen[n].append({k: v["values"] for k, v in json.loads((tmp / f"{n}.json").read_text())["metrics"].items()})
    out = {"riders": RIDERS, "arrive_over_s": ARRIVE, "refresh_every_s": 20, "seconds": RIDER_SECS, "rounds": RIDER_ROUNDS,
           "server": "one process, no cache in front, on the machine that also plays the riders"}
    for n, ms in seen.items():
        spread = lambda k: {(f"p{q[2:-1]}" if q != "max" else q) + "_ms": round(statistics.median(m[k][q] for m in ms), 1) for q in ("p(50)", "p(95)", "p(99)", "max")}
        total = lambda k: sum(int(m[k]["count"]) for m in ms)
        out[n] = {"each_request": spread("wait_ms"), "whole_refresh": spread("refresh_ms"), "p95_ms_each_round": [round(m["wait_ms"]["p(95)"], 1) for m in ms],
                  "requests_per_s": round(total("asked") / RIDER_SECS / RIDER_ROUNDS), "requests_in_all": total("asked_in_all"), "failed_in_all": total("failed_in_all")}
    return out


def queries(tmax: int, route: str) -> list[tuple[str, str]]:
    """The seven queries of bench/compare.py, then two that no stored sum can answer."""
    h, d = 3_600_000, 86_400_000
    return [
        ("late positions per route, last 2 h", f"SELECT route, count(*) FROM positions WHERE ts BETWEEN {tmax - 2 * h} AND {tmax} AND delay > 300 GROUP BY route ORDER BY count(*) DESC LIMIT 10"),
        ("one route, last 24 h: avg/max delay", f"SELECT avg(delay), max(delay), count(*) FROM positions WHERE route = '{route}' AND ts BETWEEN {tmax - d} AND {tmax}"),
        ("worst routes by avg delay, all data", "SELECT route, avg(delay) AS d FROM positions GROUP BY route ORDER BY d DESC LIMIT 10"),
        ("buses >= 10 min late, last 15 min", f"SELECT route, vehicle, max(delay) AS d FROM positions WHERE ts >= {tmax - h // 4} AND delay >= 600 GROUP BY route, vehicle ORDER BY d DESC LIMIT 20"),
        ("hourly delay profile, one route, all data", f"SELECT bucket(ts, 1h) AS h, avg(delay) FROM positions WHERE route = '{route}' GROUP BY h ORDER BY h"),
        ("distinct buses per route, last 24 h", f"SELECT route, count_distinct(vehicle) AS n FROM positions WHERE ts BETWEEN {tmax - d} AND {tmax} GROUP BY route ORDER BY n DESC LIMIT 10"),
        ("count late positions, all data", "SELECT count(*) FROM positions WHERE delay > 300"),
        ("avg speed per bus, all data", "SELECT vehicle, avg(speed) AS s FROM positions GROUP BY vehicle ORDER BY s DESC LIMIT 10"),
        ("avg delay per route and hour, all data", "SELECT route, bucket(ts, 1h) AS h, avg(delay) AS d FROM positions GROUP BY route, h ORDER BY d DESC LIMIT 10"),
    ]


def engine(tmp: Path) -> dict:
    checkout("fd9842a^", ["engine"], tmp / "old")
    builds = {}
    for n, src in (("before", tmp / "old" / "engine"), ("after", ROOT / "engine")):
        b = tmp / f"build_{n}"
        subprocess.run(["cmake", "-S", str(src), "-B", str(b), "-DCMAKE_BUILD_TYPE=Release"], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["cmake", "--build", str(b), "-j", "4", "--target", "ghostdb_bench", "ghostdb_cli"], check=True, stdout=subprocess.DEVNULL)
        builds[n] = (b, tmp / f"db_{n}")
    csv = tmp / "positions.csv"
    subprocess.run([sys.executable, str(ROOT / "bench" / "make_dataset.py"), "--out", str(csv)], cwd=ROOT, check=True, env={**os.environ, "PYTHONPATH": str(ROOT / "python")})
    for b, db in builds.values():
        subprocess.run([str(b / "ghostdb_shell"), str(db), "--load", str(csv)], check=True)
    csv.unlink()
    return take_turns(builds, tmp)


def take_turns(builds: dict, tmp: Path) -> dict:
    """builds: {"before" / "after": (build folder, table)}, both tables holding the same rows."""
    def ask(n, q) -> list[list[str]]:  # each build's own shell prints the rows, then a count and a timing line
        b, db = builds[n]
        t = subprocess.run([str(b / "ghostdb_shell"), str(db), "-c", q], capture_output=True, text=True, check=True).stdout
        return [[x.strip() for x in line.split("|")] for line in sorted(t.splitlines()[2:-2])]

    def same(x: str, y: str) -> bool:  # numbers are printed to six digits; adding them in another order can move the last one
        try:
            return x == y or math.isclose(float(x), float(y), rel_tol=2e-5)
        except ValueError:
            return False

    with GhostDB(builds["after"][1]) as db:
        tmax = db.query("SELECT max(ts) FROM positions").rows[0][0]
        route = db.query("SELECT route, count(*) AS n FROM positions GROUP BY route ORDER BY n DESC LIMIT 1").rows[0][0]
    Q = queries(tmax, route)
    for name, q in Q:  # without ORDER BY and LIMIT, so ties cannot differ
        q = re.sub(r" ORDER BY .*$", "", q)
        x, y = ask("before", q), ask("after", q)
        if not x or len(x) != len(y) or not all(len(a) == len(c) and all(map(same, a, c)) for a, c in zip(x, y)):
            raise SystemExit(f"different answers: {name}")
    qf = tmp / "q.gql"
    qf.write_text("\n".join(q for _, q in Q) + "\n")
    ms = {"before": [], "after": []}
    for k in range(ROUNDS):
        for n in ("before", "after")[:: 1 if k % 2 else -1]:
            b, db = builds[n]
            r = json.loads(subprocess.run([str(b / "ghostdb_bench"), "queries", str(db), str(qf), str(RUNS)], capture_output=True, text=True, check=True).stdout)
            ms[n].append([x["median_ms"] for x in r["queries"]])
    rows = []
    for i, (name, _) in enumerate(Q):
        a, c = (statistics.median(r[i] for r in ms[n]) for n in ("before", "after"))
        rows.append({"query": name, "before_ms": round(a, 3), "after_ms": round(c, 3), "faster": round(a / c, 1)})
    return {"rows": r["rows"], "same_answers": True, "runs_per_query": ROUNDS * RUNS, "timing": "median, inside the engine, 10 threads", "queries": rows,
            "geomean_faster_seven": round(math.exp(statistics.mean(math.log(x["before_ms"] / x["after_ms"]) for x in rows[:7])), 2)}


if __name__ == "__main__":
    res = json.loads(OUT.read_text()) if OUT.exists() else {}
    for part in sys.argv[1:] or ["site", "riders", "engine"]:
        with tempfile.TemporaryDirectory() as d:
            res[part] = {"site": site, "riders": riders, "engine": engine}[part](Path(d))
        OUT.write_text(json.dumps(res, indent=1) + "\n")
        print(json.dumps(res[part], indent=1), flush=True)
