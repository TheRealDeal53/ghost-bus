"""GhostDB internals on the benchmark DB: thread scaling, SIMD vs scalar,
LLVM JIT vs interpreted filter kernels. Uses ghostdb_bench (C++) so no Python
overhead is included. Writes bench/engine_modes.json."""
import json
import subprocess
from pathlib import Path

from ghostbus.db import GhostDB

ROOT = Path(__file__).resolve().parents[1]
GDB = str(ROOT / "bench" / "gdb")
with GhostDB(GDB) as db:
    tmax = db.query("SELECT max(ts) FROM positions").rows[0][0]
    route = db.query("SELECT route, count(*) AS n FROM positions GROUP BY route ORDER BY n DESC LIMIT 1").rows[0][0]
queries = [
    "SELECT route, avg(delay) AS d FROM positions GROUP BY route ORDER BY d DESC LIMIT 10",
    "SELECT count(*) FROM positions WHERE delay > 300 AND speed < 2 AND stop_seq >= 5",
    f"SELECT count(*), avg(speed) FROM positions WHERE lat BETWEEN 47.59 AND 47.62 AND lon BETWEEN -122.35 AND -122.32 AND delay > 120",
    f"SELECT bucket(ts, 1h) AS h, avg(delay) FROM positions WHERE route = '{route}' GROUP BY h ORDER BY h",
]
qf = ROOT / "bench" / "engine_queries.gql"
qf.write_text("\n".join(queries) + "\n")
bench = str(ROOT / "engine" / "build" / "ghostdb_bench")


def run(*flags):
    out = subprocess.run([bench, "queries", GDB, str(qf), "9", *flags], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


res = {"queries": queries, "modes": {}}
for name, flags in [("threads=1", ["--threads=1"]), ("threads=2", ["--threads=2"]), ("threads=4", ["--threads=4"]),
                    ("threads=10", ["--threads=10"]), ("threads=10,no-simd", ["--threads=10", "--no-simd"]),
                    ("threads=1,no-simd", ["--threads=1", "--no-simd"]), ("threads=1,jit", ["--threads=1", "--jit"]),
                    ("threads=10,jit", ["--threads=10", "--jit"])]:
    r = run(*flags)
    res["modes"][name] = [round(q["median_ms"], 2) for q in r["queries"]]
    print(f"{name:20s}", res["modes"][name])
(ROOT / "bench" / "engine_modes.json").write_text(json.dumps(res, indent=1))
