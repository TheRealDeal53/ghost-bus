"""Everything in this folder, tried without an AWS account.

  python deploy/aws/test.py             # the setup and the recorder, in about 3 minutes. Needs tofu, and pip install "moto[server]" boto3
  python deploy/aws/test.py --lambda    # also inside Amazon's own Lambda containers, measured -> bench/aws_usage.json. Needs docker on an arm64 machine

moto stands in for AWS: it takes the same calls and keeps the files. This shows that the setup is complete, that applying it twice
changes nothing, and that the functions do their work with their files in S3. It cannot show what only a real account can:
permissions and quotas; and moto does not know budgets or CloudFront's cache rules, so tofu checks how those are written and nothing more.
"""
import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

import boto3

HERE = Path(__file__).resolve().parent
ROOT, PORT = HERE.parents[1], 5055
AWS = f"http://localtest.me:{PORT}"  # a public name for 127.0.0.1: some of AWS's own addresses put the account number in front
os.environ |= {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-west-2", "AWS_ENDPOINT_URL": AWS, "BUCKET": "ghost-bus-123456789012", "S3_URL": AWS}
UNKNOWN = ("aws_budgets_budget.month", "aws_cloudfront_cache_policy.site", "aws_cloudfront_distribution.site")
IMAGE = "123456789012.dkr.ecr.us-west-2.amazonaws.com/ghost-bus:test"
fails = []


def check(name: str, ok, info="") -> None:
    print(("ok   " if ok else "FAIL ") + name, info, flush=True)
    if not ok:
        fails.append(name)


def tofu(*args, **var) -> str:
    if args[0] in ("apply", "plan", "destroy"):
        args += ("-input=false", *(f"-exclude={x}" for x in UNKNOWN))
    env = os.environ | {f"TF_VAR_{k}": str(v) for k, v in {"email": "someone@example.com", **var}.items()} | {"TF_IN_AUTOMATION": "1"}
    r = subprocess.run(["tofu", *args], cwd=WORK, env=env, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"tofu {args[0]} failed:\n{r.stdout[-1500:]}\n{r.stderr[-3500:]}")
    return r.stdout


def recorded(n: int) -> list[dict[str, bytes]]:
    """Real feed files: the moments the AI helper is tested on."""
    out = []
    for p in sorted((ROOT / "bench/agent_worlds").glob("*.zip"))[:n]:
        with zipfile.ZipFile(p) as z:
            big = sorted((i for i in z.infolist() if not i.filename.endswith(".json")), key=lambda i: i.file_size)
            out.append({"vp": z.read(big[0]), "tu": z.read(big[-1]), "al": b"\n\x0c\n\x032.0\x10\x00\x18" + z.read(big[0])[9:14]})
    return out


def the_setup() -> None:
    tofu("init", "-input=false")
    check("written the way tofu formats it", subprocess.run(["tofu", "fmt", "-check", "-recursive", str(HERE)], capture_output=True).returncode == 0)
    tofu("validate")
    both = {"site_image": IMAGE, "s3_url": AWS}
    n = re.search(r"(\d+) added", tofu("apply", "-auto-approve", s3_url=AWS))[1]
    check("the recorder alone can be set up", boto3.client("lambda").list_functions()["Functions"].__len__() == 2, f"{n} resources")
    m = re.search(r"(\d+) added, (\d+) changed, (\d+) destroyed", tofu("apply", "-auto-approve", **both))
    check("the site can be added later, and nothing is lost", m[3] == "0", m[0])
    tofu("plan", "-out=again", **both)
    plan = json.loads(tofu("show", "-json", "again"))
    differs = lambda c: [k for k, v in (c["after"] or {}).items() if (c["before"] or {}).get(k) != v and k != "image_config"]  # moto answers with an empty image_config where AWS leaves it out
    change = [f"{x['address']}: {differs(x['change'])}" for x in plan["resource_changes"] if x["change"]["actions"] not in (["no-op"], ["read"]) and differs(x["change"])]
    check("a second time changes nothing", not change, change or "")
    s, q = boto3.client("scheduler"), boto3.client("sqs")
    ticks = {x["Name"]: s.get_schedule(Name=x["Name"]) for x in s.list_schedules()["Schedules"]}
    arn = {k: v["Target"]["Arn"].split(":")[-1] for k, v in ticks.items()}
    check("two polls a minute, a pack every hour, a look every 5 minutes", arn == {"ghost-bus-poll-now": "ghost-bus-poll", "ghost-bus-poll-half": "ghost-bus-half-minute", "ghost-bus-pack": "ghost-bus-pack", "ghost-bus-look": "ghost-bus-site"}
          and [ticks[f"ghost-bus-{k}"]["ScheduleExpression"] for k in ("poll-now", "poll-half", "pack", "look")] == ["rate(1 minute)", "rate(1 minute)", "cron(6 * * * ? *)", "rate(5 minutes)"])
    url = q.get_queue_url(QueueName="ghost-bus-half-minute")["QueueUrl"]
    check("the second one comes half a minute later", q.get_queue_attributes(QueueUrl=url, AttributeNames=["DelaySeconds"])["Attributes"]["DelaySeconds"] == "30")
    iam = boto3.client("iam")
    rules = {r: json.loads(json.dumps(iam.get_role_policy(RoleName=r, PolicyName=p)["PolicyDocument"]))["Statement"] for r in (x["RoleName"] for x in iam.list_roles()["Roles"] if x["RoleName"].startswith("ghost-bus"))
             for p in iam.list_role_policies(RoleName=r)["PolicyNames"]}
    listed = lambda x: x if isinstance(x, list) else [x]
    wide = [(r, st) for r, l in rules.items() for st in l if any(a.endswith("*") for a in listed(st["Action"])) or "*" in listed(st["Resource"]) or any(re.fullmatch(r"arn:aws:s3:::[^/]+/\*", x) for x in listed(st["Resource"]))]
    check("no function may do more than its own work", len(rules) == 4 and not wide, wide or {r: sum(len(listed(st["Action"])) for st in l) for r, l in rules.items()})
    s3 = boto3.client("s3")
    check("the bucket is closed to the public", all(s3.get_public_access_block(Bucket=os.environ["BUCKET"])["PublicAccessBlockConfiguration"].values()))
    alarms = {a["AlarmName"]: a for a in boto3.client("cloudwatch").describe_alarms()["MetricAlarms"]}
    check("someone hears when it stops", set(alarms) == {"ghost-bus-is-not-recording", "ghost-bus-pack-fails", "ghost-bus-site-fails"} and alarms["ghost-bus-is-not-recording"]["TreatMissingData"] == "breaching" and all(a["AlarmActions"] for a in alarms.values()))


def the_recorder() -> None:
    sys.path[:0] = [str(HERE), str(ROOT / "python")]
    import recorder as r
    s3, feeds, real, clock = boto3.client("s3"), recorded(6), r.fetch, time.time
    keys = lambda: [o["Key"] for o in s3.list_objects_v2(Bucket=r.BUCKET).get("Contents", [])]
    start = 1_798_570_800  # an hour that is long over
    try:
        for i, f in enumerate(feeds):
            r.fetch, r.time.time = {r.FEEDS[k]: v for k, v in f.items()}.__getitem__, lambda i=i: start + 60 * i + 1
            r.STALE_S = 1e12
            r.poll()
        r.STALE_S = 900
        try:
            r.time.time = lambda: start + 400
            r.poll()
            old = ""
        except RuntimeError as e:
            old = str(e)
        check("an old feed is kept, but it is an error someone will hear about", "minutes old" in old and len(keys()) == 7, old)
        r.time.time = lambda: start + 3600 + 200
        check("an hour that has just ended is left alone", r.pack() == [])
        r.time.time = clock
        d = r.pack()[0]
        check("a finished hour becomes one file, and its polls are gone", keys() == ["archive/2026-12-29T19Z.tar.zst"] and d["polls"] == 7, d)
        r.s3().put_object(Bucket=r.BUCKET, Key="hot/2026-12-29T19Z/1798574000.tar.zst", Body=r.tar([("vp_1798574000.pb", 1798574000, b"late")], {}))
        check("a poll that comes late joins it", r.pack()[0]["files"] == d["files"] + 1)
        put = s3.meta.client.put_object if hasattr(s3.meta, "client") else s3.put_object
        put(Bucket=r.BUCKET, Key="hot/2026-12-29T20Z/1798574500.tar.zst", Body=r.tar([("vp_1798574500.pb", 1798574500, b"x")], {}))
        good, r.untar = r.untar, lambda b: good(b)[1:] if len(b) < 300 and b is not None and good(b)[0][1] == 1798574500 and getattr(r, "_wrote", False) else good(b)
        r._wrote, real_put = False, r.s3().put_object

        def noted(**k):
            r._wrote = r._wrote or k["Key"].startswith("archive/")
            return real_put(**k)
        r._s3.put_object = noted
        try:
            r.pack()
            broken = False
        except RuntimeError as e:
            broken = "polls are kept" in str(e)
        check("a file that does not read back costs nothing: the polls stay", broken and "hot/2026-12-29T20Z/1798574500.tar.zst" in keys())
        r._s3.put_object, r.untar = real_put, good
        r.pack()
    finally:
        r.fetch, r.time.time = real, clock
    from ghostbus.archive import unpack
    with tempfile.TemporaryDirectory() as t:
        packs = Path(t, "packs")
        packs.mkdir()
        for k in keys():
            packs.joinpath(Path(k).name).write_bytes(s3.get_object(Bucket=r.BUCKET, Key=k)["Body"].read())
        n = unpack(packs, Path(t, "raw"))
        import gzip
        same = all(gzip.decompress(Path(t, f"raw/20261229/{k}_{start + 60 * i + 1}.pb.gz").read_bytes()) == f[k] for i, f in enumerate(feeds) for k in ("vp", "tu"))
        check("and comes back byte for byte as the files the training code reads", same and unpack(packs, Path(t, "raw")) == 0, f"{n} files")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lambda", dest="containers", action="store_true")
    a = ap.parse_args()
    WORK = Path(tempfile.mkdtemp())
    for f in [*HERE.glob("*.tf"), HERE / "recorder.py"]:
        shutil.copy(f, WORK)
    (WORK / "main_override.tf").write_text('provider "aws" {\n  s3_use_path_style = true\n  skip_credentials_validation = true\n  skip_metadata_api_check = true\n}\n')
    os.environ.setdefault("TF_PLUGIN_CACHE_DIR", str(Path.home() / ".cache/tofu"))
    Path(os.environ["TF_PLUGIN_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
    cloud = subprocess.Popen([sys.executable, "-m", "moto.server", "-H", "0.0.0.0", "-p", str(PORT)], env=os.environ | {"S3_IGNORE_SUBDOMAIN_BUCKETNAME": "true"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(AWS + "/moto-api/", timeout=1)
                break
            except OSError:
                time.sleep(.2)
        the_setup()
        the_recorder()
        if a.containers:
            from measure import measure
            measure(check)
        for o in boto3.client("s3").list_objects_v2(Bucket=os.environ["BUCKET"]).get("Contents", []):
            boto3.client("s3").delete_object(Bucket=os.environ["BUCKET"], Key=o["Key"])
        gone = re.search(r"(\d+) destroyed", tofu("destroy", "-auto-approve", site_image=IMAGE, s3_url=AWS))[1]
        check("one command takes it all down again", not boto3.client("lambda").list_functions()["Functions"], f"{gone} resources")
    finally:
        cloud.terminate()
        shutil.rmtree(WORK, ignore_errors=True)
    print("FAILED: " + ", ".join(fails) if fails else "all good")
    sys.exit(bool(fails))
