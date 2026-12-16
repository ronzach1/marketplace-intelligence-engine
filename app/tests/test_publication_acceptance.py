import copy
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import complete_scan
import engine
from history import History, apply_transitions, run_lock
from job_runner import Job, record_losses
import publication
import scanner
import sheets
from test_scanner import ApiFixture, CANDIDATE, evaluate
import validated as v


def report(run, status="PARTIAL", checked=1, unresolved=0):
    stamp = v.now().isoformat()
    return {"id": run, "started_at": stamp, "finished_at": stamp, "status": status,
            "mode": "full-scan", "coverage": {"checked": checked, "unchecked": 25,
                                             "incomplete_or_unverified": unresolved},
            "message": "Fixture", "promotions": [], "promotion_source_url": "https://www.g2a.com"}


def profile(state):
    return {"state": str(state), "receipts": str(state), "scanner_config": str(scanner.ROOT / "config.example.json"),
            "workbook": "publication_fixture_workbook", "approvals": {"marketplace": True, "production_publish": True}}


class Workbook:
    def __init__(self):
        self.marker = None
        self.writes = 0
        self.failure = None
        self.rows = {}

    def get(self, url, **_):
        if url.endswith("values:batchGet"):
            rows = [] if self.marker is None else [[f"Scanner run {self.marker} • Fixture"]]
            data = {"valueRanges": [{"range": f"'{title}'!A2", "values": rows} for title in sheets.TABS]}
        else:
            data = {"sheets": []}
        return SimpleNamespace(status_code=200, json=lambda: data, headers={})

    def post(self, url, *, json, **_):
        assert url.endswith(":batchUpdate")
        self.writes += 1
        if self.failure == "write":
            return SimpleNamespace(status_code=503, headers={})
        self.rows = [item["updateCells"]["rows"] for item in json["requests"] if "updateCells" in item]
        self.marker = self.rows[0][1]["values"][0]["userEnteredValue"]["stringValue"].split()[2]
        if self.failure == "response":
            raise OSError("response lost after commit")
        return SimpleNamespace(status_code=200, headers={})


