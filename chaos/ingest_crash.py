"""kill -9 the Kafka consumer again and again, corrupt messages, drop half-pairs; compare with a clean run.

  1. replay N archived snapshots into Kafka, plus poison: a truncated protobuf and an orphan
     (positions whose trip updates never arrive)
  2. consume once with nothing going wrong -> the reference table
  3. consume again in a new group while SIGKILLing the consumer at random moments
Both tables must hold exactly the same rows: nothing lost, nothing twice, and the group must
end with no lag, i.e. the poison did not block progress.

  scripts/kafka.sh start && python chaos/ingest_crash.py [snapshots] [kills]
"""
import json
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from ghostbus.db import GhostDB  # noqa: E402
from ghostbus.realtime import archive_snapshots, load_snapshot  # noqa: E402

BOOT = "localhost:9092"
AGG = "SELECT vehicle, count(*), min(ts), max(ts), sum(stop_seq), sum(delay), sum(speed) FROM positions GROUP BY vehicle"


def main(n=60, kills=12):
    from kafka import KafkaAdminClient, KafkaConsumer, KafkaProducer, TopicPartition
    from kafka.admin import NewTopic
    run = uuid.uuid4().hex[:6]
    topics = [f"chaos.{run}.vp", f"chaos.{run}.tu"]
    admin = KafkaAdminClient(bootstrap_servers=BOOT)
    admin.create_topics([NewTopic(t, 1, 1, topic_configs={"max.message.bytes": "16777216"}) for t in topics])
    p = KafkaProducer(bootstrap_servers=BOOT, compression_type="gzip", acks="all", max_request_size=8 << 20)
    for i, t in enumerate(archive_snapshots()[100:100 + n]):
        vp, tu = load_snapshot(t)
        key = str(t).encode()
        if i == n // 3:
            p.send(topics[0], key=b"%d" % (t + 1), value=vp[: len(vp) // 2 + 3])  # poison pair
            p.send(topics[1], key=b"%d" % (t + 1), value=tu)
        if i == n // 2:
            p.send(topics[0], key=b"%d" % (t + 2), value=vp)                      # orphan: no trip updates
        p.send(topics[1], key=key, value=tu)
        p.send(topics[0], key=key, value=vp)
    p.flush()
    d, rng = Path(tempfile.mkdtemp()), random.Random(3)

    def consumer(name):
        return subprocess.Popen([sys.executable, "-m", "ghostbus.ingest", "consume", "--group", f"{run}-{name}", "--topic-vp", topics[0],
                                 "--topic-tu", topics[1], "--db", str(d / name), "--store", str(d / f"{name}.sqlite"), "--exit-when-idle", "6"],
                                cwd=ROOT / "python", stdout=subprocess.DEVNULL, stderr=open(d / f"{name}.log", "a"))

    def table(name):
        with GhostDB(d / name) as db:
            return sorted((*r[:6], round(r[6] or 0, 3)) for r in db.query(AGG).rows), db.query("SELECT count(*) FROM positions").rows[0][0]

    def lag(name):
        c = KafkaConsumer(bootstrap_servers=BOOT, group_id=f"{run}-{name}")
        out = sum(c.end_offsets([tp])[tp] - (c.committed(tp) or 0) for tp in (TopicPartition(t, 0) for t in topics))
        c.close()
        return out

    clean = consumer("clean")
    clean_exit = clean.wait(timeout=170)
    done = 0
    while done < kills:
        c = consumer("chaos")
        time.sleep(rng.uniform(1.0, 2.6))
        if c.poll() is not None:
            break
        c.send_signal(signal.SIGKILL)
        c.wait()
        done += 1
    chaos_exit = consumer("chaos").wait(timeout=170)
    (a, na), (b, nb) = table("clean"), table("chaos")
    r = {"snapshots": n, "consumer_kill_9": done, "poison_messages": 1, "orphan_half_pairs": 1, "rows_clean": na, "rows_after_chaos": nb,
         "identical": a == b, "exit_codes": [clean_exit, chaos_exit], "final_lag": [lag("clean"), lag("chaos")]}
    admin.delete_topics(topics)
    if not (r["identical"] and r["final_lag"] == [0, 0]):
        print((d / "chaos.log").read_text()[-1500:])
    shutil.rmtree(d)
    out = Path(__file__).parent / "results"
    out.mkdir(exist_ok=True)
    (out / "ingest_crash.json").write_text(json.dumps(r, indent=1))
    print(json.dumps(r))
    return 0 if r["identical"] and r["final_lag"] == [0, 0] and r["exit_codes"] == [0, 0] else 1


if __name__ == "__main__":
    sys.exit(main(*map(int, sys.argv[1:])))
