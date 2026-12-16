# Marketplace Intelligence Engine

A production-derived Keybin and G2A catalog and profitability scanner with resumable SQLite checkpoints, explicit quote freshness, and an independent ranked reference catalog. The credential-free demonstration uses the same scanner and approved commercial rules with generated inventory, demand, and price observations.

## Run locally

Install Python 3.12 and open a terminal in the repository root. The demo, regression suite, and benchmark use the Python standard library. No package installation is required. An optional isolated environment can be created with `python -m venv .venv`. Use `.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on Linux in the commands below.

```sh
python -B scripts/run_demo.py
```

Open the printed `report.html` path. Each run writes a new directory under `demo-output/`. Use `--output PATH` to choose a different new directory. The report works offline and requires no web server. The output also contains `results.json`, saved evaluation and request audits, SQLite state, and archived checkpoints.

The first scan reads 53 generated supplier products across two pages. It discovers opportunities, applies a quantity discount only to an executable bracket, and flags an edition mismatch. The next scan reuses the structural cache and refreshes economics. It records a confirmed loss after a supplier price increase, observes an out-of-stock product and lower demand, and carries an expired quote after a fixture inventory failure. Partial results are expected in both scans. An independent marketplace SKU enters the reference catalog, and an incomplete refresh leaves the last verified view in place.

The demo uses an injected in-memory provider and blocks socket operations and child process creation with a Python audit hook. The recorded provider requests are in-process calls. Product names, inventory, demand, and prices in the report are generated.

## Use your own integrations

[Live setup](docs/live-setup.md) covers authorized read-only vendor access, operator configuration, and opt-in Google Sheets publication. G2A uses the documented seller API. Keybin needs a request contract supplied from your account-approved documentation. Install PowerShell 7.4 or later for live Keybin reads. The Python packages in `app/requirements-sheets.txt` are optional for Google Sheets. See the [generic systemd example](deploy/systemd/README.md) and [Windows desktop](desktop/README.md).

## Tests and benchmark

```sh
python -B scripts/run_offline_tests.py
python -B scripts/benchmark_reference.py --runs 3
```

The regression suite includes catalog pagination and drift, demand gating, quantity tiers, incomplete and stale evidence, checkpoint resume, publication retry with a fixture workbook, and independent reference catalog backup and restoration. The benchmark generates 137 ranking pages and validates the SQLite projection, shared lock, cache reuse, and backup round-trip. See [architecture](docs/architecture.md) and [benchmark method](docs/benchmark.md).

This is a private staging project. Public release requires independent review, approval of the distribution terms, and review of the exact vendor integration scope.
