import os
import sys
from pathlib import Path

import pytest

# The database as built on this machine. Without this the site's code picks its Linux build, and on a Mac every later test inherits it.
LIB = Path(__file__).resolve().parents[2] / "engine" / "build" / f"libghostdb.{'dylib' if sys.platform == 'darwin' else 'so'}"
if LIB.exists():
    os.environ.setdefault("GHOSTDB_LIB", str(LIB))


@pytest.fixture
def w(monkeypatch):
    from world import patched
    return patched(monkeypatch)
