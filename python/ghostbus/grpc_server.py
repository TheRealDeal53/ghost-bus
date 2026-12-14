"""gRPC front end for GhostDB (proto/ghostdb.proto).

  ghostbus grpc serve --db data/ghostdb [--port 50051]
  ghostbus grpc query "SELECT route, count(*) FROM positions GROUP BY route" [--target localhost:50051]

Query results stream back in row batches; the first batch carries the column names
and the last the scan statistics (blocks skipped by the zone maps, rows scanned).
Stubs are generated from the .proto with grpc_tools (see python/ghostbus/rpc/).
"""
from __future__ import annotations

import argparse
import json
import math
import threading
from concurrent import futures

import grpc

from .db import GhostDB, GhostDBError
from .rpc import ghostdb_pb2 as pb
from .rpc import ghostdb_pb2_grpc as pbg


def _value(x) -> pb.Value:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return pb.Value(null=True)
    if isinstance(x, bool):
        return pb.Value(i=int(x))
    if isinstance(x, int):
        return pb.Value(i=x)
    if isinstance(x, float):
        return pb.Value(f=x)
    return pb.Value(s=str(x))


def _py(v: pb.Value):
    k = v.WhichOneof("v")
    return None if k in (None, "null") else getattr(v, k)


class Servicer(pbg.GhostDBServicer):
    def __init__(self, db: GhostDB):
        self.db = db
        self.lock = threading.Lock()  # one query at a time per handle; each query is itself parallel

    def Query(self, req, ctx):
        try:
            with self.lock:
                r = self.db.query(req.sql)
        except GhostDBError as e:
            ctx.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e))
        n = req.batch_rows or 1000
        s = r.stats or {}
        stats = pb.ScanStats(blocks_total=int(s.get("blocks_total", 0)), blocks_skipped=int(s.get("blocks_skipped", 0)),
                             rows_scanned=int(s.get("rows_scanned", 0)), exec_ms=float(s.get("exec_ms", 0.0)))
        chunks = range(0, max(len(r.rows), 1), n)
        for k, i in enumerate(chunks):
            yield pb.RowBatch(columns=r.columns if k == 0 else [],
                              rows=[pb.Row(values=[_value(x) for x in row]) for row in r.rows[i:i + n]],
                              stats=stats if k == len(chunks) - 1 else None)

    def Explain(self, req, ctx):
        try:
            with self.lock:
                return pb.ExplainReply(plan=self.db.explain(req.sql))
        except GhostDBError as e:
            ctx.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e))

    def Stats(self, req, ctx):
        with self.lock:
            return pb.StatsReply(json=json.dumps(self.db.stats()))


def serve(db_path: str, port: int = 50051, block: bool = True):
    db = GhostDB(db_path)
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=8),
                         options=[("grpc.max_send_message_length", 64 << 20)])
    pbg.add_GhostDBServicer_to_server(Servicer(db), server)
    bound = server.add_insecure_port(f"127.0.0.1:{port}")
    server.start()
    if block:
        server.wait_for_termination()
    return server, db, bound


def query(target: str, sql: str, batch_rows: int = 1000) -> tuple[list[str], list[tuple], dict]:
    with grpc.insecure_channel(target) as ch:
        stub = pbg.GhostDBStub(ch)
        cols, rows, stats = [], [], {}
        for b in stub.Query(pb.QueryRequest(sql=sql, batch_rows=batch_rows)):
            cols = cols or list(b.columns)
            rows.extend(tuple(_py(v) for v in r.values) for r in b.rows)
            if b.HasField("stats"):
                stats = {"blocks_total": b.stats.blocks_total, "blocks_skipped": b.stats.blocks_skipped,
                         "rows_scanned": b.stats.rows_scanned, "exec_ms": round(b.stats.exec_ms, 3)}
        return cols, rows, stats


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--db", default="data/ghostdb")
    s.add_argument("--port", type=int, default=50051)
    q = sub.add_parser("query")
    q.add_argument("sql")
    q.add_argument("--target", default="localhost:50051")
    a = ap.parse_args(argv)
    if a.cmd == "serve":
        print(f"GhostDB gRPC on 127.0.0.1:{a.port}")
        serve(a.db, a.port)
    else:
        cols, rows, stats = query(a.target, a.sql)
        print("\t".join(cols))
        for r in rows[:50]:
            print("\t".join("" if x is None else str(x) for x in r))
        print(f"({len(rows)} rows; {stats})")


if __name__ == "__main__":
    main()
