"""Read-only Keybin to G2A wholesale research scanner."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from sys import platform as PLATFORM
from urllib.parse import urlsplit

import engine as e
import validated as v
from history import History, apply_transitions, request_timing, run_lock, write_json
from redaction import redact
from sheets import TABS, SheetsPublisher, managed_tabs
from sheets_auth import authorize, authorized_session
import keybin_contract
from suppliers import Keybin, archive_pages, build_catalog, bulk_metrics, catalog_hints, live_pages, read_catalog, title

ROOT = Path(__file__).resolve().parent
PANEL = ROOT / "data" / "panel.csv"
ARCHIVE = ROOT / "data" / "archived-evaluations.csv"
DEFAULT_PROBE = "93010000002001"
LIVE_PROBES = (DEFAULT_PROBE,)
LOADER_FIELDS = ("KEYBIN_API_TOKEN", "G2A_CLIENT_ID", "G2A_CLIENT_SECRET")
MODES = ("full-scan", "quick-refresh", "promotion-scan", "validate-live", "targeted-scan")


def read_config(path):
    with path.open(encoding="utf-8-sig") as stream:
        config = json.load(stream)
    base = path.resolve().parent
    for key, fallback in (("promotion_csv", None), ("catalog_seed", None),
                          ("panel_csv", PANEL), ("archive_csv", ARCHIVE)):
        value = config[key] if fallback is None else config.get(key, fallback)
        config[key] = base / value
    config["bulk_csvs"] = [base / item for item in config["bulk_csvs"]]
    if config.get("keybin_contract"):
        config["keybin_contract"] = base / config["keybin_contract"]
    own = config.get("own_seller_names", [])
    if not isinstance(own, list) or any(not isinstance(name, str) or not name.strip() for name in own):
        raise ValueError("own_seller_names must be an array of non-empty seller names")
    config["own_seller_names"] = {name.strip().casefold() for name in own}
    config["cost_reserve_eur"] = v.number(config["cost_reserve_eur"])
    limit, fresh, interval = (config[k] for k in ("discovery_limit", "freshness_minutes", "request_interval_seconds"))
    cache_age = config.setdefault("catalog_max_age_hours", 720)
    minimum_rating = v.number(config.get("minimum_supplier_rating", e.MIN_SUPPLIER_RATING))
    if minimum_rating is None or not 0 <= minimum_rating <= 5:
        raise ValueError("Minimum supplier rating must be between 0 and 5")
    config["minimum_supplier_rating"] = minimum_rating
    withdrawal_rate = v.number(config.get("g2a_withdrawal_fee_rate", v.DEFAULT_WITHDRAWAL_RATE))
    if withdrawal_rate is None or not 0 <= withdrawal_rate < 1:
        raise ValueError("Market withdrawal fee rate must be a decimal between 0 and 1, excluding 1")
    config["g2a_withdrawal_fee_rate"] = withdrawal_rate
    source = urlsplit(config.get("promotion_source_url", ""))
    if (config["cost_reserve_eur"] is None or config["cost_reserve_eur"] < 0
            or type(limit) is not int or limit < 1 or type(fresh) is not int or fresh < 1
            or type(cache_age) is not int or cache_age < 0
            or type(interval) not in {int, float} or not 0.25 <= interval <= 60
            or source.scheme != "https" or source.hostname not in {"www.g2a.com", "g2a.com"} or source.username):
        raise ValueError("Invalid reserve, scan limit, freshness, catalog age, request pacing or official promotion source")
    return config


def get_powershell():
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        raise ValueError("PowerShell 7.4+ is required for the validated Keybin transport")
    try:
        result = subprocess.run(
            [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(ROOT / "keybin-read.ps1"), "-Check"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=True,
        )
        if result.stdout.strip() != b"Keybin PowerShell transport ready":
            raise ValueError("The Keybin transport did not confirm its self-check")
    except (OSError, subprocess.SubprocessError):
        raise ValueError("PowerShell could not start the supplied Keybin transport") from None
    return pwsh


def load_windows_credentials(pwsh, loader=None):
    """Capture the approved loader's output exclusively in application memory."""
    if loader is None:
        local = os.environ.get("MARKETPLACE_CREDENTIAL_LOADER")
        if not local:
            return None
        loader = Path(local)
    try:
        if not loader.is_file():
            return None
        result = subprocess.run(
            [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(loader)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=False,
            env={k: value for k, value in os.environ.items() if k.upper() not in v.CREDENTIAL_NAMES},
        )
        if result.returncode != 0:
            return None
        payload = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    values = tuple(payload.get(key) for key in LOADER_FIELDS)
    if any(not isinstance(value, str) or not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value)
           for value in values):
        return None
    keybin, client_id, client_secret = (value.strip() for value in values)
    return keybin, (client_id, client_secret)


