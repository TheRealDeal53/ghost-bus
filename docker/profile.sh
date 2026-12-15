#!/usr/bin/env bash
# Profile GhostDB queries on Linux: perf (on-CPU sampling) + bpftrace (off-CPU, eBPF).
#
#   docker build --target profile -t ghostbus-profile .
#   docker run --rm --privileged -v "$PWD/bench/gdb:/data/gdb:ro" -v "$PWD/data/profile:/out" ghostbus-profile
#
# perf samples where threads burn CPU; it cannot see time a thread spends blocked
# (waiting on the work queue, page faults on mmap'd segments, I/O). The eBPF script
# measures that off-CPU time per thread from sched_switch, so the two together
# account for the query's wall time.
set -euo pipefail
OUT=${OUT:-/out}
RUNS=${RUNS:-15}
mkdir -p "$OUT"
cp -r /data/gdb /tmp/gdb              # the engine takes a write lock on its directory
BENCH=/src/engine/build/ghostdb_bench
Q=/src/bench/engine_queries.gql
PERF=$(ls /usr/lib/linux-tools/*/perf | head -1)
mount -t debugfs none /sys/kernel/debug 2>/dev/null || true
echo 0 > /proc/sys/kernel/kptr_restrict 2>/dev/null || true
echo -1 > /proc/sys/kernel/perf_event_paranoid 2>/dev/null || true

echo "== timings" | tee "$OUT/profile.txt"
$BENCH queries /tmp/gdb $Q $RUNS > "$OUT/timings.json"
cat "$OUT/timings.json" >> "$OUT/profile.txt"

echo "== perf stat" | tee -a "$OUT/profile.txt"
$PERF stat -e task-clock,context-switches,cpu-migrations,page-faults,cycles,instructions,branch-misses \
  -- $BENCH queries /tmp/gdb $Q $RUNS > /dev/null 2>> "$OUT/profile.txt" || \
$PERF stat -e task-clock,context-switches,cpu-migrations,page-faults \
  -- $BENCH queries /tmp/gdb $Q $RUNS > /dev/null 2>> "$OUT/profile.txt"

echo "== perf record (on-CPU, call graphs)" | tee -a "$OUT/profile.txt"
$PERF record -F 999 -g -o /tmp/perf.data -- $BENCH queries /tmp/gdb $Q $RUNS > /dev/null 2>&1
$PERF report -i /tmp/perf.data --stdio --no-children --sort symbol --percent-limit 1 2>/dev/null \
  | grep -v '^$' | grep -E '^ +[0-9]' | head -40 > "$OUT/perf_symbols.txt"
cat "$OUT/perf_symbols.txt" >> "$OUT/profile.txt"

echo "== eBPF off-CPU (bpftrace, sched_switch)" | tee -a "$OUT/profile.txt"
# per thread: on-CPU and off-CPU nanoseconds, plus why threads left the CPU
cat > /tmp/offcpu.bt <<'EOF'
tracepoint:sched:sched_switch /comm == "ghostdb_bench"/ {
  @off_start[args->prev_pid] = nsecs;
  if (@on_start[args->prev_pid]) { @on_ns[args->prev_pid] += nsecs - @on_start[args->prev_pid]; }
  @switch_state[args->prev_state] = count();
}
tracepoint:sched:sched_switch /args->next_comm == "ghostdb_bench"/ {
  @on_start[args->next_pid] = nsecs;
  if (@off_start[args->next_pid]) { @off_ns[args->next_pid] += nsecs - @off_start[args->next_pid]; }
}
software:page-faults:1 /comm == "ghostdb_bench"/ { @page_faults = count(); }
tracepoint:syscalls:sys_enter_futex /comm == "ghostdb_bench"/ { @futex_calls = count(); }
interval:s:1 /0/ {}
END { clear(@on_start); clear(@off_start); }
EOF
# -c: bpftrace starts the benchmark itself once its probes are attached, so nothing is missed
timeout 900 bpftrace -c "$BENCH queries /tmp/gdb $Q $RUNS" /tmp/offcpu.bt > "$OUT/offcpu_raw.txt" 2>&1 || true
cat "$OUT/offcpu_raw.txt" >> "$OUT/profile.txt"
python3 - "$OUT/offcpu_raw.txt" "$OUT/offcpu.json" <<'EOF'
import json, re, sys
txt = open(sys.argv[1]).read()
on = {int(k): int(v) for k, v in re.findall(r"@on_ns\[(\d+)\]: (\d+)", txt)}
off = {int(k): int(v) for k, v in re.findall(r"@off_ns\[(\d+)\]: (\d+)", txt)}
states = {int(k): int(v) for k, v in re.findall(r"@switch_state\[(-?\d+)\]: (\d+)", txt)}
tids = sorted(set(on) | set(off))
tot_on, tot_off = sum(on.values()), sum(off.values())
out = {"threads": len(tids), "on_cpu_s": round(tot_on / 1e9, 3), "off_cpu_s": round(tot_off / 1e9, 3),
       "off_cpu_share_pct": round(100 * tot_off / max(1, tot_on + tot_off), 1),
       # prev_state 0 = preempted while runnable, 1 = sleeping (waiting), 2 = uninterruptible (I/O, faults)
       "switches_by_state": states,
       "page_faults": int((re.search(r"@page_faults: (\d+)", txt) or [0, 0])[1]),
       "futex_calls": int((re.search(r"@futex_calls: (\d+)", txt) or [0, 0])[1])}
json.dump(out, open(sys.argv[2], "w"), indent=1)
print(json.dumps(out, indent=1))
EOF
cat "$OUT/offcpu.json" >> "$OUT/profile.txt"
echo "done: $OUT/profile.txt"
