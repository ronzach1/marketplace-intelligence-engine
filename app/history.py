"""SQLite history and a single-process lock for each local scanner instance."""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import validated as v
import engine
from redaction import redact, scrub


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, mode TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT NOT NULL,
    status TEXT NOT NULL, report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
    run_id TEXT NOT NULL REFERENCES runs(id), sku TEXT NOT NULL, checked_at TEXT NOT NULL,
    status TEXT NOT NULL, reason TEXT NOT NULL, evidence TEXT NOT NULL,
    PRIMARY KEY(run_id, sku)
);
CREATE INDEX IF NOT EXISTS evaluation_by_sku ON evaluations(sku, checked_at);
CREATE TABLE IF NOT EXISTS tracked (
    sku TEXT PRIMARY KEY, state TEXT NOT NULL, candidates TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    run_id TEXT NOT NULL REFERENCES runs(id), sequence INTEGER NOT NULL, audit TEXT NOT NULL,
    PRIMARY KEY(run_id, sequence)
);
CREATE TABLE IF NOT EXISTS publications (
    run_id TEXT NOT NULL REFERENCES runs(id), checked_at TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_benchmark_review (
    run_id TEXT NOT NULL REFERENCES runs(id), sku TEXT NOT NULL, candidates TEXT NOT NULL,
    PRIMARY KEY(run_id, sku)
);
CREATE TABLE IF NOT EXISTS publication_work (
    run_id TEXT PRIMARY KEY REFERENCES runs(id), marker TEXT UNIQUE NOT NULL, payload TEXT
);
"""


def encode(value, indent=None):
    return json.dumps(scrub(value), default=str, ensure_ascii=False, indent=indent)


def write_json(path, value):
    pending = path.with_suffix(".tmp")
    pending.write_text(encode(value, indent=2) + "\n", encoding="utf-8")
    pending.replace(path)


def write_json_rows(path, rows):
    """Write the same JSON array format without copying the full collection."""
    pending = path.with_suffix(".tmp")
    with pending.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write("[")
        separator = "\n"
        for row in rows:
            stream.write(separator)
            stream.write("  " + encode(row, indent=2).replace("\n", "\n  "))
            separator = ",\n"
        stream.write("]\n" if separator == "\n" else "\n]\n")
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)


def request_timing(calls):
    """Sum monotonic attempt timings. Overlapping vendor times are additive."""
    timing = {}
    fields = ("duration_ms", "pacing_ms", "retry_wait_ms")
    for call in calls:
        label = call["request"]
        total = timing.setdefault(label, dict(requests=0, measured_requests=0, **dict.fromkeys(fields, 0.0)))
        total["requests"] += 1
        if all(field in call for field in fields):
            total["measured_requests"] += 1
            for field in fields:
                total[field] += call[field]
        if "market_connection" in call:
            counts = total.setdefault("market_connections", {})
            mode = call["market_connection"]
            counts[mode] = counts.get(mode, 0) + 1
            if "market_connect_ms" in call:
                total["market_connect_ms"] = total.get("market_connect_ms", 0.0) + call["market_connect_ms"]
    for total in timing.values():
        for field in fields:
            total[field] = round(total[field], 3)
        if "market_connect_ms" in total:
            total["market_connect_ms"] = round(total["market_connect_ms"], 3)
    return timing


@contextmanager
def run_lock(directory: Path):
    path = directory / "scanner.lock"
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError("A scanner is already running in this state directory") from None
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("A scanner is already running in this state directory") from None
        yield


class History:
    def __init__(self, directory):
        self.db = sqlite3.connect(directory / "scanner.sqlite3")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def previous(self):
        return {sku: {"state": state, "candidates": json.loads(candidates)}
                for sku, state, candidates in self.db.execute("SELECT sku,state,candidates FROM tracked")}

    def last_checks(self):
        return dict(self.db.execute("SELECT sku,MAX(checked_at) FROM evaluations GROUP BY sku"))

    def pending_review(self):
        pending = {}
        for sku, candidates in self.db.execute("SELECT sku,candidates FROM pending_benchmark_review ORDER BY run_id"):
            pending.setdefault(sku, []).extend(json.loads(candidates))
        for sku, evidence in self.db.execute("""
            SELECT e.sku,e.evidence FROM evaluations e JOIN runs r ON r.id=e.run_id
            WHERE r.status IN ('COMPLETE','PARTIAL')
              AND e.status IN ('Confirmed nonpositive','STANDARD','PROMO ONLY','PROMO ENHANCED')
              AND json_extract(e.evidence,'$.selection') IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM evaluations n JOIN runs nr ON nr.id=n.run_id
                 WHERE n.sku=e.sku AND nr.status IN ('COMPLETE','PARTIAL')
                   AND json_extract(n.evidence,'$.eligibility_policy')=1
                   AND json_extract(n.evidence,'$.evaluation_complete')=1
                   AND COALESCE(json_extract(n.evidence,'$.pricing_freshness'),'')<>'stale')
            ORDER BY e.sku,e.checked_at DESC,e.run_id DESC
        """):
            if sku in pending:
                continue
            row = json.loads(evidence)
            demand = row.get("demand", {}).get("counts", {})
            if (demand.get("30", 0) < engine.MIN_SALES or demand.get("7", engine.MIN_WEEKLY_SALES) < engine.MIN_WEEKLY_SALES
                    or not row.get("valid_until") or row.get("partial_inventory") or row["demand"].get("errors")):
                continue
            try:
                row = restore_opportunity(row)
                engine.reprice_evidence(row, v.DEFAULT_WITHDRAWAL_RATE)
                if any(engine.rating_eligibility(item["rating"], engine.MIN_SUPPLIER_RATING) == "eligible"
                       and tier["valid_until"] and tier["valid_until"] > row["checked_at"]
                       and tier["status"] == v.CONFIRMED_NEGATIVE and engine.qualifying_tier(tier)
                       for item, tier in engine.tier_rows(row)):
                    pending[sku] = row["candidates"]
            except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
                continue
        return pending

    def last_verified_opportunities(self, skus):
        for sku in sorted(skus):
            for (evidence,) in self.db.execute(
                    "SELECT evidence FROM evaluations WHERE sku=? AND status IN ('STANDARD','PROMO ENHANCED','PROMO ONLY','NEAR PROFITABLE') "
                    "ORDER BY checked_at DESC,run_id DESC", (sku,)):
                row = json.loads(evidence)
                if (row.get("selection") and row.get("checked_at") and row.get("valid_until")
                        and not engine.demand_eligibility(row["demand"])):
                    yield restore_opportunity(row)
                    break

    def save(self, report, rows, calls, *, before_commit=None):
        with self.db:
            self.db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                            "finished_at=excluded.finished_at,status=excluded.status,report=excluded.report", (
                report["id"], report["mode"], report["started_at"], report["finished_at"], report["status"], encode(report)))
            for row in rows:
                self.db.execute("INSERT OR REPLACE INTO evaluations VALUES(?,?,?,?,?,?)", (
                    report["id"], row["sku"], row["checked_at"].isoformat(), row["status"], redact(row["reason"]), encode(row)))
                state = row.get("new_state")
                if state is not None:
                    self.db.execute("INSERT OR REPLACE INTO tracked VALUES(?,?,?)",
                                    (row["sku"], state, encode(row["candidates"])))
                if report["mode"] == "quick-refresh" and row.get("evaluation_complete") and row["status"] in (
                        engine.OPPORTUNITIES | {v.CONFIRMED_NEGATIVE, "Unavailable", "Demand below threshold",
                                      "Supplier rating below minimum", "Supplier rating missing"}):
                    if row.get("pricing_freshness") != "stale":
                        self.db.execute("DELETE FROM pending_benchmark_review WHERE sku=?", (row["sku"],))
            self.db.executemany("INSERT OR REPLACE INTO requests VALUES(?,?,?)",
                                ((report["id"], i, encode(call)) for i, call in enumerate(calls, 1)))
            if before_commit:
                before_commit(self.db)

    def publication(self, run_id, status, detail):
        with self.db:
            self.db.execute("INSERT INTO publications VALUES(?,?,?,?)",
                            (run_id, v.now().isoformat(), status, redact(detail)))


def restore_opportunity(row):
    """Restore the dates and numeric fields used by the workbook from saved JSON."""
    for key in ("checked_at", "valid_until"):
        row[key] = datetime.fromisoformat(row[key])
    row["demand"]["counts"] = {int(window): count for window, count in row["demand"]["counts"].items()}
    row["retail"]["market_lowest_base_eur"] = Decimal(row["retail"]["market_lowest_base_eur"])
    selected, tier = row["selection"]
    for listing in [selected, *row["listings"]]:
        if listing["rating"] is not None:
            listing["rating"] = Decimal(listing["rating"])
    for item in [tier, *(item for listing in row["listings"] for item in listing["tiers"])]:
        for key in ("cost", "current_proceeds_eur", "current_profit_eur", "current_margin_pct", "roi", "tested_base_eur"):
            if item.get(key) is not None:
                item[key] = Decimal(item[key])
        if item.get("valid_until") is not None:
            item["valid_until"] = datetime.fromisoformat(item["valid_until"])
    return row


def estimate_daily_sales(db, row):
    """Estimate arrivals using a recent weekly change and a lagged weekly rate."""
    def week(demand):
        try:
            count = demand["counts"].get(7, demand["counts"].get("7"))
            timestamp = demand["checked"].get(7, demand["checked"].get("7"))
            stamp = timestamp if isinstance(timestamp, datetime) else datetime.fromisoformat(timestamp)
            name = demand["names"].get(7, demand["names"].get("7"))
            identity = engine.marketplace_title(name, row["candidates"], row["sku"]) if name else None
            if stamp.utcoffset() is not None and type(count) is int and count >= 0 and identity:
                return stamp, count, identity
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    present = week(row["demand"])
    if present is None:
        return None
    at, count, identity = present
    observations = {}
    for blob, in db.execute("""
        SELECT e.evidence FROM evaluations e JOIN runs r ON r.id=e.run_id
        WHERE e.sku=? AND e.checked_at>=? AND r.status IN ('COMPLETE','PARTIAL')
        ORDER BY e.checked_at DESC,e.run_id DESC LIMIT 80
    """, (row["sku"], (at - timedelta(days=10)).isoformat())):
        found = week(json.loads(blob).get("demand", {}))
        if found and found[2] == identity and found[0] < at:
            observations.setdefault(found[0], set()).add(found[1])
    comparable = [stamp for stamp, values in observations.items()
                  if timedelta(hours=12) <= at - stamp <= timedelta(hours=36) and len(values) == 1]
    if not comparable:
        return None
    previous = min(comparable, key=lambda stamp: (abs(at - stamp - timedelta(days=1)), at - stamp))
    interval = at - previous
    lagged_midpoint = previous + interval / 2 - timedelta(days=7)
    lagged = min(observations, key=lambda stamp: abs(stamp - lagged_midpoint))
    if abs(lagged - lagged_midpoint) > timedelta(hours=36) or len(observations[lagged]) != 1:
        return None
    days = Decimal(str(interval.total_seconds())) / 86400
    estimate = (count - next(iter(observations[previous]))) / days + Decimal(next(iter(observations[lagged]))) / 7
    return estimate.quantize(Decimal(".1")) if estimate >= 0 else None


def apply_transitions(rows, previous):
    active, lost = [], []
    for row in rows:
        sku, status = row["sku"], row["status"]
        before = previous.get(sku, {}).get("state")
        row["previous_state"] = before
        if status in engine.OPPORTUNITIES:
            if row.get("pricing_freshness") != "stale" and row.get("evaluation_complete", True):
                row["new_state"] = "near" if status == engine.NEAR else "positive"
                active.append(row)
                if status == engine.NEAR and before == "positive":
                    lost.append(row)
            else:
                row["new_state"] = before if before in engine.TRACKED else ("near" if status == engine.NEAR else "positive")
        elif status == v.CONFIRMED_NEGATIVE:
            if row.get("pricing_freshness") == "stale" and before in engine.TRACKED:
                row["new_state"] = before
            else:
                row["new_state"] = "lost" if before in engine.TRACKED else "negative"
            if row["new_state"] == "lost" and before == "positive":
                lost.append(row)
        elif row.get("observed_status") in v.POSITIVE and before != "positive":
            # A valid positive that aged out while a long scan was running belongs in the next refresh.
            row["new_state"] = "positive"
        elif before in engine.TRACKED:
            row["new_state"] = before
    active.sort(key=lambda r: (-r["selection"][1]["current_margin_pct"], r["sku"]))
    lost.sort(key=lambda r: (r["name"].casefold(), r["sku"]))
    return active, lost