def get_client(interval, pwsh, loader=None, *, contract=None):
    if pwsh is None:
        raise ValueError("Pass --live with an explicit operator configuration to contact services")
    if PLATFORM == "linux" and "CREDENTIALS_DIRECTORY" in os.environ:
        from linux_credentials import marketplace_credentials

        credentials = marketplace_credentials()
    else:
        credentials = load_windows_credentials(pwsh, loader) if PLATFORM == "win32" else None
    if credentials is not None:
        keybin, seller = credentials
        return v.Client(keybin, seller, pwsh, interval, keybin_contract=contract)
    try:
        keybin = v.secret(("KEYBIN_API_TOKEN", "KEYBIN_TOKEN", "KEYBIN_PERSONAL_TOKEN"), "Keybin buyer API token: ")
        seller = (v.secret(("G2A_CLIENT_ID",), "G2A seller OAuth client ID: "),
                  v.secret(("G2A_CLIENT_SECRET",), "G2A seller OAuth client secret: "))
    except SystemExit as exc:
        raise ValueError(f"Scanner credentials unavailable. {exc}") from None
    return v.Client(keybin, seller, pwsh, interval, keybin_contract=contract)


def scan_client(config, opts):
    contract = None
    if opts.live:
        path = config.get("keybin_contract")
        if not path:
            raise ValueError("Live scans require an operator-supplied Keybin request contract")
        contract = keybin_contract.load(path)
    elif opts.command not in MODES:
        raise ValueError("Unsupported scan operation")
    client = get_client(config["request_interval_seconds"], get_powershell() if opts.live else None,
                        opts.credential_loader, contract=contract)
    if isinstance(client, v.Client) and not opts.live:
        client.close_g2a()
        raise ValueError("Pass --live with an explicit operator configuration to contact services")
    client.own_sellers = config["own_seller_names"] if opts.live else getattr(client, "own_sellers", set())
    return client


def probe_product(config, *, live=False):
    rows = v.csvread(config.get("panel_csv", PANEL))
    candidates = [row for row in rows if row.get("product_id") == DEFAULT_PROBE] if not live else rows[:1]
    if not candidates:
        raise ValueError("The configured panel needs one verified G2A and supplier product mapping")
    probe = candidates[0]
    from suppliers import G2A_ID, SUPPLIER_ID
    if not G2A_ID.fullmatch(probe.get("product_id", "")) or not SUPPLIER_ID.fullmatch(probe.get("keybin_product_id", "")):
        raise ValueError("Invalid native identifier in the configured probe")
    return probe


def promotion_windows(terms, at):
    windows = Counter(term["ends_cet"] for term in terms.values() if v.promo_active(term, at))
    return [{"expires": stamp, "timezone": "CET" if stamp.endswith("+01:00") else "UTC" + stamp[-6:],
             "products": count, "minutes_remaining": max(0, int((datetime.fromisoformat(stamp) - at).total_seconds() / 60))}
            for stamp, count in sorted(windows.items())]


