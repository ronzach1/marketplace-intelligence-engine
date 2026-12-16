"""Reclassify a saved complete scan and prepare a local targeted-scan manifest."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import engine as e
import validated as v
from history import write_json
from suppliers import MARKET_ID, SUPPLIER_ID, marketplace_title, read_catalog, title


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def load_targets(path):
    document = read_json(path)
    if (not isinstance(document, dict) or document.get("schema_version") != 1
            or not isinstance(document.get("targets"), list)):
        raise ValueError("Invalid targeted scan manifest")
    queue = {}
    for target in document["targets"]:
        if not isinstance(target, dict):
            raise ValueError("Invalid target manifest entry")
        sku, candidates, sales = target.get("sku"), target.get("candidates"), target.get("archived_30d_sales")
        if (not isinstance(sku, str) or not MARKET_ID.fullmatch(sku) or sku in queue
                or type(sales) is not int or sales < e.MIN_SALES
                or not isinstance(candidates, list) or not candidates
                or not all(isinstance(candidate, dict) for candidate in candidates)
                or not marketplace_title(target.get("archived_market_name"), candidates, sku)):
            raise ValueError("Target manifest contains an invalid or duplicate Market candidate")
        supplier_ids = set()
        for candidate in candidates:
            product = candidate.get("supplier_id")
            if (candidate.get("supplier") != "SampleSupplier" or candidate.get("market_id") != sku
                    or not isinstance(product, str) or not SUPPLIER_ID.fullmatch(product) or product in supplier_ids):
                raise ValueError("Target manifest contains an invalid or duplicate supplier mapping")
            supplier_ids.add(product)
        queue[sku] = candidates
    if not queue:
        raise ValueError("Target manifest contains no recovered candidates")
    return list(queue.items())


class ArchivedSales:
    def __init__(self, directory):
        self.directory = directory
        self.first = self.last = None

    def get(self, label, path, params):
        if path != e.DEMAND_ROUTE or "productIds[]" in params or params["daysNumber"] != 30:
            raise ValueError("Archive only contains unfiltered 30-day bestseller pages")
        capture = read_json(self.directory / f"page_{params['page']:05d}.json")
        if capture["daysNumber"] != 30:
            raise ValueError("Archive contains an unexpected demand window")
        self.last = datetime.fromisoformat(capture["collectedAt"])
        self.first = self.first or self.last
        return capture["response"], 200, self.last


def archived_marketplace(directory, ids):
    items = {}
    for path in sorted(directory.glob("page_*.json")):
        for item in read_json(path)["response"]["data"]:
            sku = str(item.get("id"))
            if sku in ids and item.get("name"):
                items[sku] = item
    return items


def historical_bound(row, tracked, freshness):
    retail = row.get("retail", {})
    sources = row["supplier_checks"]
    if (tracked or row["demand"]["errors"] or not sources or not row.get("simulations")
            or retail.get("retail_status") != "Complete" or "market_cheapest_final_eur" not in retail
            or any(source["status"] not in {"Complete", "Unavailable"} for source in sources)):
        return False
    observed = min(datetime.fromisoformat(at) for at in
                   [retail["retail_first_at"], *(source["checked_at"] for source in sources)])
    # The archived checked_at follows simulations. A proof still fresh then
    # was also fresh before the first simulation.
    if datetime.fromisoformat(row["checked_at"]) >= observed + freshness:
        return False
    prices = {**retail, "retail_at": datetime.fromisoformat(retail["retail_at"]),
              "market_cheapest_base_eur": v.D(retail["market_cheapest_base_eur"]),
              "market_cheapest_final_eur": v.D(retail["market_cheapest_final_eur"])}
    cost = min(v.D(tier["cost"]) + v.D(row["reserve"]) for listing in row["listings"] for tier in listing["tiers"])
    bound = e.proceeds_bound(prices, row.get("term"))
    return bound is not None and cost >= bound


def replay(run, demand_pages=None, market_catalog=None, freshness_minutes=10):
    catalog = read_catalog(run / "checkpoint" / "catalog.json.gz")
    catalog_by_id = defaultdict(list)
    for entry in catalog["entries"]:
        catalog_by_id[entry["market_id"]].append(entry)
    rows = read_json(run / "discovery-evaluations.json")
    evidence = read_json(run / "coverage.json")
    if len(rows) != len({row["sku"] for row in rows}) or len(rows) != evidence["coverage"]["checked"]:
        raise ValueError("Discovery evaluations do not reconcile with the scan audit")
    marketplace = archived_marketplace(market_catalog, set(catalog_by_id)) if market_catalog else {}
    tracked = {row["sku"] for row in read_json(run / "evaluations.json")
               if row.get("previous_state") in {"positive", "lost"}}
    counts, targets, fallback_priority = Counter(), [], set(tracked)
    for row in rows:
        sku, counts_30 = row["sku"], row["demand"]["counts"].get("30")
        live_name = row["demand"]["names"].get("30")
        entries = catalog_by_id.get(sku) or row["candidates"]
        source = marketplace.get(sku, {})
        metadata = {key: source[key] for key in ("platform", "deliveryType", "delivery_type", "type") if source.get(key)}
        if metadata:
            entries = [{**entry, "market_metadata": {**metadata, **entry.get("market_metadata", {})}} for entry in entries]
        cached = next((entry["market_name"] for entry in entries if entry.get("market_name")), "")
        name = live_name or source.get("name") or cached
        identity = marketplace_title(name, entries, sku)
        if v.promo_active(row.get("term"), datetime.fromisoformat(row["checked_at"])) or any(
                entry.get("supply_change") or (v.number(entry.get("archived_30d")) or 0) >= e.MIN_SALES
                for entry in entries):
            fallback_priority.add(sku)
        counts["candidates"] += 1
        counts["verified_pc_steam_by_title"] += bool(identity)
        counts["steam_with_unverified_demand"] += bool(identity) and counts_30 is None
        counts["unverified_demand"] += counts_30 is None
        counts["market_title_unavailable"] += not name
        counts["demand_qualified_pc_steam"] += bool(identity) and counts_30 is not None and counts_30 >= e.MIN_SALES
        counts["still_outside_or_unconfirmed_among_prior_rejects"] += not identity and row["status"] == "Outside PC Steam scope"
        if (identity and row["status"] == "Outside PC Steam scope"
                and counts_30 is not None and counts_30 >= e.MIN_SALES):
            counts["recovered_with_supplier_title_match"] += any(
                title(entry.get("supplier_name"), supplier=True, metadata={"platform": "Steam", "type": "key"}) == identity
                for entry in entries)
            candidates = [{**{key: entry[key] for key in ("supplier", "supplier_id", "market_id", "supplier_name",
                                                         "market_metadata") if key in entry},
                           "market_name": live_name} for entry in entries]
            targets.append({"sku": sku, "archived_market_name": live_name, "archived_30d_sales": counts_30,
                            "candidates": candidates})
        if historical_bound(row, sku in tracked, timedelta(minutes=freshness_minutes)):
            counts["products_with_proven_nonpositive_bound"] += 1
            counts["historical_simulation_calls_skippable"] += len(row["simulations"])
            counts["historical_positive_products_skipped"] += row["status"] in v.POSITIVE
    targets.sort(key=lambda target: (-target["archived_30d_sales"], target["sku"]))
    counts["recovered_for_targeted_pricing"] = len(targets)
    report = {"source_run": evidence["id"], "coverage": dict(counts)}
    if demand_pages:
        source = ArchivedSales(demand_pages)
        ranked = e.ranked_demand(source, {row["sku"] for row in rows})
        if "error" in ranked:
            raise ValueError(ranked["error"])
        missing = len(fallback_priority - ranked["rows"].keys())
        report["ranked_replay"] = {
            **{key: value for key, value in ranked.items() if key != "rows"},
            "matched_candidates_in_prefix": len(ranked["rows"]),
            "archived_seconds": round((source.last - source.first).total_seconds(), 3),
            "modeled_fallback_candidates": missing,
            "modeled_fallback_requests": -(-missing // e.DEMAND_BATCH_SIZE),
        }
        requests = Counter(row["request"] for row in read_json(run / "requests.json"))
        final_30d = -(-evidence["coverage"]["final_rechecks"] // e.DEMAND_BATCH_SIZE)
        display = 2 * -(-evidence["active_count"] // e.DEMAND_BATCH_SIZE)
        demand = ranked["pages"] + report["ranked_replay"]["modeled_fallback_requests"] + final_30d + display
        cold = requests["Market demand"] - demand + counts["historical_simulation_calls_skippable"]
        report["request_savings_replay"] = {
            "baseline_marketplace_requests": sum(requests.values()),
            "baseline_demand_requests": requests["Market demand"],
            "modeled_demand_requests": demand,
            "demand_requests_avoided": requests["Market demand"] - demand,
            "simulation_requests_avoided": counts["historical_simulation_calls_skippable"],
            "catalog_requests_avoided_if_cache_is_fresh": requests["SampleSupplier catalog"],
            "request_savings_before_new_pricing_cold": cold,
            "request_savings_before_new_pricing_warm": cold + requests["SampleSupplier catalog"],
        }
    return report, {"schema_version": 1, "source_run": evidence["id"], "targets": targets}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="Saved complete-scan audit directory")
    parser.add_argument("--demand-pages", type=Path, help="Saved unfiltered 30-day leaderboard pages")
    parser.add_argument("--market-catalog", type=Path, help="Saved Market catalog pages used to fill missing historical titles")
    parser.add_argument("--targets", type=Path, required=True, help="Destination for the targeted scan manifest")
    parser.add_argument("--report", type=Path, required=True, help="Destination for the corrected coverage report")
    opts = parser.parse_args()
    if opts.targets.resolve() == opts.report.resolve() or any(opts.run.resolve() in path.resolve().parents
                                                              for path in (opts.targets, opts.report)):
        parser.error("Use distinct output files outside the archived run")
    report, manifest = replay(opts.run, opts.demand_pages, opts.market_catalog)
    write_json(opts.targets, manifest)
    write_json(opts.report, report)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
