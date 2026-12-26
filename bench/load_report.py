"""Turn a k6 run of bench/load.js into bench/load.json, which the System Health page shows.

  python bench/load_report.py raw.json
"""
import json
import platform
import subprocess
import sys
from pathlib import Path

d = json.load(open(sys.argv[1]))
rows = []
for r in d["rates"]:
    g = lambda k: d["metrics"].get(f"{k}{{scenario:r{r}}}", {}).get("values", {})
    t, n = g("http_req_duration"), g("http_reqs")["count"]
    rows.append({"name": f"{r} requests/s", "offered": r, "achieved": round(n / d["secs"], 1), "p50": round(t["p(50)"], 1), "p95": round(t["p(95)"], 1),
                 "p99": round(t["p(99)"], 1), "max": round(t["max"], 1), "requests": n,
                 "error_pct": round(100 * (1 - g("checks")["rate"]), 3), "dropped": g("dropped_iterations").get("count", 0)})
chip = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True).stdout.strip() or platform.machine()
power = "battery" if "Battery Power" in subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True).stdout else "mains"
out = {"note": f"One server process on a laptop ({chip}, on {power}), a random stop every request, no cache in front, load generator on the same machine. "
               "Requests start on a fixed schedule even when earlier ones are slow, so stalls count in full. Feed refreshes happened during the run.",
       "tool": "k6, constant arrival rate", "rows": rows}
(Path(__file__).parent / "load.json").write_text(json.dumps(out, indent=1))
print(json.dumps(rows))