def archive_priorities(path=ARCHIVE):
    return {row["product_id"]: v.number(row["current_profit_eur"]) or v.D(0)
            for row in v.csvread(path) if title(row["product_name"])} if path.is_file() else {}


def refresh_catalog(client, config, folder):
    cache = folder / "catalog.json.gz"
    old = read_catalog(cache if cache.exists() else config["catalog_seed"])
    if config["bulk_csvs"]:
        metrics = bulk_metrics(config["bulk_csvs"])
    else:
        metrics = catalog_hints(old)

    def pages():
        for index, entry in enumerate(live_pages(client), 1):
            if index == 1 or index % 50 == 0:
                print(f"Refreshing Keybin catalog, page {index}", flush=True)
            yield entry

    return build_catalog(pages(), metrics, cache, "Live Keybin catalog + saved Market bulk/demand hints", previous=old)


def carry_prior_opportunities(rows, history, at, minimum_rating=e.MIN_SUPPLIER_RATING,
                              withdrawal_rate=v.DEFAULT_WITHDRAWAL_RATE):
    unresolved = {row["sku"]: row for row in rows
                  if row["previous_state"] in {"positive", "near"} and not row["actionable"] and
                  (row["status"] in {"Incomplete", "Mapping failure", "Demand unverified"}
                   or row["pricing_freshness"] == "stale" or row["demand"]["errors"])}
    stale_positives = {sku: row for sku, row in unresolved.items() if row["status"] in e.OPPORTUNITIES}
    previous = history.last_verified_opportunities(unresolved.keys() - stale_positives.keys())
    carried = []
    for row in [*stale_positives.values(), *previous]:
        refresh = unresolved[row["sku"]]
        warning = "Quote stale" if refresh["pricing_freshness"] == "stale" else refresh["status"]
        shown = deepcopy(row)
        if e.demand_eligibility(shown["demand"]):
            continue
        if minimum_rating is not None:
            shown["listings"] = [listing for listing in shown["listings"]
                                 if e.rating_eligibility(listing["rating"], minimum_rating) == "eligible"]
            if withdrawal_rate is not None:
                e.reprice_evidence(shown, withdrawal_rate)
            selection, qty, expiry, status, _ = e.select_economics(shown, row["checked_at"])
            if selection is None or status not in e.OPPORTUNITIES:
                continue
            shown.update(selection=selection, profitable_stock=qty, valid_until=expiry, status=status,
                         near_profitable_stock=e.near_stock(shown, row["checked_at"]))
        e.present_evaluation(shown, at)
        shown.update(actionable=False, refresh_status=warning)
        carried.append(shown)
    return carried


