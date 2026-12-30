"""Keeps a copy of King County Metro's live feeds around the clock, on AWS Lambda. Every model here is trained on that copy, and a laptop sleeps.

  poll   twice a minute: read the feeds, leave them in hot/<hour>/<time>.tar.zst
  pack   once an hour: every finished hour in hot/ becomes one file, archive/<hour>.tar.zst, about four times smaller because each
         poll repeats most of the one before. It is read back and compared before the polls are deleted.

`ghostbus archive --unpack` turns the hourly files back into what the recorder on a laptop writes (python/ghostbus/archive.py).
"""
import hashlib
import io
import json
import os
import resource
import sys
import tarfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    from compression import zstd  # Python 3.14, as on Lambda
except ImportError:
    from backports import zstd

SITE = "https://s3.amazonaws.com/kcm-alerts-realtime-prod/"
FEEDS = {"vp": "vehiclepositions.pb", "tu": "tripupdates.pb", "al": "alerts.pb"}  # where the buses are, when they arrive, what dispatchers say
ALERTS_S, STALE_S, HOUR = 300, 900, 3600
BUCKET = os.environ.get("BUCKET", "")
SMALL = {zstd.CompressionParameter.compression_level: 9, zstd.CompressionParameter.enable_long_distance_matching: 1, zstd.CompressionParameter.window_log: 26}
_s3 = None


def s3():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client("s3", endpoint_url=os.environ.get("S3_URL") or None)
    return _s3


def say(event: str, t0: float, **more) -> dict:
    """One line of JSON in the log, with what the cost is worked out from."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    line = {"event": event, "ms": round((time.perf_counter() - t0) * 1000), "peak_mb": round(peak / (1024 if sys.platform != "darwin" else 1024 * 1024)), **more}
    print(json.dumps(line), flush=True)
    return line


def feed_time(b: bytes) -> int:
    """When the agency made this file: FeedMessage.header.timestamp, read without a protobuf library."""
    def varint(i):
        n = shift = 0
        while True:
            n, shift, i = n | (b[i] & 127) << shift, shift + 7, i + 1
            if b[i - 1] < 128:
                return n, i
    if not b or b[0] != 0x0A:  # field 1, the header, comes first
        raise ValueError("not a GTFS-realtime feed")
    end, i = varint(1)
    end += i
    while i < end:
        key, i = varint(i)
        value, i = varint(i)
        if key == 0x18:  # field 3, a number
            return value
        i += value if key & 7 == 2 else 0
    raise ValueError("a feed without a time")


def fetch(name: str) -> bytes:
    for attempt in (0, 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(SITE + name, headers={"User-Agent": "transit-reliability/2.0"}), timeout=6) as r:
                return r.read()
        except OSError:
            if attempt:
                raise


def tar(files: list[tuple[str, int, bytes]], options) -> bytes:
    """(name, time, content) -> .tar.zst"""
    out = io.BytesIO()
    with zstd.open(out, "wb", options=options) as z, tarfile.open(fileobj=z, mode="w|") as t:
        for name, at, b in files:
            i = tarfile.TarInfo(name)
            i.size, i.mtime = len(b), at
            t.addfile(i, io.BytesIO(b))
    return out.getvalue()


def untar(b: bytes) -> list[tuple[str, int, bytes]]:
    with zstd.open(io.BytesIO(b)) as z, tarfile.open(fileobj=z, mode="r|") as t:
        return [(i.name, int(i.mtime), t.extractfile(i).read()) for i in t]


def hour_of(t: float) -> str:
    """UTC, so that the hour the clocks go back is not two hours with one name."""
    return time.strftime("%Y-%m-%dT%HZ", time.gmtime(t))


def poll(event=None, context=None) -> dict:
    t0, now = time.perf_counter(), int(time.time())
    want = [k for k in FEEDS if k != "al" or now % ALERTS_S < 30]
    with ThreadPoolExecutor(3) as pool:
        got = dict(zip(want, pool.map(lambda k: fetch(FEEDS[k]), want)))
    b = tar([(f"{k}_{now}.pb", now, v) for k, v in got.items()], options={zstd.CompressionParameter.compression_level: 3})
    s3().put_object(Bucket=BUCKET, Key=f"hot/{hour_of(now)}/{now}.tar.zst", Body=b)
    age = now - feed_time(got["vp"])
    line = say("poll", t0, bytes=len(b), raw=sum(map(len, got.values())), feed_age_s=age)
    if age > STALE_S:
        raise RuntimeError(f"the agency's feed is {age // 60} minutes old")  # it was kept, but someone should know
    return line


def listed(prefix: str) -> list[str]:
    keys, more = [], {}
    while True:
        r = s3().list_objects_v2(Bucket=BUCKET, Prefix=prefix, **more)
        keys += [o["Key"] for o in r.get("Contents", [])]
        if not r.get("IsTruncated"):
            return keys
        more = {"ContinuationToken": r["NextContinuationToken"]}


def read(key: str) -> bytes:
    return s3().get_object(Bucket=BUCKET, Key=key)["Body"].read()


def pack_hour(hour: str) -> dict:
    t0, polls, key = time.perf_counter(), listed(f"hot/{hour}/"), f"archive/{hour}.tar.zst"
    with ThreadPoolExecutor(16) as pool:
        parts = list(pool.map(read, polls))
    files = {f[0]: f for p in parts for f in untar(p)}
    if key in listed(key):  # a second run for the same hour: late polls join the file, nothing in it is lost
        files = {f[0]: f for f in untar(read(key))} | files
    files = [files[k] for k in sorted(files)]  # one kind after another, each in order of time: neighbours are nearly the same
    b = tar(files, SMALL)
    s3().put_object(Bucket=BUCKET, Key=key, Body=b)
    digest = lambda l: hashlib.sha256(b"".join(hashlib.sha256(x).digest() for _, _, x in l)).digest()
    if digest(untar(read(key))) != digest(files):
        raise RuntimeError(f"{key} does not read back as it was written; the polls are kept")
    for i in range(0, len(polls), 1000):
        s3().delete_objects(Bucket=BUCKET, Delete={"Objects": [{"Key": k} for k in polls[i:i + 1000]], "Quiet": True})
    return say("pack", t0, hour=hour, polls=len(polls), files=len(files), before=sum(map(len, parts)), after=len(b))


def pack(event=None, context=None) -> list[dict]:
    """Every hour that ended at least 5 minutes ago, oldest first: an hour that failed is tried again by the next run."""
    done, now = [], hour_of(time.time() - 300)
    for hour in sorted({k.split("/")[1] for k in listed("hot/")}):
        if hour < now and (context is None or context.get_remaining_time_in_millis() > 120_000):
            done.append(pack_hour(hour))
    return done
