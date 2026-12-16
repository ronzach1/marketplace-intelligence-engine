# Marketplace Intelligence Engine

A catalog and profitability scanner with resumable SQLite checkpoints, explicit quote freshness, and an independent ranked reference catalog. The offline demonstration runs the scanner against invented supplier and marketplace data so reviewers can inspect its decisions end to end.

## Run locally

Install Python 3.12 and open a terminal in the repository root. The demo, regression suite, and benchmark use the Python standard library. No package installation is required. An optional isolated environment can be created with `python -m venv .venv`. Use `.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on Linux in the commands below.

```sh
python -B scripts/run_demo.py
```

Open the printed `report.html` path. Each run writes a new directory under `demo-output/`. Use `--output PATH` to choose a different new directory. The report works offline and requires no web server. The output also contains `results.json`, saved evaluation and request audits, SQLite state, and archived checkpoints.

The first scan reads 53 generated supplier products across two pages. It discovers opportunities, applies a quantity discount only to an executable bracket, and flags an edition mismatch. The next scan reuses the structural cache and refreshes economics. It records a confirmed loss after a supplier price increase, observes an out-of-stock product and lower demand, and carries an expired quote after a fixture inventory failure. Partial results are expected in both scans. An independent marketplace SKU enters the reference catalog, and an incomplete refresh leaves the last verified view in place.

The engine uses an injected in-memory provider. The demo blocks socket creation, connection operations, and child process creation using a Python audit hook. The recorded fixture requests are in-process calls. All report data and policy values are synthetic.

## Tests and benchmark

```sh
python -B scripts/run_offline_tests.py
python -B scripts/benchmark_reference.py --runs 3
```

The regression suite includes catalog pagination and drift, demand gating, quantity tiers, incomplete and stale evidence, checkpoint resume, publication retry with a fixture workbook, and independent reference catalog backup and restoration. The benchmark generates 137 ranking pages and validates the SQLite projection, shared lock, cache reuse, and backup round-trip. See [architecture](docs/architecture.md) and [benchmark method](docs/benchmark.md).

This is a local staging project. Distribution terms and vendor adapter scope are pending review.
