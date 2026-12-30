"""Part of test.py --lambda: the three functions inside Amazon's own Lambda containers, with the memory and the share of a processor
that Lambda gives them (1,769 MB is one processor), on the live feeds. What they use goes to bench/aws_usage.json, and cost.py puts a price on it."""
import base64
import json
import os
import platform
import re
import statistics
import subprocess
import time
import urllib.request
from pathlib import Path

import boto3

ROOT, S3 = Path(__file__).resolve().parents[2], f"http://host.docker.internal:{os.environ['AWS_ENDPOINT_URL'].rsplit(':', 1)[1]}"
RIE = "https://github.com/aws/aws-lambda-runtime-interface-emulator/releases/latest/download/aws-lambda-rie-arm64"  # Amazon's stand-in for the service around a container
KNOWN = {  # measured elsewhere, needed for the price
    "archive": {"gb_a_day": 0.126, "times_smaller_than_gzip": 5.1, "from": "49 fully recorded hours of December 2026 (1,469 MB as gzip files), packed by recorder.py; seven hours of the day were never recorded and count like the nearest one"},
    "visit": {"requests": 44, "kb": 520, "from": "a browser on the live site for 3 minutes: 13 files, 4 answers, then 3 more every 20 seconds. As if CloudFront had kept none of them"}}
sh = lambda *a: subprocess.run(a, check=True, capture_output=True, text=True).stdout.strip()


class Function:
    def __init__(self, name: str, image: str, memory: int, port: int, *args, command=(), cpus: float | None = None):
        self.name, self.memory, self.url = name, memory, f"http://127.0.0.1:{port}/2015-03-31/functions/function/invocations"
        env = {"BUCKET": os.environ["BUCKET"], "S3_URL": S3, "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-west-2", "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": str(memory)}
        sh("docker", "run", "-d", "--name", name, "--memory", f"{memory}m", "--cpus", f"{cpus or min(4, memory / 1769):.3f}", "--read-only", "--tmpfs", "/tmp:size=512m", "-p", f"{port}:8080", "--add-host", "host.docker.internal:host-gateway",
           *(x for k, v in env.items() for x in ("-e", f"{k}={v}")), *args, image, *command)

    def __call__(self, event: dict):
        t = time.perf_counter()
        with urllib.request.urlopen(urllib.request.Request(self.url, data=json.dumps(event).encode()), timeout=120) as r:
            out = json.load(r)
        self.ms = (time.perf_counter() - t) * 1000
        if isinstance(out, dict) and "errorMessage" in out:
            raise RuntimeError(f"{self.name}: {out['errorMessage']}\n{self.log()[-2500:]}")
        return out

    def log(self) -> str:
        r = subprocess.run(["docker", "logs", self.name], capture_output=True, text=True)
        return r.stdout + r.stderr

    def billed(self) -> list[int]:
        return [int(x) for x in re.findall(r"Billed Duration: (\d+) ms", self.log())]


def visit(path: str, body=None, **headers) -> dict:
    """What a function URL hands to the function for one request."""
    p, _, q = path.partition("?")
    return {"version": "2.0", "routeKey": "$default", "rawPath": p, "rawQueryString": q, "headers": {"host": "x.lambda-url.us-west-2.on.aws", "accept-encoding": "gzip", "content-type": "application/json", **headers}, "isBase64Encoded": False,
            "requestContext": {"http": {"method": "GET" if body is None else "POST", "path": p, "protocol": "HTTP/1.1", "sourceIp": "192.0.2.1", "userAgent": "test"}, "domainName": "x.lambda-url.us-west-2.on.aws", "requestId": "1", "stage": "$default", "time": "", "timeEpoch": 0},
            **({} if body is None else {"body": json.dumps(body)})}


def text(r: dict) -> str:
    import gzip
    b = base64.b64decode(r["body"]) if r.get("isBase64Encoded") else r["body"].encode()
    return (gzip.decompress(b) if b[:2] == b"\x1f\x8b" else b).decode()


