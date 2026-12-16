"""Measure the generated ranked-feed and SQLite preservation exercise."""

import argparse
import json
import platform
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from deploy.qualify_reference import exercise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")

    environment = {
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "os": platform.platform(),
        "architecture": platform.machine(),
        "processor": platform.processor() or "unreported",
    }

    def guard(event, _):
        if event.startswith("socket."):
            raise RuntimeError(f"Reference benchmark attempted {event}")

    sys.addaudithook(guard)
    durations = []
    for _ in range(args.runs):
        with tempfile.TemporaryDirectory(prefix="reference-benchmark-") as directory:
            start = time.perf_counter()
            result = exercise(Path(directory))
            durations.append(time.perf_counter() - start)
    print(json.dumps({
        **result,
        **environment,
        "seconds": [round(value, 3) for value in durations],
        "median_seconds": round(statistics.median(durations), 3),
        "sample_conditions": "fresh temporary SQLite state per sample; generated feed; no vendor or workbook network",
    }, indent=2))


if __name__ == "__main__":
    main()
