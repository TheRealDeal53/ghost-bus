"""Rules of the stream consumer that must hold without a broker."""
import types

import pytest

pytest.importorskip("prometheus_client")
from google.protobuf.message import DecodeError  # noqa: E402

from ghostbus import ingest  # noqa: E402


class Pipe:
    def __init__(self):
        self.dupes, self.last_header_ts, self.seen = 0, 0, []
        self.db = types.SimpleNamespace(stats=lambda: {"rows": 1, "sealed_rows": 1, "column_bytes": {"ts": 1}})

    def on_snapshot(self, vp, tu):
        if vp == b"bad":
            raise DecodeError("truncated")
        self.seen.append((vp, tu))
        return 1


def test_pairs_in_time_order_poison_set_aside_orphan_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest.store_snapshot, "__defaults__", (tmp_path,))
    m, p, pipe = ingest.metrics(), ingest.Pairer(), Pipe()
    before = m.poison._value.get(), m.orphans._value.get()
    p.add(b"1000", "tu", b"alone")                               # its positions never arrive
    p.add(b"1200", "vp", b"b"), p.add(b"1200", "tu", b"B")       # out of order
    p.add(b"1100", "vp", b"a"), p.add(b"1100", "tu", b"A")
    p.add(b"1150", "vp", b"bad"), p.add(b"1150", "tu", b"T")
    p.add(b"1210", "vp", b"waiting")                             # partner may still come
    assert p.store_ready(pipe, m) == 3
    assert pipe.seen == [(b"a", b"A"), (b"b", b"B")]
    assert (tmp_path / "vp_1150.pb").read_bytes() == b"bad"
    assert list(p.pending) == [b"1210"]
    assert (m.poison._value.get() - before[0], m.orphans._value.get() - before[1]) == (1, 1)


def test_two_services_starting_together_download_the_schedule_once(tmp_path, monkeypatch):
    """Regression: on a fresh volume the producer and the rider service read each other's half-written files."""
    import io
    import threading
    import time
    import zipfile

    import requests

    from ghostbus.gtfs_static import GTFS
    buf, calls, errors = io.BytesIO(), [], []
    with zipfile.ZipFile(buf, "w") as z:
        for n in ("trips.txt", "stop_times.txt"):
            z.writestr(n, n * 1000)

    def slow_get(*a, **k):
        calls.append(1)
        time.sleep(.1)
        return types.SimpleNamespace(content=buf.getvalue(), raise_for_status=lambda: None)

    def start():
        try:
            GTFS.download(tmp_path, only_if_missing=True)
            assert (tmp_path / "gtfs" / "stop_times.txt").stat().st_size == 14000
        except Exception as e:
            errors.append(e)

    monkeypatch.setattr(requests, "get", slow_get)
    ts = [threading.Thread(target=start) for _ in range(6)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert not errors and len(calls) == 1
