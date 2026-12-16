"""Publish committed ledger evidence independently of scan execution."""

import json
from uuid import uuid4
import engine
import validated as v
from history import estimate_daily_sales, restore_opportunity
from sheets import SheetsPublisher
from publication_errors import PublicationError


EXCLUSIONS = {"Unavailable", "Demand below threshold", "Supplier rating below minimum",
              "Supplier rating missing", "Outside PC Steam scope"}
WITHDRAWAL_EVIDENCE_POLICY = 2
WORKBOOK_POLICY = 3


def current_policy(payload, withdrawal_rate):
    if not payload:
        return False
    report = json.loads(payload)[0]
    return (report.get("workbook_policy") == WORKBOOK_POLICY
            and report.get("withdrawal_evidence_policy") == WITHDRAWAL_EVIDENCE_POLICY
            and v.number(report.get("market_withdrawal_fee_rate")) == withdrawal_rate)


def eligible(report):
    coverage = report.get("coverage", {})
    checked = coverage.get("checked", 0)
    return (report["status"] in {"COMPLETE", "PARTIAL"} and checked > 0
            and coverage.get("incomplete_or_unverified", 0) < checked)


def enqueue(db, report, marker):
    db.execute("INSERT OR IGNORE INTO publication_work(run_id,marker) VALUES (?,?)", (report["id"], marker))


def record_failure(job, history, run_id, error):
    if isinstance(error, PublicationError):
        diagnostic = error.diagnostic()
        history.publication(run_id, "FAILED", json.dumps(diagnostic, sort_keys=True))
        job.update(publication="failed", reason=str(error), publication_error=diagnostic)
        print(json.dumps({"job_id": job.result.get("job_id"), "publication_error": diagnostic}), flush=True)
    else:
        history.publication(run_id, "FAILED", job.result["stage"])
        job.update(publication="failed", reason=job.result["stage"])
    return False


def consolidated(db, run_id, at, minimum_rating, withdrawal_rate=v.DEFAULT_WITHDRAWAL_RATE):
    rows = []
    for sku, in db.execute("SELECT sku FROM tracked WHERE state IN ('positive','near') ORDER BY sku"):
        warning = None
        for observed_run, data in db.execute(
                "SELECT e.run_id,e.evidence FROM evaluations e JOIN runs r ON r.id=e.run_id "
                "WHERE e.sku=? AND r.status IN ('COMPLETE','PARTIAL') ORDER BY e.checked_at DESC,e.run_id DESC", (sku,)):
            row = json.loads(data)
            status = row["status"]
            complete = row.get("evaluation_complete", not row.get("partial_inventory") and
                               not row.get("demand", {}).get("errors"))
            # A recent affirmative exclusion remains effective even if a subsequent check fails.
            if complete and (status in EXCLUSIONS or status == v.CONFIRMED_NEGATIVE and
                             row.get("pricing_freshness") != "stale"):
                break
            if (complete and status in engine.OPPORTUNITIES and row.get("selection") and row.get("valid_until")
                    and not engine.demand_eligibility(row["demand"])):
                row = restore_opportunity(row)
                row["listings"] = [listing for listing in row["listings"] if
                                   engine.rating_eligibility(listing["rating"], minimum_rating) == "eligible"]
                repriced = engine.reprice_evidence(row, withdrawal_rate)
                selection, qty, expiry, status, _ = engine.select_economics(row, row["checked_at"])
                if selection is None or status not in engine.OPPORTUNITIES:
                    break
                row.update(selection=selection, profitable_stock=qty, valid_until=expiry, status=status,
                           near_profitable_stock=engine.near_stock(row, row["checked_at"]))
                engine.present_evaluation(row, at)
                if warning or repriced or observed_run != run_id or row["pricing_freshness"] != "fresh":
                    row.update(actionable=False, refresh_status=warning or (
                        "Quote stale" if row["pricing_freshness"] == "stale" else
                        "Fee recalculated from earlier evidence" if repriced else "Not checked in this scan"))
                rows.append(row)
                break
            if warning is None:
                warning = status if observed_run == run_id else "Latest check unresolved"
    return sorted(rows, key=lambda row: (not row["actionable"], -row["selection"][1]["current_margin_pct"], row["sku"]))


