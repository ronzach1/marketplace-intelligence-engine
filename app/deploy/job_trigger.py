"""Restricted SSH command for starting and inspecting a fixed scanner job."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path


JOBS = {"quick-refresh", "complete-scan", "incremental-scan", "promotion-scan", "retry-publication"}
DESKTOP_SCANS = {"quick-refresh", "incremental-scan", "promotion-scan", "complete-scan"}
DESKTOP_STARTS = (DESKTOP_SCANS - {"complete-scan"}) | {"retry-publication"}
ACTIVE = {"active", "activating", "reloading", "deactivating"}
SYSTEMCTL = "/usr/bin/systemctl"


def unit_status(unit):
    result = subprocess.run(
        [SYSTEMCTL, "show", unit, "-p", "ActiveState", "-p", "InvocationID", "-p", "ExecMainStatus", "-p", "Result"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10, check=True,
    )
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


def receipt_at(path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return None


def desktop_summary(folder, modes):
    quick = receipt_at(folder / "quick-refresh.json")
    publication = receipt_at(folder / "last-verified-publication.json")
    if publication is None and quick and quick.get("publication") == "verified":
        publication = quick
    saved = [receipt_at(folder / "last-completed-scan.json"),
             *(receipt_at(folder / f"{mode}.json") for mode in sorted(modes & DESKTOP_SCANS))]
    complete = [row for row in saved if row and row.get("scan") in {"complete", "partial"}
                and (row.get("scan_finished_at") or row.get("finished_at"))]
    latest = max(complete, key=lambda row: row.get("scan_finished_at") or row["finished_at"], default=None)
    return {"state": "summary", "last_completed_scan": latest, "last_verified_publication": publication}


def response(arguments):
    if arguments != ["operator"]:
        return 2, {"state": "rejected", "reason": "unknown_trigger"}
    prefix, receipts, allowed = "marketplace-engine", Path("/var/log/marketplace-engine-receipts"), JOBS
    words = os.environ.get("SSH_ORIGINAL_COMMAND", "").split()
    if words == ["status", "desktop-summary"]:
        return 0, desktop_summary(receipts, allowed)
    start = len(words) == 1 and words[0] in allowed
    status = len(words) == 2 and words[0] == "status" and words[1] in allowed
    if not (start or status):
        return 2, {"state": "rejected", "reason": "command_not_allowed"}
    job = words[-1]
    if start and job not in DESKTOP_STARTS:
        reason = "administrator_approval_required" if job == "complete-scan" else "operator_command_not_allowed"
        return 2, {"state": "rejected", "operation": job, "reason": reason}
    unit = f"{prefix}@{job}.service"
    facts = unit_status(unit)
    running = facts.get("ActiveState") in ACTIVE
    invocation = facts.get("InvocationID", "")
    job_id = invocation if re.fullmatch("[0-9a-f]{32}", invocation) else None
    if start:
        if running:
            return 0, {"state": "running", "operation": job, "job_id": job_id, "already_running": True}
        for other in sorted(allowed - {job}):
            if unit_status(f"{prefix}@{other}.service").get("ActiveState") in ACTIVE:
                return 2, {"state": "rejected", "operation": job, "reason": "scanner_busy", "active_operation": other}
        result = subprocess.run(
            ["/usr/bin/sudo", "-n", SYSTEMCTL, "start", unit], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
        )
        if result.returncode:
            return 2, {"state": "rejected", "operation": job, "reason": "systemd_start_failed"}
        return 0, {"state": "accepted", "operation": job}
    receipt = receipt_at(receipts / f"{job}.json")
    if running and (receipt is None or receipt.get("job_id") != job_id):
        return 0, {"state": "running", "operation": job, "job_id": job_id, "stage": "starting"}
    if facts.get("ActiveState") == "failed" and (
        receipt is None or receipt.get("state") != "finished" or (job_id and receipt.get("job_id") != job_id)
    ):
        return 0, {"state": "finished", "operation": job, "job_id": job_id,
                   "outcome": "failed", "stage": "systemd_startup_or_interruption"}
    if receipt:
        return 0, receipt
    return 0, {"state": "idle", "operation": job}


def main():
    try:
        code, data = response(sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError):
        code, data = 2, {"state": "rejected", "reason": "status_or_start_unavailable"}
    print(json.dumps(data))
    return code


if __name__ == "__main__":
    sys.exit(main())
