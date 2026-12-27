"""Python client for GhostDB over its C API (ctypes)."""
from __future__ import annotations

import ctypes as C
import math
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import ROOT

NULL_I32 = -(2**31)
_TYPES = {0: "null", 1: "int", 2: "float", 3: "string", 4: "time"}


class _Row(C.Structure):
    _fields_ = [("ts_ms", C.c_int64), ("vehicle", C.c_char_p), ("route", C.c_char_p), ("trip", C.c_char_p),
                ("lat", C.c_double), ("lon", C.c_double), ("speed", C.c_double), ("bearing", C.c_double),
                ("delay_s", C.c_int32), ("stop_seq", C.c_int32)]


class _QStats(C.Structure):
    _fields_ = [("blocks_total", C.c_uint64), ("blocks_skipped", C.c_uint64), ("blocks_full", C.c_uint64),
                ("buffers_scanned", C.c_uint64), ("rows_scanned", C.c_uint64), ("rows_matched", C.c_uint64),
                ("compile_ms", C.c_double), ("exec_ms", C.c_double), ("jit", C.c_int)]


class _DBStats(C.Structure):
    _fields_ = [(n, C.c_uint64) for n in ("rows", "sealed_rows", "active_rows", "blocks", "segments",
                                          "segment_file_bytes", "wal_bytes", "encoded_bytes", "raw_bytes")] + \
               [("column_bytes", C.c_uint64 * 10)]


def _find_lib() -> str:
    env = os.environ.get("GHOSTDB_LIB")
    if env:
        return env
    ext = "dylib" if sys.platform == "darwin" else "so"
    p = ROOT / "engine" / "build" / f"libghostdb.{ext}"
    if not p.exists():
        raise FileNotFoundError(f"{p} not found; build the engine: cmake -S engine -B engine/build && cmake --build engine/build")
    return str(p)


_lib = None


def lib():
    global _lib
    if _lib is None:
        L = C.CDLL(_find_lib())
        L.gdb_open.restype = C.c_void_p
        L.gdb_open.argtypes = [C.c_char_p, C.c_char_p, C.c_size_t]
        L.gdb_close.argtypes = [C.c_void_p]
        L.gdb_append.argtypes = [C.c_void_p, C.POINTER(_Row), C.c_size_t, C.c_char_p, C.c_size_t]
        L.gdb_checkpoint.argtypes = [C.c_void_p, C.c_char_p, C.c_size_t]
        L.gdb_stats.argtypes = [C.c_void_p, C.POINTER(_DBStats)]
        L.gdb_set_option.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p]
        L.gdb_query.restype = C.c_void_p
        L.gdb_query.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p, C.c_size_t]
        L.gdb_explain.restype = C.c_void_p
        L.gdb_explain.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p, C.c_size_t]
        L.gdb_free_string.argtypes = [C.c_void_p]
        L.gdb_result_nrows.restype = C.c_int64
        L.gdb_result_nrows.argtypes = [C.c_void_p]
        L.gdb_result_ncols.argtypes = [C.c_void_p]
        L.gdb_result_colname.restype = C.c_char_p
        L.gdb_result_colname.argtypes = [C.c_void_p, C.c_int]
        L.gdb_result_coltype.argtypes = [C.c_void_p, C.c_int]
        L.gdb_result_type.argtypes = [C.c_void_p, C.c_int64, C.c_int]
        L.gdb_result_int.restype = C.c_int64
        L.gdb_result_int.argtypes = [C.c_void_p, C.c_int64, C.c_int]
        L.gdb_result_float.restype = C.c_double
        L.gdb_result_float.argtypes = [C.c_void_p, C.c_int64, C.c_int]
        L.gdb_result_string.restype = C.c_char_p
        L.gdb_result_string.argtypes = [C.c_void_p, C.c_int64, C.c_int]
        L.gdb_result_column.argtypes = [C.c_void_p, C.c_int, C.POINTER(C.c_int64), C.POINTER(C.c_double), C.POINTER(C.c_uint8)]
        L.gdb_result_column.restype = None
        L.gdb_result_stats.argtypes = [C.c_void_p, C.POINTER(_QStats)]
        L.gdb_result_free.argtypes = [C.c_void_p]
        L.gdb_version.restype = C.c_char_p
        _lib = L
    return _lib


class GhostDBError(RuntimeError):
    pass


