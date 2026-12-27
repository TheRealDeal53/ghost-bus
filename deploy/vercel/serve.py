"""The whole site on one port: the API plus the static pages. For local work, the browser tests, and any server that is not Vercel.

  GHOSTDB_LIB=../../engine/build/libghostdb.dylib ../../.venv/bin/python serve.py [port]
"""
import os
import sys
from pathlib import Path

import uvicorn
from fastapi import Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "api"))
from index import app  # noqa: E402

import json  # noqa: E402

HEADERS = {h["key"]: h["value"] for r in json.loads((HERE / "vercel.json").read_text())["headers"] if r["source"] == "/(.*)" for h in r["headers"]}


@app.middleware("http")
async def security_headers(request: Request, call_next):  # the same ones Vercel adds, so a policy mistake shows up here first
    r = await call_next(request)
    r.headers.update(HEADERS)
    return r


def page(name: str):  # "cleanUrls" in vercel.json does this in production
    app.add_api_route(f"/{name}", lambda: FileResponse(HERE / "public" / f"{name}.html"), include_in_schema=False)


for name in ("health", "about"):
    page(name)
app.mount("/", StaticFiles(directory=HERE / "public", html=True), name="public")
if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", 8790))
    uvicorn.run(app, host=os.environ.get("HOST", "127.0.0.1"), port=port, log_level="warning", access_log=False)
