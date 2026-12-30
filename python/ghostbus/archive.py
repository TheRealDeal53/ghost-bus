"""Raw GTFS-realtime archiver (stdlib only).

Polls King County Metro's public GTFS-rt feeds every `--interval` seconds and
writes each snapshot, gzip-compressed, to data/raw/<YYYYMMDD>/<kind>_<epoch>.pb.gz.
The archive is the source of truth: the Kafka ingest pipeline, the ghost-trip
detector and the prediction evaluation can all replay it deterministically.
  vp  where every bus is            tu  the agency's arrival times
  al  its service alerts, every 5 minutes: dispatchers list the trips that "are not operating today"

`--unpack DIR` adds what the recorder on AWS kept (deploy/aws/recorder.py): one file per hour becomes the same files as above.
"""
import argparse
import gzip
import os
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

FEEDS = {
    "vp": "https://s3.amazonaws.com/kcm-alerts-realtime-prod/vehiclepositions.pb",
    "tu": "https://s3.amazonaws.com/kcm-alerts-realtime-prod/tripupdates.pb",
    "al": "https://s3.amazonaws.com/kcm-alerts-realtime-prod/alerts.pb",
}
EVERY_S = {"al": 300}  # the others: every poll


def fetch(url: str, timeout: float = 20.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "transit-reliability/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def unpack(packs: Path, out: Path) -> int:
    """Hourly files from the cloud -> <out>/<day>/<kind>_<epoch>.pb.gz. What is already there stays. Needs the zstd program."""
    n = 0
    for p in sorted(packs.rglob("*.tar.zst")):
        with subprocess.Popen(["zstd", "-dc", p], stdout=subprocess.PIPE) as z, tarfile.open(fileobj=z.stdout, mode="r|") as t:
            for i in t:
                f = out / time.strftime("%Y%m%d", time.localtime(i.mtime)) / f"{Path(i.name).name}.gz"
                if not f.exists():
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_bytes(gzip.compress(t.extractfile(i).read(), 6))
                    n += 1
    return n


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--unpack", type=Path, metavar="DIR")
    ap.add_argument("--out", default="data/raw")
    ap.add_argument("--interval", type=float, default=30.0)
    ap.add_argument("--max-snapshots", type=int, default=0, help="0 = run forever")
    a = ap.parse_args()
    if a.unpack:
        print(unpack(a.unpack, Path(a.out)), "files added")
        return
    n, last = 0, {}
    while True:
        t0 = time.time()
        day = time.strftime("%Y%m%d", time.localtime(t0))
        d = os.path.join(a.out, day)
        os.makedirs(d, exist_ok=True)
        for kind, url in FEEDS.items():
            if t0 - last.get(kind, 0) < EVERY_S.get(kind, 0):
                continue
            last[kind] = t0
            try:
                data = fetch(url)
                tmp = os.path.join(d, f".{kind}_{int(t0)}.tmp")
                with gzip.open(tmp, "wb", compresslevel=6) as f:
                    f.write(data)
                os.replace(tmp, os.path.join(d, f"{kind}_{int(t0)}.pb.gz"))
            except Exception as e:  # keep polling through transient errors
                print(f"[archive] {kind} failed: {e}", file=sys.stderr, flush=True)
        n += 1
        if a.max_snapshots and n >= a.max_snapshots:
            break
        time.sleep(max(0.0, a.interval - (time.time() - t0)))


if __name__ == "__main__":
    main()