def execute(opts, config, terms, folder, history, job=None):
    started = v.now()
    tick = time.perf_counter()
    run_id = started.strftime("%Y%m%dT%H%M%S%fZ")
    run_folder = folder / "runs" / run_id
    run_folder.mkdir(parents=True)
    report = {"id": run_id, "mode": opts.command, "started_at": started.isoformat(),
              "coverage": {}, "preflight": {}, "promotion_source_url": config["promotion_source_url"],
              "status": "FAILED", "message": "", "unchecked_ids": []}
    rows, client, active, lost, carried, unchecked, queue = [], None, [], [], [], [], []
    transport = None
    previous = history.previous()
    try:
        if opts.command == "targeted-scan":
            queue = opts.target_queue[:opts.limit]
            report["coverage"] = {"discovery_universe": len(queue), "planned": len(queue)}
        if job:
            client = job.client(config["request_interval_seconds"])
        else:
            client = scan_client(config, opts)
        if opts.command in {"quick-refresh", "targeted-scan"}:
            from complete_scan import KeybinStream
            transport = KeybinStream(client)
            if isinstance(client, v.Client):
                client.keybin_transport = transport
        if job:
            job.update(stage="marketplace_preflight")
        probe = probe_product(config, live=opts.live)
        if job and job.selected:
            sku, candidates = job.selected
            probe = {"product_id": sku, "keybin_product_id": candidates[0]["supplier_id"],
                     "product_name": candidates[0]["g2a_name"]}
        report["preflight"] = e.preflight(client, Keybin(client), probe)
        if not all(result["ok"] for result in report["preflight"].values()):
            raise ValueError("One or more supplier, fixture session, US pricing or proceeds preflights failed")
        if job:
            job.update(stage="evaluation")
        if job and job.selected:
            queue = [job.selected]
            report["coverage"] = {"discovery_universe": 1, "planned": 1}
        elif opts.command != "targeted-scan":
            cache = folder / "catalog.json.gz"
            if opts.refresh_catalog:
                catalog = refresh_catalog(client, config, folder)
            else:
                catalog = read_catalog(cache if cache.exists() else config["catalog_seed"])
            report["catalog"] = {k: value for k, value in catalog.items() if k != "entries"}
            limit = opts.limit
            if limit is None and not opts.all and opts.command == "full-scan":
                limit = config["discovery_limit"]
            bound = (probe["product_id"],) if opts.command == "validate-live" else ()
            queue, unchecked, report["coverage"] = e.grouped_candidates(
                catalog, terms, opts.command, previous, history.last_checks(),
                archive_priorities(config.get("archive_csv", ARCHIVE)), limit, bound,
                pending_review=history.pending_review() if opts.command == "quick-refresh" else None)
        if opts.command == "validate-live":
            report["coverage"].update(discovery_universe=len(queue), unchecked=0)
            unchecked = []
        supplier = Keybin(client)
        freshness = timedelta(minutes=config["freshness_minutes"])
        reserve = config["cost_reserve_eur"]
        for offset in range(0, len(queue), e.DEMAND_BATCH_SIZE):
            chunk = queue[offset:offset + e.DEMAND_BATCH_SIZE]
            if client.denied:
                break
            inputs = e.demand_batch(client, [sku for sku, _ in chunk], windows=(30,))
            e.add_weekly_demand(client, inputs, [sku for sku, _ in chunk])
            for sku, candidates in chunk:
                if client.denied:
                    break
                before = previous.get(sku, {}).get("state")
                row = e.evaluate(client, {supplier.name: supplier}, sku, candidates, inputs[sku], terms.get(sku), reserve, freshness,
                                 tracked=before in e.TRACKED,
                                 minimum_supplier_rating=config["minimum_supplier_rating"],
                                 withdrawal_rate=config["g2a_withdrawal_fee_rate"])
                row.update(checked_at=v.now(), observed_status=row["status"])
                rows.append(row)
                if len(rows) == 1 or len(rows) % 25 == 0 or len(rows) == len(queue):
                    print(f"Checked {len(rows)}/{len(queue)} candidates", flush=True)
        e.display_demand(client, [row for row in rows if row.get("valid_until") and row["valid_until"] > v.now()])
        report["status"] = "COMPLETE"
        report["message"] = "All selected candidates checked."
    except (ValueError, OSError, KeyError, TypeError, KeyboardInterrupt) as exc:
        report["message"] = redact(str(exc)) if isinstance(exc, ValueError) else (
            "Scan interrupted" if isinstance(exc, KeyboardInterrupt) else "A required local file or transport was unavailable")
        if job:
            job.update(reason=job.result["reason"] or getattr(exc, "reason", job.result["stage"]))
    finally:
        if transport is not None:
            transport.close()
        if client is not None:
            client.close_g2a()
    finished = v.now()
    report["unchecked_ids"] = sorted({*unchecked, *(sku for sku, _ in queue[len(rows):])})
    report["promotions"] = promotion_windows(terms, finished)
    report["finished_at"] = finished.isoformat()
    report["elapsed_seconds"] = round((finished - started).total_seconds(), 2)
    report["processing_seconds"] = round(time.perf_counter() - tick, 3)
    calls = client.calls if client else []
    if job:
        job.update(stage="history_commit", marketplace_denied=v.has_access_denial(client))
    report["request_timing"] = request_timing(calls)
    for row in rows:
        e.present_evaluation(row, finished)
    states = Counter(row["status"] for row in rows)
    economic = sum(states[state] for state in e.OPPORTUNITIES | {v.CONFIRMED_NEGATIVE})
    problems = sum(not row["evaluation_complete"] for row in rows)
    api_errors = sum(bool(row["demand"]["errors"]) or any(source["http"] != 200 for source in row["supplier_checks"])
                     or row.get("retail", {}).get("retail_status", "").startswith("US retail read failed")
                     or any(sim["simulation_http"] != 200 for sim in row.get("simulations", [])) for row in rows)
    report["coverage"].update(checked=len(rows), unchecked=len(report["unchecked_ids"]), fully_priced=economic,
                               demand_qualified=sum(e.meets_steam_demand(row) for row in rows),
                               demand_30d_states=dict(Counter(e.demand_state(row["demand"]) for row in rows)),
                               simulations_skipped_by_bound=sum("nonpositive_bound" in row for row in rows),
                              priced_at_check=sum(r["observed_status"] in e.OPPORTUNITIES | {v.CONFIRMED_NEGATIVE} for r in rows),
                              expired_before_publish=sum(r["status"] in v.POSITIVE and r["pricing_freshness"] == "stale"
                                                         for r in rows),
                              stale_priced=sum(r["status"] in v.POSITIVE | {v.CONFIRMED_NEGATIVE}
                                               and r["pricing_freshness"] == "stale" for r in rows),
                              incomplete_or_unverified=problems, api_error_products=api_errors, states=dict(states))
    if report["status"] != "FAILED":
        if (rows and api_errors == len(rows) and not economic) or (opts.command == "validate-live" and not economic):
            report.update(status="FAILED", message="No product completed live economic validation")
        elif problems or unchecked:
            report.update(status="PARTIAL",
                          message=f"{len(report['unchecked_ids'])} unchecked and {problems} incomplete or unverified.")
        active, lost = apply_transitions(rows, previous)
        carried = carry_prior_opportunities(rows, history, finished, config["minimum_supplier_rating"],
                                            config["g2a_withdrawal_fee_rate"])
    report["coverage"]["carried_forward"] = len(carried)
    report["active_count"] = sum(row["status"] in v.POSITIVE for row in active)
    report["near_count"] = sum(row["status"] == e.NEAR for row in active)
    report["new_loss_count"] = len(lost)
    history.save(report, rows, calls, before_commit=(lambda db: job.commit_results(db, report, rows, lost)) if job else None)
    write_json(run_folder / "coverage.json", report)
    write_json(run_folder / "evaluations.json", rows)
    write_json(run_folder / "requests.json", calls)
    snapshot = [*active, *carried]
    write_json(run_folder / "action.json", {"report": report, "active": snapshot, "new_losses": lost})
    if job:
        job.scanned(report)
    print(f"{report['status']} — {report['message']}")
    print(f"Audit {run_folder}")
    return report, snapshot, lost


