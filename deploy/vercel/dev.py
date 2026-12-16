"""Local preview: the API plus the static page on one port (Vercel does this routing in production).
  GHOSTDB_LIB=../../engine/build/libghostdb.dylib ../../.venv/bin/python dev.py
"""
import sys
from pathlib import Path

import uvicorn
from fastapi.staticfiles import StaticFiles

sys.path.insert(0, str(Path(__file__).parent / "api"))
from index import app  # noqa: E402

app.mount("/", StaticFiles(directory=Path(__file__).parent / "public", html=True), name="public")
if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8790)
