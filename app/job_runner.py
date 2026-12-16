"""Run scanner jobs with local receipts and an optional fixture workbook."""

import json
import sys
from pathlib import Path
from uuid import uuid4

import publication
import scanner
import validated as v
from complete_scan import tag_value
from history import History, run_lock, write_json
from redaction import scrub


OPERATIONS = {
    "quick-refresh": ["quick-refresh"],
    "complete-scan": ["full-scan", "--all"],
    "incremental-scan": ["full-scan"],
    "promotion-scan": ["promotion-scan"],
    "retry-publication": [],
}


class Job:
    def __init__(self, operation, profile, local_only=False, *, client_factory=None, session=None):
        self.operation = operation
        self.profile = profile
        self.state = Path(profile["state"])
        job_id = uuid4().hex
        self.receipt = Path(profile["receipts"]) / f"{operation}-{job_id}.json"
        self.local_only = local_only
        self.publishes = not local_only
        self.workbook = profile.get("workbook", "offline_fixture_workbook")
        self.selected = None
        self.client_factory = client_factory
        self.session = session
        self.result = {
            "job_id": job_id,
            "operation": operation,
            "state": "running",
            "stage": "setup",
            "scan": "not_started",
            "publication": "not_requested",
            "marketplace_denied": False,
            "run_id": None,
            "reason": None,
            "started_at": v.now().isoformat(),
        }

    def write_receipt(self, target, value):
        target.parent.mkdir(parents=True, exist_ok=True)
        write_json(target, value)

    def update(self, **fields):
        self.result.update(fields)
        self.write_receipt(self.receipt, self.result)

    def client(self, interval):
        if self.client_factory is None:
            raise ValueError("Offline fixture client required")
        return self.client_factory(interval)

    def commit_results(self, db, report, rows, lost):
        if self.local_only:
            return
        record_losses(db, rows, lost)
        if not self.result["marketplace_denied"] and publication.eligible(report):
            publication.enqueue(db, report, self.result["job_id"])

    def scanned(self, report):
        self.update(scan=report["status"].lower(), scan_finished_at=report["finished_at"], run_id=report["id"],
                    checked=report.get("coverage", {}).get("checked", 0))

    def run(self):
        self.state.mkdir(parents=True, exist_ok=True)
        locked = False
        try:
            with run_lock(self.state):
                locked = True
                if self.operation == "retry-publication":
                    config = scanner.read_config(Path(self.profile["scanner_config"]))
                    history = History(self.state)
                    try:
                        published = publication.publish_pending(self, history, config["minimum_supplier_rating"],
                                                                 config["market_withdrawal_fee_rate"])
                        code = 0 if published else 3
                    finally:
                        history.close()
                else:
                    code = scanner.main([*OPERATIONS[self.operation], "--config", self.profile["scanner_config"],
                                         "--state-dir", str(self.state)], job=self)
        except ValueError as error:
            print(str(error), file=sys.stderr)
            code = 2 if locked else 75
        self.update(state="finished", finished_at=v.now().isoformat(), exit_code=code)
        return code


def record_losses(db, rows, lost):
    db.execute("CREATE TABLE IF NOT EXISTS pending_job_losses (sku TEXT PRIMARY KEY, row TEXT NOT NULL)")
    db.executemany("DELETE FROM pending_job_losses WHERE sku=?", (
        (row["sku"],) for row in rows if row["status"] in v.POSITIVE and row.get("actionable", True)
    ))
    db.executemany("INSERT OR REPLACE INTO pending_job_losses VALUES(?,?)", (
        (row["sku"], json.dumps(scrub(row), default=tag_value)) for row in lost
    ))
