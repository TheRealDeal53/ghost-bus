"""What this folder costs a month: what the functions were measured to use (bench/aws_usage.json, from test.py --lambda) times
Amazon's public price list, read fresh. An estimate, not a bill.

  python deploy/aws/cost.py [--visits 10000]      -> the table, and bench/aws_cost.json
"""
import argparse
import json
import urllib.request
from pathlib import Path

ROOT, HOURS, DAYS = Path(__file__).resolve().parents[2], 730, 30.4
PRICES = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/{}/current/{}index.json"
LIST = {  # what we buy: the service's price file, and the exact name of the thing in it
    "lambda_gb_s": ("AWSLambda", "USW2-Lambda-GB-Second-ARM"), "lambda_request": ("AWSLambda", "USW2-Request-ARM"), "schedule": ("AWSEvents", "USW2-ScheduledInvocation"), "queue_request": ("AWSQueueService", "USW2-Requests-Tier1"),
    "s3_put": ("AmazonS3", "USW2-Requests-Tier1"), "s3_get": ("AmazonS3", "USW2-Requests-Tier2"), "s3_gb": ("AmazonS3", "USW2-TimedStorage-ByteHrs"), "cold_gb": ("AmazonS3", "USW2-TimedStorage-GIR-ByteHrs"), "to_cold": ("AmazonS3", "USW2-Requests-GIR-Tier1"),
    "log_gb": ("AmazonCloudWatch", "USW2-DataProcessing-Bytes"), "alarm": ("AmazonCloudWatch", "USW2-CW:AlarmMonitorUsage"), "image_gb": ("AmazonECR", "USW2-TimedStorage-ByteHrs"),
    "cdn_request": ("AmazonCloudFront", "US-Requests-Tier2-HTTPS"), "cdn_gb": ("AmazonCloudFront", "US-DataTransfer-Out-Bytes")}
ALWAYS_FREE = {"lambda_gb_s": 400_000, "lambda_request": 1e6, "schedule": 14e6, "queue_request": 1e6, "log_gb": 5, "alarm": 10, "cdn_request": 10e6, "cdn_gb": 1024}  # every month, for every account


def prices() -> tuple[dict, str]:
    files, out = {}, {}
    for k, (service, usage) in LIST.items():
        if service not in files:
            with urllib.request.urlopen(PRICES.format(service, "" if service == "AmazonCloudFront" else "us-west-2/"), timeout=60) as r:
                files[service] = json.load(r)
        d = files[service]
        steps = [(float(p["beginRange"]), float(p["pricePerUnit"]["USD"])) for sku, x in d["products"].items() if x["attributes"].get("usagetype") == usage for t in d["terms"]["OnDemand"].get(sku, {}).values() for p in t["priceDimensions"].values()]
        paid = sorted(s for s in steps if s[1] > 0)
        out[k] = paid[0][1]  # the first step that costs anything, which is the dearest
    return out, max(d["publicationDate"] for d in files.values())[:10]


def usage(u: dict, visits: int, months: int) -> dict[str, dict]:
    """How much of each thing a month takes, after `months` months of recording."""
    polls, gb_s = 120 * HOURS, lambda f, n: n * f["ms"] / 1000 * f["memory_mb"] / 1024
    hours, day_gb = HOURS, u["archive"]["gb_a_day"]
    calls = visits * u["visit"]["requests"]
    return {
        "recorder": {"lambda_gb_s": gb_s(u["poll"], polls) + gb_s(u["pack"], hours), "lambda_request": polls + hours, "schedule": polls + hours, "queue_request": 5 * 3 * 60 * HOURS + 3 * polls / 2,
                     "s3_put": polls + hours, "s3_get": polls + hours, "s3_gb": day_gb * DAYS, "cold_gb": day_gb * DAYS * (months - 1), "to_cold": hours, "log_gb": polls * 600 / 1e9},
        "site": {"lambda_gb_s": gb_s(u["site"], calls + 12 * HOURS), "lambda_request": calls + 12 * HOURS, "schedule": 12 * HOURS, "s3_put": 12 * HOURS + 2 * HOURS, "s3_get": 36 * HOURS, "log_gb": calls * 600 / 1e9, "image_gb": u["site"]["image_gb"],
                 "cdn_request": calls, "cdn_gb": visits * u["visit"]["kb"] / 1e6},
        "watching": {"alarm": 4}}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--visits", type=int, default=10_000, help="visits to the site a month")
    a = ap.parse_args()
    u, (price, date) = json.loads((ROOT / "bench/aws_usage.json").read_text()), prices()
    out = {"prices_of": date, "region": "us-west-2", "visits": a.visits, "note": "estimated from measured use and list prices; nothing here has been billed"}
    for months in (1, 12):
        use = usage(u, a.visits, months)
        full = {part: sum(n * price[k] for k, n in l.items()) for part, l in use.items()}
        free, less = dict(ALWAYS_FREE), {}
        for part, l in use.items():
            less[part] = 0.0
            for k, n in l.items():
                left = free.get(k, 0)
                free[k] = max(0, left - n)
                less[part] += max(0, n - left) * price[k]
        cents = lambda l: {k: round(v, 2) for k, v in l.items()} | {"total": round(sum(l.values()), 2)}
        out[f"month_{months}"] = {"list_price": cents(full), "after_what_is_always_free": cents(less)}
    out["recorder_by_item"] = {k: round(n * price[k], 3) for k, n in use["recorder"].items()}
    out["site_by_item"] = {k: round(n * price[k], 3) for k, n in use["site"].items()}
    (ROOT / "bench/aws_cost.json").write_text(json.dumps(out, indent=1) + "\n")
    print(f"Dollars a month in {out['region']}, prices of {date}, {a.visits:,} visits; measured use, nothing billed yet\n")
    print(f"{'':12s}{'month 1':>20s}{'month 12':>20s}\n{'':12s}{'list':>12s}{'to pay':>8s}{'list':>12s}{'to pay':>8s}")
    for part in ("recorder", "site", "watching", "total"):
        print(f"{part:12s}" + "".join(f"{out[f'month_{m}']['list_price'][part]:12.2f}{out[f'month_{m}']['after_what_is_always_free'][part]:8.2f}" for m in (1, 12)))


if __name__ == "__main__":
    main()
