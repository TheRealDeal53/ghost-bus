"""kill -9 the engine while it writes, reopen, and check what survived. Repeats many times.

A child process appends batches of numbered rows and reports each batch once append()
has returned; it also checkpoints now and then, so kills land inside checkpoints too.
After every kill the table is reopened and must hold:
  no loss      every acknowledged row
  no garbage   rows 0..n-1 exactly once, in order, nothing invented
Then the write-ahead log is damaged on purpose (cut short, one bit flipped) and the table
must still open with a clean prefix. Covers process crashes, not power loss (that needs
sync_wal=1, which fsyncs every append).

  python chaos/engine_crash.py [rounds]    -> chaos/results/engine_crash.json
"""
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from ghostbus.db import GhostDB  # noqa: E402

BATCH = 200
CHILD = f"""
import sys; sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'python')!r})
from ghostbus.db import GhostDB
db = GhostDB(sys.argv[1]); n = int(sys.argv[2]); i = 0
while True:
    db.append([dict(ts_ms=k, vehicle=str(k % 50), route=str(k % 7), trip='t', lat=47.6, lon=-122.3, stop_seq=k) for k in range(n, n + {BATCH})])
    n += {BATCH}; i += 1
    print(n, flush=True)
    if i % 9 == 0: db.checkpoint()
"""


def rows(db):
    r = db.query("SELECT count(*), min(ts), max(ts), sum(stop_seq), count_distinct(vehicle) FROM positions").rows[0]
    n = int(r[0] or 0)
    ok = n == 0 or (r[1] == 0 and r[2] == n - 1 and int(r[3]) == n * (n - 1) // 2)
    return n, ok


def main(rounds=60):
    rng, d = random.Random(7), Path(tempfile.mkdtemp())
    db_dir, have, kills, lost, bad, recover_ms = d / "db", 0, 0, 0, 0, []
    for _ in range(rounds):
        p = subprocess.Popen([sys.executable, "-c", CHILD, str(db_dir), str(have)], stdout=subprocess.PIPE, text=True)
        p.stdout.readline()  # it is writing now
        time.sleep(rng.uniform(0, .12))
        p.send_signal(signal.SIGKILL)
        lines = p.stdout.read().split()
        p.wait()
        acked = int(lines[-1]) if lines else have + BATCH
        t = time.perf_counter()
        with GhostDB(db_dir) as db:
            recover_ms.append((time.perf_counter() - t) * 1000)
            n, ok = rows(db)
        kills += 1
        lost += max(0, acked - n)
        bad += not ok
        have = n
    torn = {"cut": 0, "bit_flip": 0}
    failures = 0
    for i in range(40):
        c = d / "copy"
        shutil.rmtree(c, ignore_errors=True)
        with GhostDB(c) as db:
            db.append([dict(ts_ms=k, vehicle=str(k % 50), route="1", trip="t", lat=47.6, lon=-122.3, stop_seq=k) for k in range(3000)])
            snap = d / "snap"
            shutil.rmtree(snap, ignore_errors=True)
            shutil.copytree(c, snap, ignore=shutil.ignore_patterns("LOCK"))  # as a crash would leave it
        wal = max(snap.glob("wal_*.log"), key=lambda p: p.stat().st_size)
        size, kind = wal.stat().st_size, "cut" if i % 2 else "bit_flip"
        if kind == "cut":
            os.truncate(wal, rng.randrange(4, size))
        else:
            b = bytearray(wal.read_bytes())
            b[rng.randrange(4, size)] ^= 1 << rng.randrange(8)
            wal.write_bytes(b)
        try:
            with GhostDB(snap) as db:
                n, ok = rows(db)
            failures += not ok or n > 3000
        except Exception as e:
            print("reopen failed:", kind, e)
            failures += 1
        torn[kind] += 1
    shutil.rmtree(d)
    recover_ms.sort()
    r = {"kill_9": kills, "rows_written": have, "acknowledged_rows_lost": lost, "corrupt_reopens": bad,
         "recovery_ms_p50": round(recover_ms[len(recover_ms) // 2], 1), "recovery_ms_max": round(recover_ms[-1], 1),
         "damaged_logs": torn, "damaged_log_failures": failures}
    out = Path(__file__).parent / "results"
    out.mkdir(exist_ok=True)
    (out / "engine_crash.json").write_text(json.dumps(r, indent=1))
    print(json.dumps(r))
    return 0 if lost == bad == failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]) if len(sys.argv) > 1 else 60))
