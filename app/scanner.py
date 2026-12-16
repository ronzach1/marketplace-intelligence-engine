"""Manual, read-only SampleSupplier to Market wholesale research scanner."""

import argparse
import json
import sys
import time
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import engine as e
import validated as v
from history import History, apply_transitions, request_timing, run_lock, write_json
from redaction import redact, scrub
from suppliers import CatalogSupplier, archive_pages, build_catalog, bulk_metrics, catalog_hints, live_pages, read_catalog, title

ROOT = Path(__file__).resolve().parent
PANEL = ROOT / "data" / "panel.csv"
ARCHIVE = ROOT / "data" / "archived-evaluations.csv"
DEFAULT_PROBE = "93010000002001"
LIVE_PROBES = (DEFAULT_PROBE,)
MODES = ("full-scan", "quick-refresh", "promotion-scan", "validate-fixture", "targeted-scan")


def read_config(path):
    with path.open(encoding="utf-8-sig") as stream:
        config = json.load(stream)
    base = path.resolve().parent
    for key, fallback in (("promotion_csv", None), ("catalog_seed", None),
                          ("panel_csv", PANEL), ("archive_csv", ARCHIVE)):
        value = config[key] if fallback is None else config.get(key, fallback)
        config[key] = base / value
    config["bulk_csvs"] = [base / item for item in config["bulk_csvs"]]
    config["cost_reserve_eur"] = v.number(config["cost_reserve_eur"])
    limit, fresh, interval = (config[k] for k in ("discovery_limit", "freshness_minutes", "request_interval_seconds"))
    cache_age = config.setdefault("catalog_max_age_hours", 240)
    minimum_rating = v.number(config.get("minimum_supplier_rating", e.MIN_SUPPLIER_RATING))
    if minimum_rating is None or not 0 <= minimum_rating <= 5:
        raise ValueError("Minimum supplier rating must be between 0 and 5")
    config["minimum_supplier_rating"] = minimum_rating
    withdrawal_rate = v.number(config.get("market_withdrawal_fee_rate", v.DEFAULT_WITHDRAWAL_RATE))
    if withdrawal_rate is None or not 0 <= withdrawal_rate < 1:
        raise ValueError("Market withdrawal fee rate must be a decimal between 0 and 1, excluding 1")
    config["market_withdrawal_fee_rate"] = withdrawal_rate
    source = urlsplit(config.get("promotion_source_url", ""))
    if (config["cost_reserve_eur"] is None or config["cost_reserve_eur"] < 0
            or type(limit) is not int or limit < 1 or type(fresh) is not int or fresh < 1
            or type(cache_age) is not int or cache_age < 0
            or type(interval) not in {int, float} or not 0.25 <= interval <= 60
            or source.scheme != "https" or source.hostname not in {"market.example.invalid"} or source.username):
        raise ValueError("Invalid reserve, scan limit, freshness, catalog age, request pacing or official promotion source")
    return config


def get_client(interval):
    raise ValueError("Supply an offline fixture client through the demonstration runner")


def promotion_windows(terms, at):
    windows = Counter(term["ends_cet"] for term in terms.values() if v.promo_active(term, at))
    return [{"expires": stamp, "timezone": "CET" if stamp.endswith("+01:00") else "UTC" + stamp[-6:],
             "products": count, "minutes_remaining": max(0, int((datetime.fromisoformat(stamp) - at).total_seconds() / 60))}
            for stamp, count in sorted(windows.items())]


def archive_priorities(path=ARCHIVE):
    return {row["product_id"]: v.number(row["current_profit_eur"]) or v.D(0)
            for row in v.csvread(path) if title(row["product_name"])}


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
                print(f"Refreshing SampleSupplier catalog, page {index}", flush=True)
            yield entry

    return build_catalog(pages(), metrics, cache, "Live SampleSupplier catalog + saved Market bulk/demand hints", previous=old)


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
    previous = history.previous()
    try:
        if opts.command == "targeted-scan":
            queue = opts.target_queue[:opts.limit]
            report["coverage"] = {"discovery_universe": len(queue), "planned": len(queue)}
        if job:
            client = job.client(config["request_interval_seconds"])
        else:
            client = get_client(config["request_interval_seconds"])
        panel = {row["product_id"]: row for row in v.csvread(config.get("panel_csv", PANEL))}
        if job:
            job.update(stage="marketplace_preflight")
        probe = panel[DEFAULT_PROBE]
        if job and job.selected:
            sku, candidates = job.selected
            probe = {"product_id": sku, "supplier_product_id": candidates[0]["supplier_id"],
                     "product_name": candidates[0]["market_name"]}
        report["preflight"] = e.preflight(client, CatalogSupplier(client), probe)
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
            bound = LIVE_PROBES[:limit] if opts.command == "validate-fixture" else ()
            queue, unchecked, report["coverage"] = e.grouped_candidates(
                catalog, terms, opts.command, previous, history.last_checks(),
                archive_priorities(config.get("archive_csv", ARCHIVE)), limit, bound,
                pending_review=history.pending_review() if opts.command == "quick-refresh" else None)
        if opts.command == "validate-fixture":
            report["coverage"].update(discovery_universe=len(queue), unchecked=0)
            unchecked = []
        supplier = CatalogSupplier(client)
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
                                 withdrawal_rate=config["market_withdrawal_fee_rate"])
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
        if client is not None:
            client.close_market()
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
        if (rows and api_errors == len(rows) and not economic) or (opts.command == "validate-fixture" and not economic):
            report.update(status="FAILED", message="No product completed live economic validation")
        elif problems or unchecked:
            report.update(status="PARTIAL",
                          message=f"{len(report['unchecked_ids'])} unchecked and {problems} incomplete or unverified.")
        active, lost = apply_transitions(rows, previous)
        carried = carry_prior_opportunities(rows, history, finished, config["minimum_supplier_rating"],
                                            config["market_withdrawal_fee_rate"])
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


