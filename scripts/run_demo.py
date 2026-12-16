"""Run two complete fixture scans and render the persisted results."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from unittest.mock import patch

from prepare_test_fixtures import prepare
from render_report import render

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import demo_fixture as fixture
import engine
from history import History, run_lock, write_json
from job_runner import Job
from reference_catalog import Catalog, configured_minimum
import validated as v


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def run_scenarios(output):
    state = output / "state"
    prepare(output)
    config_path = output / "demo-config.json"
    config = read(ROOT / "app" / "config.example.json")
    config.update(freshness_minutes=12, cost_reserve_eur="0.32", discovery_limit=32,
                  market_withdrawal_fee_rate="0.018", minimum_supplier_rating="3.85")
    write_json(config_path, config)
    scans = []
    for round_number in range(2):
        client = fixture.DemoClient(round_number)
        profile = {"state": str(state), "receipts": str(output / "receipts" / str(round_number + 1)),
                   "scanner_config": str(config_path)}
        with patch.object(v, "now", return_value=client.at):
            job = Job("complete-scan", profile, local_only=True, client_factory=lambda _: client)
            exit_code = job.run()
        if exit_code not in {0, 1}:
            raise RuntimeError(f"Unexpected scanner exit {exit_code} in scenario {round_number + 1}")
        folder = state / "runs" / job.result["run_id"]
        scans.append({**read(folder / "action.json"), "evaluations": read(folder / "evaluations.json"),
                      "audit_path": folder.relative_to(output).as_posix()})

    second = scans[-1]
    evaluations = {row["sku"]: row for row in second["evaluations"]}
    carried = next(row for row in second["active"] if row["sku"] == fixture.STALE)
    original = next(row for row in scans[0]["active"] if row["sku"] == fixture.STALE)
    loss_ids = [row["sku"] for row in second["new_losses"]]
    tier = next(row for row in second["active"] if row["sku"] == fixture.TIER)["selection"][1]
    if (second["report"]["catalog"].get("reused") is not True or carried["actionable"]
            or carried["checked_at"] != original["checked_at"] or carried["pricing_freshness"] != "stale"
            or loss_ids != [fixture.LOSS] or tier["minimum"] != 10
            or evaluations[fixture.UNAVAILABLE]["status"] != "Unavailable"
            or evaluations[fixture.DEMAND_DROP]["status"] != "Demand below threshold"
            or evaluations[fixture.STALE]["status"] != "Incomplete"):
        raise RuntimeError("Scanner results did not satisfy the synthetic scenario")

    with run_lock(state), closing(Catalog(state, writable=True)) as catalog:
        current = catalog.current()
        changes = catalog.changes()
        historical = catalog.history(fixture.REFERENCE_OLD)
        example = fixture.DemoClient(1)

        def failed_ranking(minimum):
            def unavailable(label, route, params):
                return example.respond(label, None, 503)

            return engine.read_ranked_demand(unavailable, minimum=minimum)

        try:
            catalog.refresh(configured_minimum(config), failed_ranking, lambda: example.at, force=True)
        except ValueError as error:
            rejected = str(error)
        else:
            raise RuntimeError("An incomplete reference ranking was accepted")
        if (catalog.current() != current or fixture.REFERENCE_NEW not in changes["entered"]
                or fixture.REFERENCE_OLD not in {item["sku"] for item in changes["left"]}):
            raise RuntimeError("Reference catalog did not preserve the last verified version")
    with closing(History(state)) as history:
        tracked = {sku: item["state"] for sku, item in history.previous().items()}
    return {"scans": scans, "tracking": tracked, "reference": current, "reference_changes": changes,
            "reference_history": historical, "reference_refresh_failure": rejected}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    parser.add_argument("--output", type=Path, default=ROOT / "demo-output" / stamp,
                        help="New output directory. Defaults to a timestamped directory.")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error("--output must be a new directory")
    output.parent.mkdir(parents=True, exist_ok=True)

    attempts = []
    def offline(event, _):
        if event.startswith("socket.") or event == "subprocess.Popen":
            attempts.append(event)
            raise RuntimeError(f"Offline demo attempted {event}")
    sys.addaudithook(offline)

    with tempfile.TemporaryDirectory(prefix="market-scan-") as temporary:
        built = Path(temporary)
        results = run_scenarios(built)
        if attempts:
            raise RuntimeError("Unexpected external transport attempts")
        results["network_attempts"] = len(attempts)
        write_json(built / "results.json", results)
        render(built / "report.html", results)
        with tempfile.TemporaryDirectory(prefix=".demo-", dir=output.parent) as staging:
            published = Path(staging) / "result"
            shutil.copytree(built, published)
            published.rename(output)
    print(f"Offline demo complete. External transport attempts: {len(attempts)}")
    print(output / "report.html")


if __name__ == "__main__":
    main()