class PublicationAcceptance(unittest.TestCase):
    def test_google_failures_are_sanitized_and_recover_newest_pending_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            history = History(state)
            job = Job("retry-publication", profile(state))
            job.authorize()
            job.write_receipt = Mock()
            workbook = Workbook()
            publisher = sheets.SheetsPublisher(job.workbook, workbook)
            try:
                old, new = report("20320407T120000000000Z"), report("20320407T130000000000Z")
                active = evaluate(ApiFixture())
                active["new_state"] = "positive"
                history.save(old, [active], [], before_commit=lambda db: (
                    record_losses(db, [active], []), publication.enqueue(db, old, "a" * 32)))
                history.save(new, [active], [], before_commit=lambda db: publication.enqueue(db, new, "b" * 32))
                token_error = sheets.GooglePublicationError("token_refresh", "invalid_grant", 400)
                denied = SimpleNamespace(status_code=403, json=lambda: {"error": {
                    "status": "PERMISSION_DENIED", "message": "PRIVATE-RESPONSE-FIXTURE"}})
                with patch.object(publication, "SheetsPublisher", return_value=publisher):
                    with patch.object(workbook, "get", side_effect=token_error):
                        self.assertFalse(publication.publish_pending(job, history, engine.MIN_SUPPLIER_RATING))
                    self.assertEqual(job.result["google_error"], token_error.diagnostic())
                    with patch.object(workbook, "get", return_value=denied):
                        self.assertFalse(publication.publish_pending(job, history, engine.MIN_SUPPLIER_RATING))
                    self.assertEqual(job.result["google_error"],
                                     {"operation": "receipt_read", "code": "PERMISSION_DENIED", "http_status": 403})
                    self.assertNotIn("PRIVATE-RESPONSE-FIXTURE", str(job.result))
                    self.assertEqual(history.db.execute("SELECT COUNT(*) FROM publication_work").fetchone(), (2,))
                    self.assertEqual(workbook.writes, 0)
                    self.assertTrue(publication.publish_pending(job, history, engine.MIN_SUPPLIER_RATING))
                    self.assertEqual((workbook.marker, workbook.writes), ("b" * 32, 1))
                    self.assertEqual(history.db.execute("SELECT COUNT(*) FROM publication_work").fetchone(), (0,))
            finally:
                history.close()

    def test_failed_loss_alert_uses_new_near_quote_and_is_delivered_once(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            history = History(state)
            job = Job("retry-publication", profile(state))
            job.authorize()
            job.write_receipt = Mock()
            workbook = Workbook()
            api = ApiFixture()
            api.cost = "12.18"
            loss = evaluate(api)
            api.cost = "12.35"
            newest = evaluate(api)
            loss["checked_at"] -= timedelta(minutes=2)
            self.assertEqual((loss["status"], newest["status"]), (engine.NEAR, engine.NEAR))

            def save(row, prior_state, sequence, marker):
                row.update(evaluation_complete=True, pricing_freshness="fresh", actionable=False)
                _, losses = apply_transitions([row], {row["sku"]: {"state": prior_state}})
                info = report(f"20320406T12000{sequence}000000Z")
                def commit(db):
                    record_losses(db, [row], losses)
                    publication.enqueue(db, info, marker)
                history.save(info, [row], [], before_commit=commit)

            try:
                with patch.object(publication, "SheetsPublisher", return_value=sheets.SheetsPublisher(job.workbook, workbook)):
                    save(loss, "positive", 1, "a" * 32)
                    workbook.failure = "write"
                    self.assertFalse(publication.publish_pending(job, history, engine.MIN_SUPPLIER_RATING))
                    save(newest, "near", 2, "b" * 32)
                    workbook.failure = None
                    self.assertTrue(publication.publish_pending(job, history, engine.MIN_SUPPLIER_RATING))
                    actions, details = workbook.rows
                    self.assertEqual(len(actions), sheets.HEADER + 2)
                    visible = actions[-1]["values"]
                    column = sheets.ACTION.index
                    self.assertIn("NO LONGER PROFITABLE", visible[column("Commission")]["userEnteredValue"]["stringValue"])
                    self.assertEqual(visible[column("Last Checked")]["userEnteredValue"]["stringValue"],
                                     sheets.timestring(newest["checked_at"]))
                    cost = visible[column("Purchase Cost (€)")]["userEnteredValue"]["numberValue"]
                    self.assertEqual(cost, float(newest["selection"][1]["cost"]))
                    self.assertEqual(cost, details[-1]["values"][7]["userEnteredValue"]["numberValue"])
                    self.assertIn("Stale", visible[column("Time Since Last Update")]["userEnteredValue"]["formulaValue"])
                    self.assertEqual(history.db.execute("SELECT COUNT(*) FROM pending_job_losses").fetchone(), (0,))
                    save(newest, "near", 3, "c" * 32)
                    self.assertTrue(publication.publish_pending(job, history, engine.MIN_SUPPLIER_RATING))
                    visible = workbook.rows[0][-1]["values"]
                    self.assertTrue(visible[column("Commission")]["userEnteredValue"]["stringValue"].startswith(engine.NEAR))
            finally:
                history.close()

    def test_four_scans_publish_committed_results_and_complete_archives_on_google_failure(self):
        for mode in ("quick-refresh", "incremental-scan", "promotion-scan", "complete-scan", "complete-error"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()):
                state = Path(folder)
                complete = mode.startswith("complete")
                operation = "complete-scan" if complete else mode
                job = Job(operation, profile(state))
                job.write_receipt = Mock()
                workbook = Workbook()
                workbook.failure = "write" if mode == "complete-error" else None

                def execute(opts, cfg, terms, state, history, job):
                    entry = evaluate(ApiFixture())
                    entry["new_state"] = "positive"
                    data = report("20320405T153000000000Z")
                    history.save(data, [entry], [], before_commit=lambda db: job.commit_results(db, data, [entry], []))
                    return data, [entry], []

                from job_runner import OPERATIONS
                job.authorize()
                with patch.object(scanner, "execute", side_effect=execute) as narrow, \
                        patch.object(complete_scan, "complete", side_effect=execute) as full, \
                        patch.object(complete_scan, "archive_checkpoint") as archive, \
                        patch.object(publication, "SheetsPublisher", return_value=sheets.SheetsPublisher(job.workbook, workbook)):
                    code = scanner.main([*OPERATIONS[operation], "--state-dir", str(state)], job=job)
                self.assertEqual(code, 3 if workbook.failure else 1)
                self.assertEqual(job.result["publication"], "failed" if workbook.failure else "verified")
                self.assertEqual(full.call_count, int(complete))
                self.assertEqual(narrow.call_count, int(not complete))
                self.assertEqual(archive.call_count, int(complete))

    def test_realistic_workbook_retries_preserve_timestamps_history_and_confirmed_losses(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()):
            state = Path(folder)
            history = History(state)
            job = Job("retry-publication", profile(state))
            job.authorize()
            job.write_receipt = Mock()
            workbook = Workbook()
            at = v.now()
            initial = evaluate(ApiFixture())
            initial["new_state"] = "positive"
            entries = []
            for index in range(399):
                row = copy.deepcopy(initial)
                row.update(sku=f"930000{index:08d}", checked_at=at - timedelta(hours=1))
                row["valid_until"] = at - timedelta(minutes=50)
                for _, tier in engine.tier_rows(row):
                    tier["valid_until"] = row["valid_until"]
                entries.append(row)
            prior = report("20320404T120000000000Z", "COMPLETE", len(entries))
            history.save(prior, entries, [])
            current = report("20320405T120000000000Z")
            fresh = copy.deepcopy(initial)
            fresh.update(sku=entries[0]["sku"])
            costly = ApiFixture()
            costly.cost = "20.00"
            loss = evaluate(costly, tracked=True)
            loss.update(sku=entries[-1]["sku"], new_state="lost")
            job.result["job_id"] = "e" * 32
            producer = Job("promotion-scan", profile(state))
            producer.result["job_id"] = job.result["job_id"]
            history.save(current, [fresh, loss], [],
                         before_commit=lambda db: producer.commit_results(db, current, [fresh, loss], [loss]))
            with patch.object(publication, "SheetsPublisher", return_value=sheets.SheetsPublisher(job.workbook, workbook)), \
                    patch.object(Job, "client", side_effect=AssertionError("Marketplace client started")):
                workbook.failure = "write"
                self.assertFalse(publication.publish_pending(job, history, engine.MIN_SUPPLIER_RATING))
                self.assertEqual(history.db.execute("SELECT count(*) FROM pending_job_losses").fetchone()[0], 1)
                workbook.failure = "response"
                self.assertFalse(publication.publish_pending(job, history, engine.MIN_SUPPLIER_RATING))
                workbook.failure = None
                self.assertTrue(publication.publish_pending(job, history, engine.MIN_SUPPLIER_RATING))
                self.assertEqual(workbook.writes, 2)
                actions, details = workbook.rows
                self.assertEqual(len(actions) - 5, 399)
                self.assertGreaterEqual(len(details) - 5, 398)
                self.assertIn("NO LONGER PROFITABLE", actions[-1]["values"][sheets.ACTION.index("Commission")]["userEnteredValue"]["stringValue"])
                carried = actions[6]["values"]
                self.assertEqual(carried[sheets.ACTION.index("Last Checked")]["userEnteredValue"]["stringValue"], sheets.timestring(at - timedelta(hours=1)))
                self.assertIn("Quote stale", carried[sheets.ACTION.index("Commission")]["userEnteredValue"]["stringValue"])
                self.assertEqual(history.db.execute(
                    "SELECT count(*) FROM publications WHERE status='VERIFIED'").fetchone()[0], 1)
                self.assertEqual(history.db.execute("SELECT count(*) FROM publication_work").fetchone()[0], 0)
                self.assertEqual(history.db.execute("SELECT count(*) FROM pending_job_losses").fetchone()[0], 0)
                with history.db:
                    publication.enqueue(history.db, prior, "d" * 32)
                self.assertTrue(publication.publish_pending(job, history, engine.MIN_SUPPLIER_RATING))
                self.assertEqual(workbook.writes, 2)
            history.close()

    def test_local_only_failed_and_unverified_runs_never_queue(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            history = History(state)
            examples = (Job("complete-scan", profile(state), local_only=True),
                        Job("incremental-scan", profile(state)), Job("promotion-scan", profile(state)))
            for job, data in zip(examples, (report("20320405T100000000000Z"), report("20320405T110000000000Z", "FAILED"),
                                            report("20320405T120000000000Z", unresolved=1)), strict=True):
                history.save(data, [], [], before_commit=lambda db: job.commit_results(db, data, [], []))
            self.assertEqual(history.db.execute("SELECT count(*) FROM publication_work").fetchone()[0], 0)
            history.close()
            retry = Job("retry-publication", profile(state))
            retry.write_receipt = Mock()
            with run_lock(state), patch.object(publication, "publish_pending") as publish, redirect_stdout(StringIO()):
                self.assertEqual(retry.run(), 75)
                publish.assert_not_called()