def replay_archive(folder, path=ARCHIVE):
    rows = [row for row in v.csvread(path) if title(row["product_name"])]
    positive = [r for r in rows if (v.number(r["current_profit_eur"]) or 0) > 0]
    report = {"source": "Archived evidence. Pricing only. Never published as current.", "pc_steam_rows": len(rows),
              "positive_estimates": [{"sku": r["product_id"], "name": r["product_name"],
                                      "profit_eur": r["current_profit_eur"]} for r in positive],
              "states": dict(Counter(r["status"] for r in rows))}
    write_json(folder / "archive-replay.json", report)
    print(f"{len(rows)} archived PC Steam rows, {len(positive)} historical positives. No API requests or publishing.")
    return 0


def sheet_destination(config, folder):
    target = os.environ.get("MARKETPLACE_SPREADSHEET_ID") or config.get("spreadsheet_id")
    if target:
        return target
    saved = folder / "sheets.json"
    if saved.is_file():
        return json.loads(saved.read_text(encoding="utf-8"))["spreadsheet_id"]
    return None


def setup_sheets(config, terms, folder, google_client):
    target = sheet_destination(config, folder)
    session = authorize(google_client) if google_client is not None else authorized_session()
    if not target:
        target = SheetsPublisher.create(session)
        write_json(folder / "sheets.json", {"spreadsheet_id": target})
    publisher = SheetsPublisher(target, session)
    metadata = publisher.metadata()
    if not TABS.keys() <= managed_tabs(metadata.get("sheets", [])).keys():
        at = v.now()
        report = {"status": "SETUP", "mode": "setup-sheets", "coverage": {},
                  "finished_at": at.isoformat(), "message": "Workbook initialized.",
                  "promotions": promotion_windows(terms, at), "promotion_source_url": config["promotion_source_url"]}
        publisher.publish(report, [], [])
    print(f"Google Sheet {publisher.url}")
    print(json.dumps(publisher.verify(), ensure_ascii=False, indent=2))


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=(*MODES, "check", "replay-archive", "seed-catalog", "setup-sheets", "verify-sheets", "retry-publication"))
    default_config = ROOT / "config.json"
    parser.add_argument("--config", type=Path, default=default_config if default_config.exists() else ROOT / "config.example.json")
    parser.add_argument("--state-dir", type=Path, help="Separate folder for the SQLite ledger and request audit")
    parser.add_argument("--limit", type=int, help="Maximum new candidates, in addition to previously profitable products")
    parser.add_argument("--all", action="store_true", help="Full Scan only. Check every discoverable candidate")
    parser.add_argument("--refresh-catalog", action="store_true", help="Full Scan or Promotion Scan. Retrieve all live Keybin catalog pages first")
    parser.add_argument("--targets", type=Path, help="Targeted Scan only. Manifest generated by the archive replay")
    parser.add_argument("--plan-only", action="store_true", help="Targeted Scan only. Validate the manifest without API or state access")
    parser.add_argument("--supplier-archive", type=Path, help="Seed Catalog only. Directory with validated Keybin pages and manifest")
    parser.add_argument("--live", action="store_true", help="Explicitly enable operator-authorized service access")
    parser.add_argument("--publish", action="store_true", help="Publish a verified scan to your configured Google workbook")
    parser.add_argument("--credential-loader", type=Path, help="Optional Windows credential loader selected by the operator")
    parser.add_argument("--google-client", type=Path, help="Optional Desktop OAuth client for setup-sheets")
    parser.add_argument("--local-only", action="store_true", help="Skip Workbook publishing")
    return parser