def measure(check, polls: int = 120) -> None:
    s3, bucket, use = boto3.client("s3"), os.environ["BUCKET"], KNOWN | {"machine": f"{platform.machine()}, {os.cpu_count()} processors", "date": time.strftime("%Y-%m-%d")}
    py, mount = "public.ecr.aws/lambda/python:3.14", ("-v", f"{ROOT}/deploy/aws/recorder.py:/var/task/recorder.py:ro")
    keys = lambda p: [o["Key"] for o in s3.list_objects_v2(Bucket=bucket, Prefix=p).get("Contents", [])]
    for k in keys(""):
        s3.delete_object(Bucket=bucket, Key=k)

    # ---- the recorder, on the live feeds: as many polls as an hour has, only closer together
    poll, got = Function("poll", py, 256, 9001, *mount, command=("recorder.poll",)), []
    time.sleep(3)
    for _ in range(polls):
        t = time.time()
        got.append(poll({}))
        time.sleep(max(0, 3 - (time.time() - t)))
    ms = poll.billed()
    use["poll"] = {"memory_mb": 256, "ms": statistics.median(ms), "ms_p95": sorted(ms)[int(.95 * (len(ms) - 1))], "peak_mb": max(g["peak_mb"] for g in got), "bytes": round(statistics.mean(g["bytes"] for g in got)), "polls": len(got), "local_time": time.strftime("%H:%M", time.localtime())}
    check("a poll fits in 256 MB and in its 25 seconds", max(ms) < 25_000 and use["poll"]["peak_mb"] < 256, use["poll"])
    for k in keys("hot/"):
        s3.copy_object(Bucket=bucket, CopySource={"Bucket": bucket, "Key": k}, Key="hot/2026-01-01T00Z/" + k.split("/")[-1])
        s3.delete_object(Bucket=bucket, Key=k)
    pack = Function("pack", py, 1024, 9002, *mount, command=("recorder.pack",))
    time.sleep(3)
    d = pack({})[0]
    use["pack"] = {"memory_mb": 1024, "ms": pack.billed()[-1], "peak_mb": d["peak_mb"], "polls": d["polls"], "before": d["before"], "after": d["after"]}
    check("an hour of polls is packed in 1 GB", d["polls"] == polls and not keys("hot/") and d["peak_mb"] < 1024, use["pack"])

    # ---- the site, through the adapter, asked the way a function URL asks
    if not Path("/tmp/rie").exists():
        urllib.request.urlretrieve(RIE, "/tmp/rie")
        os.chmod("/tmp/rie", 0o755)
    sh("docker", "build", "-q", "-f", str(ROOT / "deploy/Dockerfile"), "-t", "ghost-bus", str(ROOT))
    sh("docker", "build", "-q", "-f", str(ROOT / "deploy/aws/Dockerfile"), "-t", "ghost-bus-aws", str(ROOT))
    t = time.perf_counter()
    site = Function("site", "ghost-bus-aws", 1769, 9003, "-v", "/tmp/rie:/rie:ro", "--entrypoint", "/rie", command=("python", "on_aws.py"))
    for i in range(100):
        try:
            first = site(visit("/"))
            break
        except OSError:
            time.sleep(.1)
    cold = (time.perf_counter() - t) * 1000
    check("the page comes out of the function", first["statusCode"] == 200 and "Is your bus actually coming" in text(first), f"{cold:.0f} ms after the container was started")
    fresh = site(visit("/api/arrivals?stop_id=575"))
    first_ms, d = site.ms, json.loads(text(fresh))
    check("with live answers", fresh["statusCode"] == 200 and d["feed_age_s"] < 300, f"{d['stop']}: {len(d['arrivals'])} buses, {first_ms:.0f} ms with fetching the feeds")
    look = [r if "body" not in r else json.loads(text(r)) for r in (site({"from": "look"}), site({"from": "look"}))]  # no web request, so the adapter hands back the bare answer
    check("the scheduler's event takes a look at the buses, and the next one sees it", str(look[0].get("look")).startswith("looked") and look[1].get("look") == "already there" and any(k.startswith("state/look-") for k in keys("state/")), (look, keys("state/")))
    mcp = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
    ask = site(visit("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "line_status", "arguments": {}, "_meta": mcp}}, **{"mcp-protocol-version": "2026-07-28", "mcp-method": "tools/call", "mcp-name": "line_status"}))
    check("and AI assistants are answered too", ask["statusCode"] == 200 and "buses on GPS" in text(ask))
    before = len(site.billed())
    for i in range(60):
        site(visit(f"/api/arrivals?stop_id={['575', '431', '18085', '29700', '10911'][i % 5]}"))
        time.sleep(.5)
    ms = site.billed()[before:]
    use["site"] = {"memory_mb": 1769, "cold_ms": round(cold), "ms": round(statistics.mean(ms), 1), "ms_p95": sorted(ms)[int(.95 * (len(ms) - 1))], "requests": len(ms), "image_gb": round(int(sh("docker", "image", "inspect", "ghost-bus-aws", "--format", "{{.Size}}")) / 1e9, 2)}
    check("the site answers quickly", use["site"]["ms"] < 500, use["site"])
    for n in ("poll", "pack", "site"):
        subprocess.run(["docker", "rm", "-f", n], capture_output=True)
    (ROOT / "bench/aws_usage.json").write_text(json.dumps(use, indent=1) + "\n")
