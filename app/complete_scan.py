"""Resumable orchestration for the existing V1 complete catalog scan."""

import argparse
import gzip
import hashlib
import json
import os
import queue
import subprocess
import re
import sqlite3
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import engine as e
import validated as v
from history import History, apply_transitions, encode, request_timing, run_lock, write_json, write_json_rows
from redaction import redact, scrub
from reference_catalog import Catalog, configured_minimum
from suppliers import Keybin, bulk_metrics, catalog_entry, catalog_hints, marketplace_title, read_catalog, recent_catalog


class Checkpoint:
    def __init__(self, folder, config):
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(folder / "complete-scan.sqlite3")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS pages (page INTEGER PRIMARY KEY, total INTEGER NOT NULL,
                ids TEXT NOT NULL, collected_at TEXT NOT NULL, counts TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS catalog_items (id TEXT PRIMARY KEY, page INTEGER NOT NULL, entry TEXT);
            CREATE TABLE IF NOT EXISTS candidates (sku TEXT PRIMARY KEY, position INTEGER NOT NULL, entries TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS evaluations (sku TEXT PRIMARY KEY, evidence TEXT NOT NULL, status TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS rechecks (sku TEXT PRIMARY KEY, evidence TEXT NOT NULL, status TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS requests (sequence INTEGER PRIMARY KEY, phase TEXT NOT NULL, detail TEXT NOT NULL);
        """)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = FULL")
        if config is None:
            if self.get("options") is None:
                raise ValueError("Missing saved Complete Scan options")
            return
        self.options = {key: str(config[key]) for key in ("cost_reserve_eur", "freshness_minutes",
                                                         "request_interval_seconds", "minimum_supplier_rating",
                                                         "g2a_withdrawal_fee_rate")}
        self.options["eligibility_policy"] = [e.MIN_SALES, e.MIN_WEEKLY_SALES, str(e.MIN_MARGIN)]
        self.options["seller_filter"] = hashlib.sha256(encode(sorted(config.get("own_seller_names", ()))).encode()).hexdigest()
        self.options["inputs"] = {
            key: input_digest(config.get(key))
            for key in ("catalog_seed", "panel_csv", "archive_csv", "promotion_csv", "keybin_contract")
        }
        self.options["inputs"]["bulk_csvs"] = [input_digest(path) for path in config.get("bulk_csvs", ())]
        if self.get("options") is None:
            started = v.now()
            with self.db:
                self.set("options", self.options)
                self.set("started", started.isoformat())
                self.set("id", started.strftime("%Y%m%dT%H%M%S%fZ"))
        elif self.get("options") != self.options:
            raise ValueError("Complete-scan options changed. Resume with the original configuration.")

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, encode(value)))

    def audit(self, client, phase):
        if hasattr(client, "take_calls"):
            calls = client.take_calls()
        else:
            calls, client.calls = client.calls, []
        self.db.executemany("INSERT INTO requests(phase,detail) VALUES (?,?)",
                            ((phase, encode(call)) for call in calls))

    def save_row(self, phase, row):
        statement = ("INSERT OR REPLACE INTO evaluations VALUES (?,?,?)" if phase == "discovery" else
                     "INSERT OR REPLACE INTO rechecks VALUES (?,?,?)")
        self.db.execute(statement, (row["sku"], json.dumps(scrub(row), default=tag_value), row["status"]))

    def rows(self, phase, sku=None):
        query = "SELECT evidence FROM evaluations" if phase == "discovery" else "SELECT evidence FROM rechecks"
        params = () if sku is None else (sku,)
        if params:
            query += " WHERE sku=?"
        for (text,) in self.db.execute(query, params):
            row = json.loads(text, object_hook=restore_value)
            for key in ("counts", "names", "checked", "states"):
                row["demand"][key] = {int(day): value for day, value in row["demand"].get(key, {}).items()}
            yield row

    def calls(self):
        for phase, item in self.db.execute("SELECT phase,detail FROM requests ORDER BY sequence"):
            yield {**json.loads(item), "phase": phase}

    def discovered(self):
        marks = ",".join("?" for _ in e.OPPORTUNITIES)
        return {sku for (sku,) in self.db.execute(
            f"SELECT sku FROM evaluations WHERE status IN ({marks})", tuple(e.OPPORTUNITIES))}


def input_digest(path):
    """Validate resume inputs by contents without storing account-local paths."""
    if path is None:
        return None
    try:
        with Path(path).open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return None


class KeybinStream:
    """Reuse the established PowerShell transport and its connection during long read-only runs."""

    def __init__(self, client):
        self.client = client
        self.process = None

    def __call__(self, args):
        if self.process is None:
            self.process = subprocess.Popen(
                [self.client.pwsh, "-NoProfile", "-NonInteractive", "-File", str(v.ROOT / "keybin-read.ps1"), "-Stream"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8",
                env={key: value for key, value in os.environ.items() if key.upper() not in v.CREDENTIAL_NAMES},
            )
            self.output = queue.Queue()
            process, output = self.process, self.output

            def capture():
                try:
                    for line in process.stdout:
                        output.put(line)
                except (OSError, ValueError):
                    # Text decoding errors can render part of a subprocess response.
                    pass
                finally:
                    output.put(None)

            threading.Thread(target=capture, daemon=True).start()
        try:
            self.process.stdin.write(json.dumps({**args, "token": self.client.keybin}) + "\n")
            self.process.stdin.flush()
            text = self.output.get(timeout=36)
            if text is None:
                raise OSError("Keybin reader ended")
            return text
        except (OSError, queue.Empty):
            self.close()
            raise OSError("Keybin streaming transport unavailable") from None

    def close(self):
        process, self.process = self.process, None
        if process is None:
            return
        try:
            if process.poll() is None:
                process.kill()
            process.wait()
        finally:
            # Closing a text pipe can flush data after a failed write.
            for pipe in (process.stdin, process.stdout):
                with suppress(OSError):
                    pipe.close()


class VendorReads:
    """Overlap Keybin with Market while keeping each provider's V1 request pacing serial."""

    def __init__(self, client):
        self.client = client
        self.denied = client.denied
        self.own_sellers = getattr(client, "own_sellers", set())
        self.supplier_lock = threading.Lock()
        self.market_lock = threading.Lock()

    def keybin_product(self, product_id):
        with self.supplier_lock:
            return self.client.keybin_product(product_id)

    def get(self, label, path, params):
        with self.market_lock:
            return self.client.get(label, path, params)

    def take_calls(self):
        return self.client.take_calls()


def tag_value(value):
    if isinstance(value, datetime):
        return {"__v1_datetime__": value.isoformat()}
    if isinstance(value, Decimal):
        return {"__v1_decimal__": str(value)}
    raise TypeError(f"Unexpected checkpoint value type {type(value).__name__}")


def restore_value(value):
    if set(value) == {"__v1_datetime__"}:
        return datetime.fromisoformat(value["__v1_datetime__"])
    if set(value) == {"__v1_decimal__"}:
        return Decimal(value["__v1_decimal__"])
    return value


def validate_page(body, page):
    data = v.obj(body).get("data")
    total = v.obj(body).get("total")
    if (type(total) is not int or total < 1 or body.get("take") != 50 or body.get("page") != page
            or not isinstance(data, list) or len(data) != min(50, max(0, total - (page - 1) * 50))):
        raise ValueError(f"Keybin catalog page {page} has inconsistent pagination")
    ids = [v.obj(item).get("id") for item in data]
    if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
        raise ValueError(f"Keybin catalog page {page} contains missing or duplicate product IDs")
    return data, ids, total


def catalog_metrics(config, state):
    source = state / "catalog.json.gz"
    try:
        old = read_catalog(source) if source.is_file() else None
    except (OSError, EOFError, ValueError):
        old = None
    if not isinstance(old, dict) or not isinstance(old.get("entries"), list):
        old = read_catalog(config["catalog_seed"])
    if config["bulk_csvs"]:
        return old, bulk_metrics(config["bulk_csvs"])
    return old, catalog_hints(old)


def fetch_catalog_page(client, work, page):
    body, status, at = client.keybin_page(page)
    with work.db:
        work.audit(client, "catalog")
    if status != 200:
        raise ValueError(f"Keybin catalog request paused at page {page} ({status})")
    data, ids, total = validate_page(body, page)
    return data, ids, total, at


def rewind_catalog(client, work, suspect):
    """Retain the prefix ending at the last matching page before a detected shift."""
    lo, hi = 0, suspect
    while hi - lo > 1:
        page = (lo + hi) // 2
        _, ids, _, _ = fetch_catalog_page(client, work, page)
        saved = work.db.execute("SELECT ids FROM pages WHERE page=?", (page,)).fetchone()
        if saved and json.loads(saved[0]) == ids:
            lo = page
        else:
            hi = page
    with work.db:
        work.db.execute("DELETE FROM catalog_items WHERE page>=?", (hi,))
        work.db.execute("DELETE FROM pages WHERE page>=?", (hi,))
        events = work.get("catalog_rewinds", [])
        work.set("catalog_rewinds", [*events, {"from_page": hi, "at": v.now().isoformat()}])
    print(f"Keybin page boundary verified through {lo:,}; rebuilding from page {hi:,}.", flush=True)
    return hi


def collect_catalog(client, config, state, work, force=False):
    target = work.folder / "catalog.json.gz"
    if work.get("catalog_finished") and target.is_file():
        return read_catalog(target)
    if not force and not work.db.execute("SELECT 1 FROM pages LIMIT 1").fetchone():
        cached = recent_catalog(state / "catalog.json.gz", config.get("catalog_max_age_hours", 720), v.now())
        if cached is not None:
            cached["reused"] = True
            save_catalog(target, cached)
            with work.db:
                work.set("catalog_finished", cached["observed_at"])
            return cached
    old, metrics = catalog_metrics(config, state)
    previous = {(row["supplier_id"], row["g2a_id"]): row for row in old["entries"]}
    last = work.db.execute("SELECT page,ids,total FROM pages ORDER BY page DESC LIMIT 1").fetchone()
    page = 1 if last is None else last[0]
    first = True
    previous_total = last[2] if last else None
    rewinds = 0

    def recover(suspect):
        nonlocal rewinds
        if rewinds >= 3:
            raise ValueError("Keybin catalog is shifting repeatedly. Saved boundaries retained for resume.")
        rewinds += 1
        return rewind_catalog(client, work, suspect)

    while page <= 10000:
        products, ids, total, at = fetch_catalog_page(client, work, page)
        if first and last is not None:
            saved_ids = json.loads(last[1])
            if ids[:len(saved_ids)] != saved_ids:
                page = recover(page)
                previous_total = total
                first = False
                continue
        elif page > 1 and previous_total is not None and total != previous_total:
            anchor = work.db.execute("SELECT ids FROM pages WHERE page=?", (page - 1,)).fetchone()
            _, current_ids, _, _ = fetch_catalog_page(client, work, page - 1)
            if not anchor or json.loads(anchor[0]) != current_ids:
                page = recover(page - 1)
                previous_total = total
                continue
        first = False
        previous_total = total
        counts, entries = Counter(), []
        for product in products:
            item = catalog_entry(product, metrics, counts)
            if item:
                prior = previous.get((item["supplier_id"], item["g2a_id"]))
                if prior is None:
                    item["supply_change"] = "new_mapping"
                elif prior.get("supplier_hint") is None and item["supplier_hint"] is not None:
                    item["supply_change"] = "restocked"
                if item.get("supply_change"):
                    counts[item["supply_change"]] += 1
            entries.append((product["id"], page, encode(item) if item else None))
        try:
            with work.db:
                work.db.execute("DELETE FROM catalog_items WHERE page=?", (page,))
                work.db.executemany("INSERT INTO catalog_items VALUES (?,?,?)", entries)
                work.db.execute("INSERT OR REPLACE INTO pages VALUES (?,?,?,?,?)",
                                (page, total, encode(ids), at.isoformat(), encode(counts)))
        except sqlite3.IntegrityError:
            placeholders = ",".join("?" for _ in ids)
            overlap = work.db.execute(f"SELECT MIN(page) FROM catalog_items WHERE id IN ({placeholders})", ids).fetchone()[0]
            if overlap is None or overlap >= page:
                raise ValueError(f"Keybin catalog checkpoint conflict at page {page}") from None
            page = recover(overlap)
            continue
        if page == 1 or page % 50 == 0:
            print(f"Keybin catalog {page}/{(total + 49) // 50} pages saved ({total:,} reported products)", flush=True)
        if page * 50 >= total:
            break
        page += 1
    else:
        raise ValueError("Keybin catalog exceeded the existing page limit")
    seen = work.db.execute("SELECT COUNT(*) FROM catalog_items").fetchone()[0]
    if seen != total:
        raise ValueError(f"Keybin catalog lists {total:,} products but the checkpoint has {seen:,} unique IDs")
    counts = Counter()
    for (text,) in work.db.execute("SELECT counts FROM pages"):
        counts.update(json.loads(text))
    entries = [json.loads(text) for (text,) in work.db.execute(
        "SELECT entry FROM catalog_items WHERE entry IS NOT NULL ORDER BY page,id")]
    counts["removed_mappings"] = len(previous.keys() - {(row["supplier_id"], row["g2a_id"]) for row in entries})
    data = {"source": "Live Keybin catalog + saved Market bulk hints", "observed_at": at.isoformat(),
            "coverage": dict(counts), "pagination_rewinds": work.get("catalog_rewinds", []), "entries": entries}
    for path in (target, state / "catalog.json.gz"):
        save_catalog(path, data)
    with work.db:
        work.set("catalog_finished", at.isoformat())
    print(f"Keybin catalog complete: {seen:,} unique supplier products, {len(data['entries']):,} mapped Steam entries", flush=True)
    return data


def save_catalog(path, data):
    pending = path.with_suffix(".tmp")
    with gzip.open(pending, "wt", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
    pending.replace(path)


def prepare_candidates(work, catalog, terms, previous, history, archive):
    if work.get("queue_ready"):
        return
    # Keep every mapping for coverage. Live Market names take precedence over archived titles.
    selected, unchecked, _ = e.grouped_candidates(catalog, terms, "full-scan", previous, history.last_checks(),
                                                   archive, None, include_unrecognized=True)
    if unchecked:
        raise ValueError("Complete-scan candidate queue excluded some direct mappings")
    with work.db:
        work.db.executemany("INSERT INTO candidates VALUES (?,?,?)", ((sku, i, encode(entries))
                            for i, (sku, entries) in enumerate(selected)))
        work.set("queue_ready", True)
        work.set("queue_count", len(selected))


def save_reference_ranking(work, config):
    try:
        ranked = work.get("reference_ranking")
        if ranked is None:
            return
        if ranked["duplicates"]:
            print("Reference catalog coverage unresolved due to duplicate ranked SKUs.", file=sys.stderr)
            with work.db:
                work.db.execute("DELETE FROM settings WHERE key='reference_ranking'")
            return
        minimum = configured_minimum(config)
        with closing(Catalog(work.folder.parent, writable=True)) as catalog:
            catalog.record(ranked, "complete_scan", minimum, v.now())
        with work.db:
            work.db.execute("DELETE FROM settings WHERE key='reference_ranking'")
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        print("Reference catalog update unavailable. Its last valid version remains in use.", file=sys.stderr)


def prepare_ranked_demand(work, client, pending, config):
    save_reference_ranking(work, config)
    if not pending:
        return None
    ranked = work.get("ranked_demand")
    if ranked and timedelta(0) <= v.now() - datetime.fromisoformat(ranked["at"]) <= timedelta(hours=1):
        return ranked
    raw = e.read_ranked_demand(client.get)
    ranked = e.ranked_for_ids(raw, {sku for sku, in work.db.execute("SELECT sku FROM candidates")})
    with work.db:
        work.audit(client, "ranked_demand")
        work.set("ranked_demand_summary", {key: value for key, value in ranked.items() if key != "rows"})
        if "error" not in ranked:
            work.set("ranked_demand", ranked)
            work.set("reference_ranking", raw)
    del raw
    save_reference_ranking(work, config)
    if client.denied:
        raise ValueError("Ranked demand paused after provider access was denied")
    return ranked


def scan_phase(work, client, config, terms, previous, queue, phase, total, done=0, workers=1, ranked=None):
    supplier = Keybin(client)
    freshness = timedelta(minutes=config["freshness_minutes"])
    tracked = {sku for sku, state in previous.items() if state["state"] in e.TRACKED}
    at = v.now()
    priority = tracked | {sku for sku, entries in queue if v.promo_active(terms.get(sku), at)
                          or any(entry.get("supply_change") or (v.number(entry.get("archived_30d")) or 0) >= e.MIN_SALES
                                 for entry in entries)}
    fallback = {}
    ranked_input = phase == "discovery" and ranked and "error" not in ranked
    weekly = {}
    if ranked_input:
        missing = [sku for sku, _ in queue if sku in priority and sku not in ranked["rows"]]
        for offset in range(0, len(missing), e.DEMAND_BATCH_SIZE):
            batch = e.demand_batch(client, missing[offset:offset + e.DEMAND_BATCH_SIZE], windows=(30,))
            with work.db:
                work.audit(client, "demand_fallback")
            if client.denied or any(30 not in entry["checked"] for entry in batch.values()):
                raise ValueError("Discovery paused while verifying targeted 30-day demand")
            fallback.update(batch)
        # Pack weekly lookups across the ranked survivors, regardless of their
        # position in the catalog pricing queue.
        monthly = {**ranked["rows"], **{sku: (value["counts"].get(30), value["names"].get(30))
                                         for sku, value in fallback.items()}}
        weekly_ids = []
        for sku, entries in queue:
            sales, name = monthly.get(sku, (None, None))
            if sku not in tracked and sales is not None and sales >= e.MIN_SALES and marketplace_title(name, entries, sku):
                weekly_ids.append(sku)
        for offset in range(0, len(weekly_ids), e.DEMAND_BATCH_SIZE):
            weekly.update(e.demand_batch(client, weekly_ids[offset:offset + e.DEMAND_BATCH_SIZE], windows=(7,)))
            with work.db:
                work.audit(client, "weekly_demand")
            if client.denied:
                raise ValueError("Discovery paused while verifying weekly demand")

    def evaluate(sku, entries, demand):
        g2a_name = demand["names"].get(30)
        if phase == "discovery" and sku in tracked:
            row = {"sku": sku, "name": g2a_name or sku, "candidates": entries, "demand": demand,
                   "status": "Deferred to final recheck", "reason": "Previously tracked opportunity",
                   "supplier_checks": [], "listings": []}
        elif phase == "discovery" and g2a_name and not marketplace_title(g2a_name, entries, sku):
            row = {"sku": sku, "name": g2a_name, "candidates": entries, "demand": demand,
                   "status": "Outside PC Steam scope", "reason": "Live Market title falls outside the established Steam key scope",
                   "supplier_checks": [], "listings": []}
        else:
            row = e.evaluate(client, {supplier.name: supplier}, sku, entries, demand, terms.get(sku),
                             config["cost_reserve_eur"], freshness, tracked=sku in tracked or phase == "recheck",
                             minimum_supplier_rating=config["minimum_supplier_rating"],
                             withdrawal_rate=config["g2a_withdrawal_fee_rate"])
        return {**row, "checked_at": v.now(), "observed_status": row["status"]}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for offset in range(0, len(queue), e.DEMAND_BATCH_SIZE):
            chunk = queue[offset:offset + e.DEMAND_BATCH_SIZE]
            ids = [sku for sku, _ in chunk]
            inputs = e.discovery_demand(client, ids, ranked if phase == "discovery" else None)
            inputs.update({sku: fallback[sku] for sku in ids if sku in fallback})
            if ranked_input:
                for sku in ids:
                    if sku in weekly:
                        e.merge_demand(inputs[sku], weekly[sku])
            else:
                e.add_weekly_demand(client, inputs, [sku for sku in ids if phase != "discovery" or sku not in tracked])
            for sku, entry in inputs.items():
                entry["source"] = ("filtered_fallback" if sku in fallback else
                                   "ranked" if ranked_input else "filtered")
            with work.db:
                work.audit(client, phase)
            if client.denied or any(30 not in row["checked"] for row in inputs.values()):
                raise ValueError(f"{phase.title()} paused after {done:,} of {total:,}. Live demand or provider access is unavailable.")
            pending = [pool.submit(evaluate, sku, entries, inputs[sku]) for sku, entries in chunk]
            for future in pending:
                row = future.result()
                with work.db:
                    work.audit(client, phase)
                    if not client.denied:
                        work.save_row(phase, row)
                if client.denied:
                    raise ValueError(f"{phase.title()} paused at {done:,} of {total:,}. A provider stopped accepting requests.")
                done += 1
                if done == 1 or done % (100 if phase == "discovery" else 25) == 0 or done == total:
                    print(f"{phase.title()} checkpoint: {done:,}/{total:,}", flush=True)


def complete(opts, config, terms, state, history, job=None):
    import scanner

    work = Checkpoint(state / "complete-scan", config)
    client = transport = None
    try:
        seal = work.get("marketplace_finished")
        if seal:
            if job:
                job.update(stage="archive_and_commit", marketplace_denied=seal["marketplace_denied"])
            result = finalize(work, history, seal, job=job)
            if job:
                job.scanned(result[0])
            return result
        before = work.get("previous")
        if before is None:
            before = history.previous()
            with work.db:
                work.set("previous", before)
        if job:
            client = job.client(config["request_interval_seconds"])
            job.update(stage="structural_catalog")
        else:
            client = scanner.scan_client(config, opts)
        if isinstance(client, v.Client):
            transport = KeybinStream(client)
            client.keybin_transport = transport
        catalog = collect_catalog(client, config, state, work, force=opts.refresh_catalog)
        if job:
            job.update(stage="marketplace_preflight")
        probe = scanner.probe_product(config, live=opts.live)
        preflight = e.preflight(client, Keybin(client), probe)
        with work.db:
            work.audit(client, "preflight")
            work.set("preflight", preflight)
        if not all(check["ok"] for check in preflight.values()):
            raise ValueError("Complete-scan preflight failed. Checkpoint retained.")
        prepare_candidates(work, catalog, terms, before, history,
                           scanner.archive_priorities(config.get("archive_csv", scanner.ARCHIVE)))
        pending = [(sku, json.loads(entries)) for sku, entries in work.db.execute(
            "SELECT c.sku,c.entries FROM candidates c LEFT JOIN evaluations d ON d.sku=c.sku "
            "WHERE d.sku IS NULL ORDER BY c.position")]
        total = work.get("queue_count")
        vendors = VendorReads(client)
        if job:
            job.update(stage="ranked_demand")
        ranked = prepare_ranked_demand(work, vendors, pending, config)
        if job:
            job.update(stage="discovery_pricing")
        scan_phase(work, vendors, config, terms, before, pending, "discovery", total, total - len(pending),
                   workers=3, ranked=ranked)
        del pending, ranked
        catalog_metadata = {key: value for key, value in catalog.items() if key != "entries"}
        del catalog

        discovered = work.discovered()
        prior = {sku for sku, data in before.items() if data["state"] in e.TRACKED}
        final_ids = sorted(discovered | prior, key=lambda sku: (sku not in prior, sku))
        final_start = v.now()
        cutoff = final_start - timedelta(minutes=config["freshness_minutes"])
        fresh = {row["sku"] for row in work.rows("recheck") if row["checked_at"] > cutoff and
                 not row.get("partial_inventory") and not row["demand"]["errors"] and
                 (row.get("valid_until") and row["valid_until"] > final_start or
                  row["status"] in {"Unavailable", "Demand below threshold"})}
        recheck_queue = [(sku, next(work.rows("discovery", sku), {}).get("candidates") or before[sku]["candidates"])
                         for sku in final_ids if sku not in fresh]
        print(f"Discovery complete: {total:,} candidates checked, {len(discovered):,} profitable at first check. Rechecking {len(recheck_queue):,} products.", flush=True)
        if job:
            job.update(stage="final_recheck")
        scan_phase(work, vendors, config, terms, before, recheck_queue, "recheck", len(final_ids),
                   len(final_ids) - len(recheck_queue), workers=3)
        positives = [row for row in work.rows("recheck") if row["status"] in e.OPPORTUNITIES
                     and row.get("valid_until") and row["valid_until"] > v.now()]
        if job:
            job.update(stage="display_demand")
        e.display_demand(vendors, positives)
        finished = v.now()
        seal = {"finished_at": finished.isoformat(), "catalog": catalog_metadata,
                "promotions": scanner.promotion_windows(terms, finished),
                "promotion_source_url": config["promotion_source_url"],
                "marketplace_denied": v.has_access_denial(client)}
        with work.db:
            work.audit(vendors, "display_demand")
            for row in positives:
                work.save_row("recheck", row)
            work.set("marketplace_finished", seal)
        if job:
            job.update(stage="archive_and_commit", marketplace_denied=seal["marketplace_denied"])
        result = finalize(work, history, seal, job=job)
        if job:
            job.scanned(result[0])
        return result
    finally:
        if transport is not None:
            transport.close()
        if job and client and client.denied:
            job.update(marketplace_denied=v.has_access_denial(client))
        with work.db:
            if client:
                client.close_g2a()
                work.audit(client, "interrupted")
        work.db.close()


def finalize(work, history, seal, *, job=None, record_losses=None):
    import scanner

    run_id = work.get("id")
    run_folder = work.folder.parent / "runs" / run_id
    committed = history.db.execute("SELECT report FROM runs WHERE id=?", (run_id,)).fetchone()
    if committed:
        action = work.get("finalized_action")
        if action is None:
            raise ValueError("Ledger contains this run but its prepared action snapshot is missing")
        report = json.loads(committed[0])
        if report != action["report"]:
            raise ValueError("Committed run does not match the prepared action snapshot")
        # Dates and Decimal values are required by the normal workbook renderer.
        typed = json.loads(action["typed_rows"], object_hook=restore_value)
        print(f"Complete Scan {run_id} is already committed.", flush=True)
        return report, typed["active"], typed["new_losses"]

    before = work.get("previous")
    finished = datetime.fromisoformat(seal["finished_at"])
    refreshed = [e.present_evaluation(row, finished) for row in work.rows("recheck")]
    by_sku = {row["sku"]: row for row in refreshed}
    stale = sum(row["status"] in v.POSITIVE and row["pricing_freshness"] == "stale" for row in refreshed)
    active, lost = apply_transitions(refreshed, before)
    rating = v.number(work.get("options", {}).get("minimum_supplier_rating"))
    if rating is None:
        # Legacy offline recovery reproduces the saved policy and quote snapshot.
        carried = scanner.carry_prior_opportunities(refreshed, history, finished, None)
    else:
        rate = v.number(work.get("options", {}).get("g2a_withdrawal_fee_rate"))
        carried = scanner.carry_prior_opportunities(refreshed, history, finished, rating, rate)

    def discovery_rows():
        for row in work.rows("discovery"):
            yield e.present_evaluation(row, finished)

    def combined_rows():
        extra = set(by_sku)
        for row in discovery_rows():
            sku = row["sku"]
            if sku in by_sku:
                extra.remove(sku)
                yield {**by_sku[sku], "discovery_evaluation": row}
            else:
                yield row
        for sku in by_sku:
            if sku in extra:
                yield by_sku[sku]

    states, discovery_states = Counter(), Counter()
    demand_by_source, demand_states = {}, Counter()
    checked = qualified = stale_priced = skipped = 0
    unresolved = []
    for row in combined_rows():
        states[row["status"]] += 1
        if not row["evaluation_complete"]:
            unresolved.append(row["sku"])
        discovery = row.get("discovery_evaluation", row if row["sku"] not in by_sku else None)
        if discovery is None:
            continue
        checked += 1
        status = discovery["status"]
        discovery_states[status] += 1
        stale_priced += (status in e.OPPORTUNITIES | {v.CONFIRMED_NEGATIVE}
                         and discovery["pricing_freshness"] == "stale")
        skipped += "nonpositive_bound" in discovery
        meets_demand = e.meets_steam_demand(discovery)
        qualified += meets_demand
        demand = discovery["demand"]
        state = e.demand_state(demand)
        demand_states[state] += 1
        source = demand_by_source.setdefault(demand.get("source", "unrecorded"), Counter())
        source["checked"] += 1
        source["qualified"] += meets_demand
        source[state] += 1
    unchecked = [sku for (sku,) in work.db.execute(
        "SELECT c.sku FROM candidates c LEFT JOIN evaluations d ON d.sku=c.sku WHERE d.sku IS NULL")]
    api_statuses, requests_by_phase = Counter(), Counter()

    def counted_calls():
        for call in work.calls():
            api_statuses[str(call["status"])] += 1
            requests_by_phase[call["phase"]] += 1
            yield call

    timing = request_timing(counted_calls())
    started = datetime.fromisoformat(work.get("started"))
    report = {"id": run_id, "mode": "full-scan", "started_at": started.isoformat(), "finished_at": finished.isoformat(),
              "elapsed_seconds": round((finished - started).total_seconds(), 2),
              "status": "PARTIAL" if unchecked or unresolved else "COMPLETE",
              "message": f"Complete catalog pass. {checked:,} checked, {len(unresolved):,} unresolved. Final positive quotes rechecked.",
              "preflight": work.get("preflight"), "catalog": seal["catalog"],
              "coverage": {"checked": checked, "unchecked": len(unchecked), "discovery_universe": work.get("queue_count"),
                           "discovery_states": dict(discovery_states), "states": dict(states),
                           "demand_qualified": qualified, "demand_by_source": demand_by_source,
                           "demand_30d_states": dict(demand_states), "simulations_skipped_by_bound": skipped,
                           "discovery_stale_priced": stale_priced,
                           "incomplete_or_unverified": len(unresolved), "expired_before_publish": stale,
                           "discovered_profitable": sum(discovery_states[status] for status in v.POSITIVE),
                           "discovered_near_profitable": discovery_states[e.NEAR],
                           "final_rechecks": len(refreshed),
                           "tracked_pricing_deferred": discovery_states["Deferred to final recheck"],
                           "carried_forward": len(carried)},
              "api_statuses": dict(api_statuses), "request_timing": timing,
              "requests_by_phase": dict(requests_by_phase), "ranked_demand": work.get("ranked_demand_summary"),
              "unchecked_ids": unchecked, "unresolved_ids": sorted(unresolved),
              "active_count": sum(row["status"] in v.POSITIVE for row in active),
              "near_count": sum(row["status"] == e.NEAR for row in active),
              "new_loss_count": len(lost), "promotions": seal["promotions"],
              "promotion_source_url": seal["promotion_source_url"]}
    run_folder.mkdir(parents=True, exist_ok=True)
    write_json(run_folder / "coverage.json", report)
    write_json_rows(run_folder / "evaluations.json", combined_rows())
    write_json_rows(run_folder / "discovery-evaluations.json", discovery_rows())
    write_json_rows(run_folder / "requests.json", work.calls())
    snapshot = [*active, *carried]
    write_json(run_folder / "action.json", {"report": report, "active": snapshot, "new_losses": lost})
    with work.db:
        # The ledger transaction is the commit point. Preserve the original action
        # snapshot before it so a restart never derives transitions from updated tracking.
        work.set("finalized_action", {"report": report, "typed_rows": json.dumps(
            scrub({"active": snapshot, "new_losses": lost}), default=tag_value)})
    if job:
        record_losses = lambda db, rows, lost: job.commit_results(db, report, rows, lost)
    history.save(report, combined_rows(), work.calls(),
                 before_commit=(lambda db: record_losses(db, refreshed, lost)) if record_losses else None)
    print(f"{report['status']} — {report['message']} Audit {run_folder}", flush=True)
    return report, snapshot, lost


def recover(state, run_id, legacy_coverage=None):
    """Finalize one named saved run, with no client or credential initialization."""
    from job_runner import record_losses

    if not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", run_id):
        raise ValueError("Invalid Complete Scan run ID")
    with run_lock(state):
        workdir = state / "complete-scan"
        archived = state / "runs" / run_id / "checkpoint"
        if archived.is_dir():
            workdir = archived
        if not (workdir / "complete-scan.sqlite3").is_file() or not (state / "scanner.sqlite3").is_file():
            raise ValueError("Both the existing isolated ledger and the named checkpoint are required")
        work = Checkpoint(workdir, None)
        try:
            if work.get("id") != run_id:
                raise ValueError("Checkpoint belongs to a different run")
            history = History(state)
            try:
                seal = work.get("marketplace_finished")
                if seal is None:
                    if legacy_coverage is None or workdir == archived:
                        raise ValueError("Checkpoint has no durable end-of-marketplace marker")
                    seal = seal_legacy_run(work, legacy_coverage)
                if workdir == archived and not history.db.execute(
                        "SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone():
                    raise ValueError("Archived checkpoint has no matching ledger commit")
                result = finalize(work, history, seal, record_losses=record_losses)
                if history.db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise ValueError("Recovered ledger failed SQLite integrity check")
            finally:
                history.close()
        finally:
            work.db.close()
        if workdir != archived:
            archive_checkpoint(state, run_id)
        return result


def seal_legacy_run(work, coverage_path):
    report = json.loads(coverage_path.read_text(encoding="utf-8"))
    counts = report["coverage"]
    before = work.get("previous")
    if before is None or report["id"] != work.get("id") or report["started_at"] != work.get("started"):
        raise ValueError("Legacy coverage does not belong to this checkpoint")
    latest = datetime.fromisoformat(report["finished_at"])
    expected = work.discovered() | {sku for sku, row in before.items() if row["state"] in e.TRACKED}
    actual = set()
    for row in work.rows("recheck"):
        actual.add(row["sku"])
        if row["checked_at"] > latest:
            raise ValueError("Final evidence postdates the saved coverage timestamp")
    n = work.db.execute("SELECT COUNT(*) FROM evaluations").fetchone()[0]
    missing = work.db.execute("SELECT 1 FROM candidates c LEFT JOIN evaluations d ON d.sku=c.sku "
                              "WHERE d.sku IS NULL LIMIT 1").fetchone()
    phases = Counter()
    for call in work.calls():
        phases[call["phase"]] += 1
    if (n != work.get("queue_count") or n != counts["checked"] or missing or actual != expected
            or len(actual) != counts["final_rechecks"] or phases != report["requests_by_phase"]
            or not phases["display_demand"]):
        raise ValueError("Legacy checkpoint is missing marketplace evidence or disagrees with the saved coverage")
    seal = {key: report[key] for key in ("finished_at", "catalog", "promotions", "promotion_source_url")}
    seal["marketplace_denied"] = False
    with work.db:
        work.set("marketplace_finished", seal)
    return seal


def archive_checkpoint(state, run_id):
    root = state.resolve()
    source = (root / "complete-scan").resolve()
    destination = (root / "runs" / run_id / "checkpoint").resolve()
    if source.parent != root or not destination.is_relative_to(root / "runs") or destination.exists():
        raise ValueError("Complete-scan checkpoint could not be archived safely")
    source.rename(destination)


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "--finalize-only":
            parser = argparse.ArgumentParser(description="Finalize a saved Complete Scan offline")
            parser.add_argument("--finalize-only", action="store_true")
            parser.add_argument("--state-dir", required=True, type=Path)
            parser.add_argument("--run-id", required=True)
            parser.add_argument("--legacy-coverage", type=Path)
            args = parser.parse_args()
            recover(args.state_dir.resolve(), args.run_id, args.legacy_coverage)
        else:
            raise ValueError("Use --finalize-only or run scripts/run_demo.py")
    except (ValueError, OSError, KeyboardInterrupt) as exc:
        print(redact(f"Complete scan checkpoint retained. {exc}") if isinstance(exc, ValueError)
              else "Complete scan interrupted. Checkpoint retained.", file=sys.stderr)
        sys.exit(2)