@dataclass
class Result:
    columns: list[str]
    types: list[str]
    rows: list[tuple]
    stats: dict = field(default_factory=dict)

    def dicts(self) -> list[dict]:
        return [dict(zip(self.columns, r)) for r in self.rows]

    def df(self):
        import pandas as pd

        return pd.DataFrame(self.rows, columns=self.columns)


class GhostDB:
    """Thread-safe handle: appends and queries may run concurrently."""

    def __init__(self, path: str | Path):
        err = C.create_string_buffer(512)
        self._h = lib().gdb_open(str(path).encode(), err, 512)
        if not self._h:
            raise GhostDBError(err.value.decode())
        self.path = Path(path)

    def close(self) -> None:
        if self._h:
            lib().gdb_close(self._h)
            self._h = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def append(self, rows: list[dict]) -> None:
        """rows: dicts with ts_ms, vehicle, route, trip, lat, lon, [speed, bearing, delay, stop_seq]."""
        if not rows:
            return
        arr = (_Row * len(rows))()
        keep = []  # keep encoded strings alive for the call
        for i, r in enumerate(rows):
            v, ro, t = (str(r.get(k) or "").encode() for k in ("vehicle", "route", "trip"))
            keep += [v, ro, t]
            sp, br = r.get("speed"), r.get("bearing")
            d, s = r.get("delay"), r.get("stop_seq")
            arr[i] = _Row(int(r["ts_ms"]), v, ro, t, float(r["lat"]), float(r["lon"]),
                          math.nan if sp is None else float(sp), math.nan if br is None else float(br),
                          NULL_I32 if d is None else int(d), NULL_I32 if s is None else int(s))
        err = C.create_string_buffer(512)
        if lib().gdb_append(self._h, arr, len(rows), err, 512) != 0:
            raise GhostDBError(err.value.decode())

    def checkpoint(self) -> None:
        err = C.create_string_buffer(512)
        if lib().gdb_checkpoint(self._h, err, 512) != 0:
            raise GhostDBError(err.value.decode())

    def set_option(self, key: str, value) -> None:
        if lib().gdb_set_option(self._h, key.encode(), str(value).encode()) != 0:
            raise GhostDBError(f"bad option {key}={value}")

    def stats(self) -> dict:
        s = _DBStats()
        lib().gdb_stats(self._h, C.byref(s))
        d = {k: getattr(s, k) for k, _ in _DBStats._fields_ if k != "column_bytes"}
        names = ["ts", "vehicle", "route", "trip", "lat", "lon", "speed", "bearing", "delay", "stop_seq"]
        d["column_bytes"] = dict(zip(names, list(s.column_bytes)))
        return d

    def explain(self, sql: str) -> str:
        err = C.create_string_buffer(512)
        p = lib().gdb_explain(self._h, sql.encode(), err, 512)
        if not p:
            raise GhostDBError(err.value.decode())
        s = C.string_at(p).decode()
        lib().gdb_free_string(p)
        return s

    def query(self, sql: str) -> Result:
        L = lib()
        err = C.create_string_buffer(1024)
        r = L.gdb_query(self._h, sql.encode(), err, 1024)
        if not r:
            raise GhostDBError(err.value.decode())
        try:
            nc, nr = L.gdb_result_ncols(r), L.gdb_result_nrows(r)
            cols = [L.gdb_result_colname(r, c).decode() for c in range(nc)]
            types = [_TYPES[L.gdb_result_coltype(r, c)] for c in range(nc)]
            ints, floats, kinds = (C.c_int64 * nr)(), (C.c_double * nr)(), (C.c_uint8 * nr)()
            out = []
            for c in range(nc):
                L.gdb_result_column(r, c, ints, floats, kinds)
                k = bytes(kinds)
                if types[c] == "string":
                    out.append([L.gdb_result_string(r, i, c).decode() if k[i] else None for i in range(nr)])
                else:
                    one = len(set(k)) == 1 and k[0]  # the usual case: every cell has the column's type
                    out.append(floats[:] if one == 2 else ints[:] if one else [None if t == 0 else f if t == 2 else i for t, i, f in zip(k, ints, floats)])
            rows = list(zip(*out))
            st = _QStats()
            L.gdb_result_stats(r, C.byref(st))
            return Result(cols, types, rows, {k: getattr(st, k) for k, _ in _QStats._fields_})
        finally:
            L.gdb_result_free(r)


def version() -> str:
    return lib().gdb_version().decode()