def replay_archive(folder):
    rows = [row for row in v.csvread(ARCHIVE) if title(row["product_name"])]
    positive = [r for r in rows if (v.number(r["current_profit_eur"]) or 0) > 0]
    report = {"source": "Archived evidence. Pricing only. Never published as current.", "pc_steam_rows": len(rows),
              "positive_estimates": [{"sku": r["product_id"], "name": r["product_name"],
                                      "profit_eur": r["current_profit_eur"]} for r in positive],
              "states": dict(Counter(r["status"] for r in rows))}
    write_json(folder / "archive-replay.json", report)
    print(f"{len(rows)} archived PC Steam rows, {len(positive)} historical positives. No API requests or publishing.")
    return 0


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=(*MODES, "check", "replay-archive", "seed-catalog"))
    default_config = ROOT / "config.json"
    parser.add_argument("--config", type=Path, default=default_config if default_config.exists() else ROOT / "config.example.json")
    parser.add_argument("--state-dir", type=Path, help="Separate folder for the SQLite ledger and request audit")
    parser.add_argument("--limit", type=int, help="Maximum new candidates, in addition to previously profitable products")
    parser.add_argument("--all", action="store_true", help="Full Scan only. Check every discoverable candidate")
    parser.add_argument("--refresh-catalog", action="store_true", help="Full Scan or Promotion Scan. Retrieve all live SampleSupplier catalog pages first")
    parser.add_argument("--targets", type=Path, help="Targeted Scan only. Manifest generated by the archive replay")
    parser.add_argument("--plan-only", action="store_true", help="Targeted Scan only. Validate the manifest without API or state access")
    parser.add_argument("--supplier-archive", type=Path, help="Seed Catalog only. Directory with validated SampleSupplier pages and manifest")
    parser.add_argument("--local-only", action="store_true", help="Skip Workbook publishing")
    return parser


def main(argv=None, *, job=None):
    parser = make_parser()
    opts = parser.parse_args(argv)
    if (opts.limit is not None and (opts.limit < 1 or opts.command not in {"full-scan", "promotion-scan", "validate-fixture", "targeted-scan"})
            or opts.command == "validate-fixture" and opts.limit is not None and opts.limit > len(LIVE_PROBES)
            or opts.all and (opts.command != "full-scan" or opts.limit is not None)
            or opts.refresh_catalog and opts.command not in {"full-scan", "promotion-scan"}
            or (opts.targets is not None) != (opts.command == "targeted-scan")
            or opts.plan_only and opts.command != "targeted-scan"):
        parser.error("This combination of mode, discovery limit and catalog options is unsupported")
    try:
        if opts.command == "targeted-scan":
            from replay_coverage import load_targets

            opts.target_queue = load_targets(opts.targets)
            if opts.plan_only:
                print(f"{len(opts.target_queue[:opts.limit]):,} recovered candidates ready for targeted verification. Zero API requests.")
                return 0
        config = read_config(opts.config)
        terms = e.promotion_terms(config["promotion_csv"])
        default_state = {"validate-fixture": "validation-state", "targeted-scan": "targeted-state"}
        folder = (opts.state_dir or ROOT / default_state.get(opts.command, "state")).resolve()
        if opts.command == "check":
            count = len(read_catalog(config["catalog_seed"])["entries"])
            print(f"Ready. {count} archived supplier mappings and {len(terms)} imported promotion terms. Zero API requests.")
            return 0
        folder.mkdir(parents=True, exist_ok=True)
        with nullcontext() if job else run_lock(folder):
            if opts.command == "replay-archive":
                return replay_archive(folder)
            if opts.command == "seed-catalog":
                if not opts.supplier_archive or not config["bulk_csvs"]:
                    parser.error("Seed Catalog requires --supplier-archive and bulk_csvs in the config")
                result = build_catalog(archive_pages(opts.supplier_archive), bulk_metrics(config["bulk_csvs"]),
                                       folder / "catalog.json.gz", "Operator-provided archive")
                print(f"Seeded {len(result['entries'])} SampleSupplier mappings.")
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
                                                           config["market_withdrawal_fee_rate"]):
                            return 3
                    else:
                        job.update(publication="preserved_prior_snapshot")
                return 2 if report["status"] == "FAILED" else 1 if report["status"] == "PARTIAL" else 0
            finally:
                history.close()
    except (ValueError, OSError, KeyError, TypeError, v.InvalidOperation) as exc:
        print(redact(str(exc)) if type(exc) is ValueError else f"Scanner setup failed ({type(exc).__name__}).",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
