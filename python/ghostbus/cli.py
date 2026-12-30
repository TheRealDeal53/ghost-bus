"""ghostbus <command> [args]  — one entry point for every service and job."""
from __future__ import annotations

import importlib
import sys

COMMANDS = {
    "archive": ("ghostbus.archive", "poll the GTFS-rt feeds and archive raw snapshots"),
    "ingest": ("ghostbus.ingest", "Kafka produce/consume or direct ingest into GhostDB"),
    "serve": ("ghostbus.service", "rider API + web page (ingest, prediction, explanations)"),
    "cameras": ("ghostbus.cameras", "select corridor cameras / archive anonymised snapshots"),
    "detect": ("ghostbus.detect", "detect incidents in camera snapshots"),
    "evaluate": ("ghostbus.evaluate", "replay the archive and score predictions vs the official feed"),
    "train-forecast": ("ghostbus.forecast", "train the TensorFlow residual model and export ONNX"),
    "holding": ("ghostbus.holding", "bunching simulator + learned holding policy (JAX)"),
    "agent": ("ghostbus.agent", "ask the AI helper a question (Claude, or a free local model)"),
    "mcp": ("ghostbus.mcp_server", "the site's tools as a local program, for AI assistants (stdio)"),
    "lake": ("ghostbus.lake", "export the raw archive to partitioned Parquet (data/lake)"),
    "asof": ("ghostbus.asof", "replay a route as it was at a past time, from the raw archive"),
    "geomatch": ("ghostbus.geomatch", "PostGIS map-matching with GeoPandas cross-checks"),
    "gbm": ("ghostbus.gbm", "XGBoost arrival correction: rolling validation + SHAP"),
    "grpc": ("ghostbus.grpc_server", "serve or query GhostDB over gRPC (streamed results)"),
}


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print("usage: ghostbus <command> [args]\n")
        for k, (_, d) in COMMANDS.items():
            print(f"  {k:15s} {d}")
        sys.exit(0 if len(sys.argv) < 2 else 2)
    mod = importlib.import_module(COMMANDS[sys.argv[1]][0])
    sys.argv = [f"ghostbus {sys.argv[1]}"] + sys.argv[2:]
    mod.main()


if __name__ == "__main__":
    main()