def publish_pending(job, history, minimum_rating, withdrawal_rate=v.DEFAULT_WITHDRAWAL_RATE):
    from complete_scan import restore_value, tag_value

    db = history.db
    jobs = dict(db.execute("SELECT marker,run_id FROM publication_work ORDER BY run_id"))
    if not jobs:
        job.update(publication="nothing_pending")
        return True
    marker, run_id = next(reversed(jobs.items()))
    if db.execute("SELECT 1 FROM publications WHERE status='VERIFIED' AND run_id>=? LIMIT 1",
                  (run_id,)).fetchone():
        with db:
            db.execute("DELETE FROM publication_work WHERE run_id<=?", (run_id,))
        job.update(publication="superseded")
        return True
    job.update(run_id=run_id, stage="publication_transport", publication="attempting", reason=None, publication_error=None)

    def acknowledge(marker, run_id, prior_policy=False, replacement=None):
        payload, = db.execute("SELECT payload FROM publication_work WHERE marker=?", (marker,)).fetchone()
        if payload is None:
            raise ValueError("Unprepared publication receipt")
        _, _, losses = json.loads(payload, object_hook=restore_value)
        now = v.now().isoformat()
        with db:
            db.execute("INSERT INTO publications VALUES(?,?,?,?)",
                       (run_id, now, "VERIFIED_PRIOR_POLICY" if prior_policy else "VERIFIED", marker))
            db.executemany("DELETE FROM pending_job_losses WHERE sku=? AND row=?", losses.items())
            db.execute("DELETE FROM publication_work WHERE run_id<?" if replacement else
                       "DELETE FROM publication_work WHERE run_id<=?", (run_id,))
            if replacement:
                db.execute("UPDATE publication_work SET marker=?,payload=NULL WHERE run_id=?", (replacement, run_id))
        if prior_policy:
            return
        job.update(run_id=run_id, publication="verified", published_at=now)
        job.write_receipt(job.receipt.with_name("last-verified-publication.json"), job.result)

    try:
        publisher = SheetsPublisher(job.workbook, job.session)
        job.update(stage="sheets_read_back")
        # A lost HTTP response can leave a fully applied snapshot. Confirm before writing.
        observed = publisher.read_receipt()
        if observed in jobs:
            already = jobs[observed]
            saved, = db.execute("SELECT payload FROM publication_work WHERE marker=?", (observed,)).fetchone()
            prior_policy = not current_policy(saved, withdrawal_rate)
            replacement = uuid4().hex if prior_policy and already == run_id else None
            acknowledge(observed, already, prior_policy, replacement=replacement)
            if replacement:
                marker = replacement
            if already == run_id and not prior_policy:
                return True
            job.update(run_id=run_id, publication="attempting")
        elif observed and db.execute("SELECT 1 FROM publications WHERE status='VERIFIED' AND detail=? AND run_id>=?",
                                    (observed, run_id)).fetchone():
            with db:
                db.execute("DELETE FROM publication_work WHERE run_id<=?", (run_id,))
            job.update(publication="superseded")
            return True

        payload, = db.execute("SELECT payload FROM publication_work WHERE run_id=?", (run_id,)).fetchone()
        if payload is not None and not current_policy(payload, withdrawal_rate):
            # A marker identifies one snapshot. Never reuse a pre-fee marker for corrected economics.
            marker = uuid4().hex
            payload = None
            with db:
                db.execute("UPDATE publication_work SET marker=?,payload=NULL WHERE run_id=?", (marker, run_id))
        if payload is None:
            report_text, = db.execute("SELECT report FROM runs WHERE id=?", (run_id,)).fetchone()
            report = json.loads(report_text)
            rows = consolidated(db, run_id, v.now(), minimum_rating, withdrawal_rate)
            for row in rows:
                row["estimated_sales_24h"] = estimate_daily_sales(db, row)
            report["active_count"] = sum(row["actionable"] for row in rows)
            report["near_count"] = sum(row["status"] == engine.NEAR for row in rows)
            report["coverage"]["carried_forward"] = sum(bool(row.get("refresh_status")) for row in rows)
            report["publication_receipt"] = marker
            report["market_withdrawal_fee_rate"] = str(withdrawal_rate)
            report["withdrawal_evidence_policy"] = WITHDRAWAL_EVIDENCE_POLICY
            report["workbook_policy"] = WORKBOOK_POLICY
            losses = dict(db.execute("SELECT sku,row FROM pending_job_losses ORDER BY sku"))
            # Never render a SKU both active and lost.
            visible = {row["sku"] for row in rows if row["status"] in v.POSITIVE}
            losses = {sku: val for sku, val in losses.items()
                      if sku not in visible and loss_for_publication(val, withdrawal_rate, restore_value)}
            payload = json.dumps([report, rows, losses], default=tag_value)
            with db:
                db.execute("UPDATE publication_work SET payload=? WHERE run_id=?", (payload, run_id))
        report, rows, losses = json.loads(payload, object_hook=restore_value)
        loss_rows = [loss_for_publication(data, withdrawal_rate, restore_value) for data in losses.values()]
        for row in [*rows, *loss_rows]:
            row["demand"]["counts"] = {int(day): value for day, value in row["demand"]["counts"].items()}
        for row in rows:
            if row["valid_until"] <= v.now():
                row.update(actionable=False, refresh_status=row.get("refresh_status") or "Quote stale")
        report["active_count"] = sum(row["actionable"] for row in rows)
        report["coverage"]["carried_forward"] = sum(bool(row.get("refresh_status")) for row in rows)
        job.update(stage="sheets_write")
        publisher.publish(report, rows, loss_rows, attempts=1)
        job.update(stage="sheets_read_back")
        publisher.verify_receipt(marker)
        acknowledge(marker, run_id)
        return True
    except Exception as error:
        return record_failure(job, history, run_id, error)


def loss_for_publication(data, withdrawal_rate, restore_value):
    row = json.loads(data, object_hook=restore_value)
    if engine.reprice_evidence(row, withdrawal_rate):
        selection, _, expiry, status, _ = engine.select_economics(row, row["checked_at"])
        if status not in {v.CONFIRMED_NEGATIVE, engine.NEAR} or selection is None:
            return None
        row.update(selection=selection, profitable_stock=0, valid_until=expiry)
    return row