def main(argv=None, *, job=None):
    parser = make_parser()
    opts = parser.parse_args(argv)
    if (opts.limit is not None and (opts.limit < 1 or opts.command not in {"full-scan", "promotion-scan", "validate-live", "targeted-scan"})
            or opts.command == "validate-live" and opts.limit is not None and opts.limit > len(LIVE_PROBES)
            or opts.all and (opts.command != "full-scan" or opts.limit is not None)
            or opts.refresh_catalog and opts.command not in {"full-scan", "promotion-scan"}
            or (opts.targets is not None) != (opts.command == "targeted-scan")
            or opts.plan_only and opts.command != "targeted-scan"
            or opts.publish and (not opts.live or opts.local_only or opts.command not in {"full-scan", "quick-refresh", "promotion-scan"})
            or opts.google_client is not None and opts.command != "setup-sheets"):
        parser.error("This combination of mode, discovery limit and catalog options is unsupported")
    try:
        if opts.command == "targeted-scan":
            from replay_coverage import load_targets

            opts.target_queue = load_targets(opts.targets)
            if opts.plan_only:
                print(f"{len(opts.target_queue[:opts.limit]):,} recovered candidates ready for targeted verification. Zero API requests.")
                return 0
        if not opts.live and (opts.command in {"setup-sheets", "verify-sheets", "retry-publication"}
                              or argv is None and opts.command in MODES):
            parser.error("Outbound service access requires --live")
        config = read_config(opts.config)
        terms_path = config["promotion_csv"]
        terms = e.promotion_terms(terms_path) if terms_path.is_file() else {}
        default_state = {"validate-live": "validation-state", "targeted-scan": "targeted-state"}
        folder = (opts.state_dir or ROOT / default_state.get(opts.command, "state")).resolve()
        if opts.command == "check":
            count = len(read_catalog(config["catalog_seed"])["entries"])
            print(f"Ready. {count} archived supplier mappings and {len(terms)} imported promotion terms. Zero API requests.")
            return 0
        folder.mkdir(parents=True, exist_ok=True)
        if job is None and (opts.publish or opts.command == "retry-publication"):
            from job_runner import Job

            target = sheet_destination(config, folder)
            if not target:
                raise ValueError("Configure an authorized Google spreadsheet destination")
            operation = "complete-scan" if opts.all else "incremental-scan" if opts.command == "full-scan" else opts.command
            settings = {"state": str(folder), "receipts": str(folder / "receipts"),
                        "scanner_config": str(opts.config), "workbook": target}
            if job is None:
                job = Job(operation, settings, client_factory=lambda _: scan_client(config, opts))
                job.live = True
                if opts.command == "retry-publication":
                    return job.run()
                return job.run(scan_args=argv if argv is not None else sys.argv[1:])
        with nullcontext() if job else run_lock(folder):
            if opts.command == "setup-sheets":
                setup_sheets(config, terms, folder, opts.google_client)
                return 0
            if opts.command == "verify-sheets":
                target = sheet_destination(config, folder)
                if not target:
                    raise ValueError("Configure an authorized Google spreadsheet destination")
                with authorized_session() as session:
                    print(json.dumps(SheetsPublisher(target, session).verify(), ensure_ascii=False, indent=2))
                return 0
            if opts.command == "replay-archive":
                return replay_archive(folder, config["archive_csv"])
            if opts.command == "seed-catalog":
                if not opts.supplier_archive or not config["bulk_csvs"]:
                    parser.error("Seed Catalog requires --supplier-archive and bulk_csvs in the config")
                result = build_catalog(archive_pages(opts.supplier_archive), bulk_metrics(config["bulk_csvs"]),
                                       folder / "catalog.json.gz", "Operator-provided archive")
                print(f"Seeded {len(result['entries'])} Keybin mappings.")
                return 0
            history = History(folder)
            try:
                publish = job is not None and job.publishes and not opts.local_only
                complete_scan = opts.command == "full-scan" and opts.all
                if complete_scan:
                    from complete_scan import archive_checkpoint, complete

                    try:
                        report, active, lost = complete(opts, config, terms, folder, history, job=job)
                    except (ValueError, OSError, KeyboardInterrupt) as exc:
                        message = redact(str(exc)) if isinstance(exc, ValueError) else "Complete scan interrupted."
                        print(f"{message} Resume with the same command and state directory.", file=sys.stderr)
                        return 2
                else:
                    report, active, lost = execute(opts, config, terms, folder, history, job=job)
                if complete_scan:
                    archive_checkpoint(folder, report["id"])
                if publish:
                    import publication
                    if publication.eligible(report) and not job.result["marketplace_denied"]:
                        if not publication.publish_pending(job, history, config["minimum_supplier_rating"],
                                                           config["g2a_withdrawal_fee_rate"]):
                            return 3
                    else:
                        job.update(publication="preserved_prior_snapshot")
                return 2 if report["status"] == "FAILED" else 1 if report["status"] == "PARTIAL" else 0
            finally:
                history.close()
    except (ValueError, OSError, KeyError, TypeError, ImportError, v.InvalidOperation) as exc:
        print(redact(str(exc)) if type(exc) is ValueError else f"Scanner setup failed ({type(exc).__name__}).",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
