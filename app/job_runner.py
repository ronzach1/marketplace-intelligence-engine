"""Run scanner jobs with local receipts and an optional fixture workbook."""

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import publication
import scanner
import validated as v
from complete_scan import tag_value
from history import History, run_lock, write_json
from deploy.job_trigger import DESKTOP_STARTS
from linux_credentials import CredentialError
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
        invocation = os.environ.get("INVOCATION_ID", "") if profile.get("systemd") is True else ""
        job_id = invocation if re.fullmatch(r"[a-f0-9]{32}", invocation) else uuid4().hex
        filename = f"{operation}.json" if profile.get("systemd") is True else f"{operation}-{job_id}.json"
        self.receipt = Path(profile["receipts"]) / filename
        self.local_only = local_only
        self.live = profile.get("live") is True
        self.publishes = not local_only
        self.workbook = profile.get("workbook") if self.live else profile.get("workbook", "offline_fixture_workbook")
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
        if self.profile.get("systemd") is not True:
            write_json(target, value)
            return
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as stream:
            pending = Path(stream.name)
            try:
                json.dump(scrub(value), stream)
                stream.write("\n")
                stream.flush()
                os.fchmod(stream.fileno(), 0o640)
                pending.replace(target)
            finally:
                pending.unlink(missing_ok=True)

    def update(self, **fields):
        self.result.update(fields)
        self.write_receipt(self.receipt, self.result)

    def authorize(self):
        if self.publishes and (not isinstance(self.workbook, str) or not re.fullmatch(r"[A-Za-z0-9_-]{15,150}", self.workbook)):
            raise ValueError("Configure a valid Google spreadsheet for publication")
        if self.operation not in OPERATIONS:
            raise ValueError("Unsupported scanner operation")

    def client(self, interval):
        if self.client_factory is not None:
            return self.client_factory(interval)
        if not self.live:
            raise ValueError("Offline fixture client required")
        config = scanner.read_config(Path(self.profile["scanner_config"]))
        opts = scanner.make_parser().parse_args([*OPERATIONS[self.operation], "--live"])
        return scanner.scan_client(config, opts)

    def commit_results(self, db, report, rows, lost):
        if self.local_only:
            return
        record_losses(db, rows, lost)
        if not self.result["marketplace_denied"] and publication.eligible(report):
            publication.enqueue(db, report, self.result["job_id"])

    def scanned(self, report):
        self.update(scan=report["status"].lower(), scan_finished_at=report["finished_at"], run_id=report["id"],
                    checked=report.get("coverage", {}).get("checked", 0))
        if self.operation in DESKTOP_STARTS | {"complete-scan"} and self.result["scan"] in {"complete", "partial"}:
            self.write_receipt(self.receipt.with_name("last-completed-scan.json"), self.result)

    def run(self, scan_args=None):
        self.state.mkdir(parents=True, exist_ok=True)
        locked = False
        try:
            self.authorize()
            with run_lock(self.state):
                locked = True
                if self.operation == "retry-publication":
                    config = scanner.read_config(Path(self.profile["scanner_config"]))
                    history = History(self.state)
                    try:
                        published = publication.publish_pending(self, history, config["minimum_supplier_rating"],
                                                                 config["g2a_withdrawal_fee_rate"])
                        code = 0 if published else 3
                    finally:
                        history.close()
                else:
                    args = scan_args if scan_args is not None else [
                        *OPERATIONS[self.operation], "--config", self.profile["scanner_config"],
                        "--state-dir", str(self.state), *(["--live"] if self.live else []),
                        *(["--local-only"] if self.local_only else []),
                    ]
                    code = scanner.main(args, job=self)
        except CredentialError as error:
            self.result["reason"] = error.reason
            code = 2
        except ValueError as error:
            print(scrub(str(error)), file=sys.stderr)
            code = 75 if not locked and "already running" in str(error) else 2
        publication_state = self.result["publication"]
        if self.result["marketplace_denied"]:
            outcome = "marketplace_denied"
        else:
            outcome = {0: "scan_completed", 1: "partial_scan", 3: "publication_failed", 75: "busy"}.get(code, "failed")
        if publication_state == "verified":
            outcome = "verified_results_published"
        self.update(state="finished", finished_at=v.now().isoformat(), exit_code=code, outcome=outcome)
        return code


def record_losses(db, rows, lost):
    db.execute("CREATE TABLE IF NOT EXISTS pending_job_losses (sku TEXT PRIMARY KEY, row TEXT NOT NULL)")
    db.executemany("DELETE FROM pending_job_losses WHERE sku=?", (
        (row["sku"],) for row in rows if row["status"] in v.POSITIVE and row.get("actionable", True)
    ))
    db.executemany("INSERT OR REPLACE INTO pending_job_losses VALUES(?,?)", (
        (row["sku"], json.dumps(scrub(row), default=tag_value)) for row in lost
    ))

def main():
    if len(sys.argv) != 3 or sys.argv[1] not in OPERATIONS:
        return 2
    operation, path = sys.argv[1:]
    try:
        profile = json.loads(Path(path).read_text(encoding="utf-8"))
        if profile.get("live") is not True:
            raise ValueError("Service profile requires explicit live opt-in")
        profile["systemd"] = True
        if operation == "retry-publication" and not profile.get("publish"):
            raise ValueError("Service profile has not enabled publication")
        return Job(operation, profile, local_only=profile.get("publish") is not True).run()
    except (OSError, ValueError, KeyError, TypeError):
        print('{"state":"finished","outcome":"failed","stage":"launcher_configuration"}', flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())
