"""The same site on AWS Lambda. The Lambda Web Adapter in the container turns each event into a request to this server.

On Vercel the site's instances share what they saw today through its cache; here through the state/ folder of the bucket. The
scheduler's event, every 5 minutes, arrives as POST /events and takes the look at the buses that worker.py takes on Vercel.
"""
import gzip
import json
import os
import time

import boto3
import uvicorn

import serve  # the pages and the API on one port
import _looks as looks  # serve.py has put api/ on the path
import index


class Shared:
    """The two calls of Vercel's cache that the site uses."""

    def __init__(self):
        self.s3, self.bucket = boto3.client("s3", endpoint_url=os.environ.get("S3_URL") or None), os.environ["BUCKET"]

    def get(self, key: str):
        try:
            b = self.s3.get_object(Bucket=self.bucket, Key=f"state/{key}.json.gz")["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return None
        until, value = json.loads(gzip.decompress(b))
        return value if time.time() < until else None

    def set(self, key: str, value, options: dict) -> None:
        self.s3.put_object(Bucket=self.bucket, Key=f"state/{key}.json.gz", Body=gzip.compress(json.dumps([time.time() + options["ttl"], value], separators=(",", ":")).encode(), 6))


SHARED = Shared()
index._cache = lambda: SHARED


@serve.app.post("/events", include_in_schema=False)
def look():
    """Open to anyone, like the rest of the site: whoever calls it first in a 5-minute slot does the scheduler's work for it."""
    return {"look": looks.take(SHARED, lambda: index._fetch(index.VP_URL), time.time())}


serve.app.router.routes.insert(0, serve.app.router.routes.pop())  # before the static pages, which would answer every path
if __name__ == "__main__":
    uvicorn.run(serve.app, host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning", access_log=False)
