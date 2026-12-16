"""Candidate selection, live evidence validation and offer economics."""

from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import ROUND_DOWN
from typing import Mapping

import validated as v
from suppliers import MARKET_ID, Supplier, marketplace_title, title

D = v.D
STANDARD = {"standard_rate": "0.085", "standard_fixed_eur": "0.55"}
WINDOWS = (90, 30, 7)
OWN = {"fixture internal seller"}
MIN_SALES = 11
MIN_WEEKLY_SALES = 4
MIN_MARGIN = D("-7")
NEAR = "NEAR PROFITABLE"
OPPORTUNITIES = v.POSITIVE | {NEAR}
TRACKED = {"positive", "near", "lost"}
MIN_SUPPLIER_RATING = D("3.85")
DEMAND_ROUTE = "/demand/ranking"
DEMAND_PAGE_SIZE = 100
DEMAND_BATCH_SIZE = 25


def promotion_terms(path):
    result = {}
    for term in v.csvread(path):
        sku = term["product_id"]
        if not MARKET_ID.fullmatch(sku) or sku in result:
            raise ValueError("Invalid or duplicate promotion Market ID")
        v.validate_fees(term, "promo")
        cap = v.positive(term["cap_eur"])
        start, end = (datetime.fromisoformat(term[key]) for key in ("starts_cet", "ends_cet"))
        if cap is None or cap != v.money(cap) or start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError("Invalid promotion cap or timezone-aware window")
        result[sku] = term
    return result


def grouped_candidates(catalog, terms, mode, previous, last_checks, archive, limit, bounded_ids=(),
                       include_unrecognized=False, pending_review=None):
    """Build the review queue without dropping weak or missing historical bulk spreads."""
    all_candidates = defaultdict(list)
    eligible = {sku for sku, term in terms.items() if v.promo_active(term, v.now())}
    counts = Counter()
    for entry in catalog["entries"]:
        sku = entry["market_id"]
        if (not include_unrecognized and entry["market_name"]
                and not title(entry["market_name"], metadata=entry.get("market_metadata"))):
            counts["outside_marketplace_scope"] += 1
            continue
        all_candidates[sku].append(entry)
    tracked = {sku for sku, state in previous.items() if state["state"] in TRACKED}
    for sku in tracked:
        by_id = {(r["supplier"], r["supplier_id"]): r for r in all_candidates[sku]}
        for row in previous[sku]["candidates"]:
            by_id.setdefault((row["supplier"], row["supplier_id"]), row)
        all_candidates[sku] = list(by_id.values())
    watch = {sku for sku, profit in archive.items() if profit > 0
             and sku in all_candidates and sku not in previous}
    priority = tracked | watch
    if mode == "quick-refresh":
        for sku, candidates in (pending_review or {}).items():
            by_id = {(r["supplier"], r["supplier_id"]): r for r in all_candidates[sku]}
            for row in candidates:
                by_id.setdefault((row["supplier"], row["supplier_id"]), row)
            all_candidates[sku] = list(by_id.values())
        priority |= (pending_review or {}).keys()
        universe = priority
    elif mode == "promotion-scan":
        universe = (eligible & all_candidates.keys()) | priority
    else:
        universe = set(all_candidates)
    counts.update(promotion_active_ids=len(eligible),
                  promotion_without_supplier_candidate=len(eligible - all_candidates.keys()),
                  tracked_prior=len(tracked), archived_watch=len(watch), discovery_universe=len(universe))

    def rank(sku):
        estimates = []
        demand = None
        checked = last_checks.get(sku, "")
        changed = False
        for item in all_candidates[sku]:
            bulk, cost = (v.number(item.get(key)) for key in ("bulk_base", "supplier_hint"))
            if bulk is not None and cost is not None:
                estimates.append(bulk * D("0.901") - D("0.55") - cost)
            observed = v.number(item.get("archived_30d"))
            if observed is not None:
                demand = observed
            if item.get("supply_change") and checked < (catalog.get("observed_at") or ""):
                changed = True
        archived_profit = archive.get(sku, D(0))
        return (not changed, checked, archived_profit <= 0, demand is None or demand < MIN_SALES,
                -max(estimates, default=D(0)), sku)

    if bounded_ids:
        # Integration probes use known IDs and an isolated database.
        chosen = list(dict.fromkeys(bounded_ids))
    else:
        ordinary = sorted(universe - priority, key=rank)
        # Alternate the ranked queue with ID order so bulk-missing rows enter bounded scans.
        ranked = iter(ordinary)
        by_id = iter(sorted(ordinary, key=lambda sku: (last_checks.get(sku, ""), sku)))
        budget = len(ordinary) if limit is None else min(limit, len(ordinary))
        chosen = sorted(priority & universe)
        included = set(chosen)
        for index in range(budget):
            source = by_id if index % 5 == 4 else ranked
            sku = next((sku for sku in source if sku not in included))
            chosen.append(sku)
            included.add(sku)
    counts["planned"] = len(chosen)
    counts["unchecked"] = len(universe - set(chosen))
    return [(sku, all_candidates.get(sku, [])) for sku in chosen], sorted(universe - set(chosen)), dict(counts)


def empty_demand():
    return {"counts": {}, "names": {}, "checked": {}, "states": {}, "errors": []}


def demand_state(entry, window=30):
    """Read a state from new evidence or an older checkpoint."""
    state = entry.get("states", {}).get(window)
    if state is not None:
        return state
    count = entry["counts"].get(window)
    if count is not None:
        return "observed" if count else "explicit_zero"
    return "omitted" if window in entry["checked"] else "failed"


def meets_steam_demand(row):
    demand = row["demand"]
    return (demand_eligibility(demand) is None
            and bool(marketplace_title(demand["names"].get(30), row["candidates"], row["sku"])))


def demand_eligibility(demand):
    counts, checked = demand["counts"], demand["checked"]
    missing = None
    for window, minimum in ((30, MIN_SALES), (7, MIN_WEEKLY_SALES)):
        actual = counts.get(window, counts.get(str(window)))
        if type(actual) is not int or (window not in checked and str(window) not in checked):
            missing = missing or (window, minimum)
        elif actual < minimum:
            return "Demand below threshold", f"Fewer than {minimum} sales in the previous {window} days"
    if missing:
        return "Demand unverified", f"No verified {missing[0]}-day sales count"
    return None


def add_weekly_demand(client, inputs, ids):
    eligible = [sku for sku in ids if inputs[sku]["counts"].get(30, -1) >= MIN_SALES]
    for offset in range(0, len(eligible), DEMAND_BATCH_SIZE):
        if client.denied:
            break
        for sku, extra in demand_batch(client, eligible[offset:offset + DEMAND_BATCH_SIZE], windows=(7,)).items():
            merge_demand(inputs[sku], extra)


def merge_demand(entry, extra):
    for key in ("counts", "names", "checked", "states"):
        entry[key].update(extra[key])
    entry["errors"].extend(extra["errors"])


def sales_record(item):
    item = v.obj(item)
    sku = str(item.get("productId"))
    sold, name = item.get("soldItemsQuantity"), item.get("productName")
    if not MARKET_ID.fullmatch(sku) or type(sold) is not int or sold < 0 or not isinstance(name, str) or not name.strip():
        return None
    return sku, (sold, name)


def set_demand(entry, window, at, row, omitted="omitted"):
    entry["checked"][window] = at
    if row is None:
        entry["states"][window] = omitted
        return
    entry["counts"][window], entry["names"][window] = row
    entry["states"][window] = "observed" if row[0] else "explicit_zero"


def demand_batch(client, ids, windows=WINDOWS):
    """Use the previously validated productIds[] argument on the documented sales route."""
    result = {sku: empty_demand() for sku in ids}
    for window in windows:
        rows, pages, total = {}, [], None
        for page in range(1, 6):
            payload, status, at = client.get("Market demand", DEMAND_ROUTE, {
                "daysNumber": window, "page": page, "itemsPerPage": DEMAND_PAGE_SIZE, "productIds[]": list(ids),
            })
            meta = v.obj(v.obj(payload).get("meta"))
            items = v.obj(payload).get("data")
            count = meta.get("totalResults")
            if (status != 200 or not isinstance(items, list) or type(count) is not int or not 0 <= count <= len(ids)
                    or total is not None and total != count or meta.get("page") != page
                    or meta.get("itemsPerPage") != DEMAND_PAGE_SIZE):
                error = f"{window}d demand lookup failed or was incomplete ({status})"
                break
            total = count
            pages.append(at)
            for item in items:
                record = sales_record(item)
                if record is None or record[0] not in result or record[0] in rows:
                    error = f"{window}d demand returned an unexpected or duplicate product record"
                    break
                rows[record[0]] = record[1]
            else:
                if len(rows) == total:
                    error = ""
                    break
                if len(rows) < total and items:
                    continue
                error = f"{window}d demand pagination count mismatch"
            break
        else:
            error = f"{window}d demand pagination limit reached"
        for sku, entry in result.items():
            if error:
                entry["errors"].append(error)
                entry["states"][window] = "failed"
                continue
            set_demand(entry, window, min(pages), rows.get(sku))
    return result


def ranked_demand(client, ids):
    return ranked_for_ids(read_ranked_demand(client.get), ids)


def ranked_for_ids(ranked, ids):
    if "error" in ranked:
        return ranked
    return {key: ranked[key] for key in ("at", "pages", "duplicates", "total")} | {
        "rows": {sku: (sales, name) for sku, (sales, name, _) in ranked["rows"].items() if sku in ids}
    }


def read_ranked_demand(get, *, minimum=MIN_SALES, max_pages=1000):
    """Return the unfiltered 30-day ranking through the first below-cutoff row's page."""
    seen, at, total, previous, duplicates = {}, None, None, None, 0
    for page in range(1, max_pages + 1):
        payload, status, observed = get("Market demand", DEMAND_ROUTE, {
            "daysNumber": 30, "page": page, "itemsPerPage": DEMAND_PAGE_SIZE,
        })
        body = v.obj(payload)
        meta, items = v.obj(body.get("meta")), body.get("data")
        count = meta.get("totalResults")
        if (status != 200 or type(count) is not int or count < 0 or total not in (None, count)
                or meta.get("page") != page or meta.get("itemsPerPage") != DEMAND_PAGE_SIZE
                or not isinstance(items, list)
                or len(items) != min(DEMAND_PAGE_SIZE, max(0, count - (page - 1) * DEMAND_PAGE_SIZE))):
            return {"error": f"Ranked demand page {page} failed or had inconsistent pagination ({status})"}
        at, total = at or observed, count
        for item in items:
            record = sales_record(item)
            if record is None:
                return {"error": f"Ranked demand page {page} had an invalid product record"}
            sku, row = record
            if previous is not None and row[0] > previous:
                return {"error": f"Ranked demand page {page} was out of sales order"}
            previous = row[0]
            if sku in seen:
                if seen[sku][:2] != row:
                    return {"error": f"Ranked demand page {page} had conflicting duplicate evidence"}
                duplicates += 1
            else:
                seen[sku] = (*row, observed.isoformat())
        exhausted = page * DEMAND_PAGE_SIZE >= total
        if exhausted or previous is not None and previous < minimum:
            return {"at": at.isoformat(), "pages": page, "duplicates": duplicates, "total": total,
                    "finished_at": observed.isoformat(), "last_sales": previous, "exhausted": exhausted,
                    "rows": seen}
    return {"error": "Ranked demand exceeded the page limit"}


def discovery_demand(client, ids, ranked=None):
    if ranked is None or "error" in ranked:
        return demand_batch(client, ids, windows=(30,))
    at = datetime.fromisoformat(ranked["at"])
    result = {sku: empty_demand() for sku in ids}
    for sku, entry in result.items():
        set_demand(entry, 30, at, ranked["rows"].get(sku), omitted="absent_from_ranked")
    return result


def display_demand(client, rows):
    """Add display windows to verified positive rows without changing eligibility."""
    by_id = {row["sku"]: row for row in rows if row["status"] in OPPORTUNITIES}
    ids = list(by_id)
    for offset in range(0, len(ids), DEMAND_BATCH_SIZE):
        if client.denied:
            break
        for sku, extra in demand_batch(client, ids[offset:offset + DEMAND_BATCH_SIZE], windows=(90,)).items():
            row = by_id[sku]
            demand = row["demand"]
            expected = marketplace_title(row["name"], row["candidates"], sku)
            for window, name in list(extra["names"].items()):
                if marketplace_title(name, row["candidates"], sku) != expected:
                    extra["errors"].append(f"{window}d display title differs from verified identity")
                    extra["states"][window] = "failed"
                    for key in ("counts", "names", "checked"):
                        extra[key].pop(window, None)
            for key in ("counts", "names", "checked", "states"):
                demand.setdefault(key, {}).update(extra[key])
            demand["display_errors"] = extra["errors"]


def preflight(client, supplier, product):
    sku = product["product_id"]
    _, inventory = supplier.inventory(product["supplier_product_id"], sku, product["product_name"])
    checks = {"SampleSupplier embedded product and exact mapping": {
        "ok": inventory["status"] in {"Complete", "Unavailable"}, "detail": inventory["reason"] or "Complete"}}
    if inventory["http"] == 403:
        for name in ("Marketplace session", "Market US retail", "Market seller pricing simulation"):
            checks[name] = {"ok": False, "detail": "Skipped after SampleSupplier HTTP 403"}
        return checks
    auth, code = client.login()
    checks["Marketplace session"] = {"ok": auth, "detail": f"HTTP {code}"}
    if not auth:
        checks.update({"Market US retail": {"ok": False, "detail": "Skipped after session failure"},
                       "Market seller pricing simulation": {"ok": False, "detail": "Skipped after session failure"}})
        return checks
    retail = v.retail_read(client, sku, OWN)
    checks["Market US retail"] = {"ok": retail["retail_status"] == "Complete", "detail": retail["retail_status"]}
    probe = retail.get("market_cheapest_base_eur", D("12.00")).quantize(v.CENT, ROUND_DOWN)
    trial = v.simulation(client, sku, probe if probe > 0 else D("12.00"), {})
    checks["Market seller pricing simulation"] = {"ok": v.valid_simulation(trial),
                                              "detail": f"HTTP {trial['simulation_http']}"}
    return checks


def offer_economics(offer, product, term, retail, trials, reserve, supplier_at, freshness, withdrawal_rate):
    results = []
    for minimum, maximum, cost in offer.tiers:
        assessments = [v.assess_trial(product, term, cost + reserve, retail["market_cheapest_final_eur"], trial, withdrawal_rate)
                       for trial in trials]
        chosen = v.choose(assessments)
        expires = None
        if chosen["status"] in v.POSITIVE | {v.CONFIRMED_NEGATIVE}:
            expires = min(supplier_at, retail["retail_first_at"], chosen["simulation_at"]) + freshness
            if v.promo_active(term, chosen["simulation_at"]):
                expires = min(expires, datetime.fromisoformat(term["ends_cet"]))
        profit = chosen.get("current_profit_eur")
        results.append({**chosen, "minimum": minimum, "maximum": maximum, "cost": cost, "valid_until": expires,
                        "roi": profit / cost if profit is not None else None})
    return {"supplier": offer.supplier, "supplier_id": offer.product_id, "supplier_name": offer.product_name,
            "offer_id": offer.offer_id, "merchant": offer.merchant, "rating": offer.rating,
            "rating_count": offer.rating_count, "order_count": offer.order_count,
            "stock": offer.stock, "minimum_order": offer.minimum_order, "tiers": results, "checked_at": supplier_at}


def tier_rows(evaluation):
    for listing in evaluation.get("listings", ()):
        for tier in listing["tiers"]:
            yield listing, tier


def reprice_evidence(row, withdrawal_rate):
    """Reprice the originally assessed trials and keep the original evidence decisions."""
    previous_rate = v.number(row.get("withdrawal_fee_rate"))
    if previous_rate == withdrawal_rate:
        return False
    evidence_rate = v.number(row.get("simulation_evidence_withdrawal_rate", previous_rate)) or v.D(0)
    trials_by_base = {}
    for saved in row.get("simulations", []):
        trial = {**saved, **{key: v.number(saved.get(key)) for key in
                            ("tested_base_eur", "other_income_eur", "other_buyer_eur", "business_income_eur")}}
        if isinstance(trial["simulation_at"], str):
            trial["simulation_at"] = datetime.fromisoformat(trial["simulation_at"])
        trials_by_base[trial["tested_base_eur"]] = trial
    retail = row["retail"]
    replay_retail = {**retail, **{key: v.number(retail[key]) for key in
                                ("market_cheapest_base_eur", "market_cheapest_final_eur")}}
    if isinstance(retail["retail_at"], str):
        replay_retail["retail_at"] = datetime.fromisoformat(retail["retail_at"])
    term = row.get("term")
    try:
        trials = v.select_simulation_trials(replay_retail, term, trials_by_base.__getitem__)
    except KeyError:
        # Missing original attempts cannot substantiate a recalculated quote.
        trials = []
    ceiling = replay_retail["market_cheapest_final_eur"]
    reserve = v.number(row["reserve"])
    complete = v.POSITIVE | {v.CONFIRMED_NEGATIVE}
    for listing in row["listings"]:
        updated = []
        for tier in listing["tiers"]:
            if tier["status"] not in complete:
                updated.append(tier)
                continue
            old_expiry = tier["valid_until"]
            cost = tier["cost"]
            assessments = [v.assess_trial(STANDARD, term, cost + reserve, ceiling, trial, withdrawal_rate,
                                          evidence_withdrawal_rate=evidence_rate) for trial in trials]
            # An unresolved alternative did not invalidate this originally complete tier.
            chosen = v.choose([trial for trial in assessments if trial.get("status") in complete])
            expiry = None
            if old_expiry and chosen["status"] in complete:
                prior = tier["simulation_at"]
                prior = datetime.fromisoformat(prior) if isinstance(prior, str) else prior
                expiry = old_expiry - max(timedelta(0), prior - chosen["simulation_at"])
            profit = chosen.get("current_profit_eur")
            updated.append({**chosen, "minimum": tier["minimum"], "maximum": tier["maximum"], "cost": cost,
                            "valid_until": expiry, "roi": profit / cost if profit is not None else None})
        listing["tiers"] = updated
    row["withdrawal_fee_rate"] = withdrawal_rate
    row["simulation_evidence_withdrawal_rate"] = evidence_rate
    return True


def select_economics(evaluation, at):
    """Reduce an evaluation to one display offer and a total counted once per listing."""
    active, negative, per_listing = [], [], defaultdict(list)
    unresolved = any(source["status"] in {"Incomplete", "Mapping failure"} for source in evaluation["supplier_checks"])
    for listing, tier in tier_rows(evaluation):
        if tier["valid_until"] is None or tier["valid_until"] <= at:
            unresolved = True
            continue
        if tier["status"] in v.POSITIVE:
            active.append((listing, tier))
            per_listing[(listing["supplier"], listing["offer_id"])].append(tier)
        elif tier["status"] == v.CONFIRMED_NEGATIVE:
            negative.append((listing, tier))
    if active:
        main = min(active, key=lambda r: (r[1]["cost"], -r[1]["current_profit_eur"], r[0]["offer_id"]))
        qty = sum(max(t["maximum"] for t in tiers) for tiers in per_listing.values())
        expiry = min(tier["valid_until"] for _, tier in active)
        if unresolved and main[1]["status"] == "PROMO ONLY" and any(
                sim["simulation_http"] != 200 for sim in evaluation.get("simulations", [])):
            return None, 0, None, "Incomplete", True
        return main, qty, expiry, main[1]["status"], unresolved
    if negative and not unresolved:
        main = max(negative, key=lambda r: (r[1]["current_margin_pct"], r[1]["current_profit_eur"], r[0]["offer_id"]))
        status = NEAR if qualifying_tier(main[1]) else v.CONFIRMED_NEGATIVE
        return main, 0, min(tier["valid_until"] for _, tier in negative), status, False
    return None, 0, None, "Incomplete", unresolved


def qualifying_tier(tier):
    return (tier["status"] in v.POSITIVE or tier["status"] == v.CONFIRMED_NEGATIVE
            and tier["current_margin_pct"] >= MIN_MARGIN)


def near_stock(row, at):
    positive, qualified = defaultdict(int), defaultdict(int)
    for listing, tier in tier_rows(row):
        if tier["valid_until"] is None or tier["valid_until"] <= at or not qualifying_tier(tier):
            continue
        key = listing["supplier"], listing["offer_id"]
        qualified[key] = max(qualified[key], tier["maximum"])
        if tier["status"] in v.POSITIVE:
            positive[key] = max(positive[key], tier["maximum"])
    return sum(quantity - positive[key] for key, quantity in qualified.items())


def proceeds_bound(retail, term, withdrawal_rate=v.DEFAULT_WITHDRAWAL_RATE, margin_floor=D(0)):
    """Upper bound for every fee model and seller base this evaluator can accept."""
    base = v.positive(retail.get("market_cheapest_base_eur"))
    if base is None:
        return None
    base = base.quantize(v.CENT, ROUND_DOWN)
    if base <= 0:
        return None
    def ceiling(price, rate, fixed):
        return v.modeled_proceeds(price, rate, fixed) * (1 - withdrawal_rate) - price * margin_floor / 100

    maximum = ceiling(base, STANDARD["standard_rate"], STANDARD["standard_fixed_eur"])
    if term is not None:
        cap = v.positive(term.get("cap_eur"))
        rate, fixed = (v.number(term.get(key)) for key in ("promo_rate", "promo_fixed_eur"))
        if cap is None or rate is None or not 0 <= rate < 1 or fixed is None or fixed < 0:
            return None
        # The term can become active while a request is pending. Including it even
        # outside its window only raises the ceiling and preserves candidate coverage.
        maximum = max(maximum, ceiling(min(base, cap), rate, fixed))
    return maximum


def rating_eligibility(rating, minimum):
    if rating is None:
        return "missing_rating"
    return "below_minimum" if rating < minimum else "eligible"


def evaluate(client, suppliers: Mapping[str, Supplier], sku, candidates, demand, term, reserve, freshness,
             tracked=False, minimum_supplier_rating=MIN_SUPPLIER_RATING, withdrawal_rate=v.DEFAULT_WITHDRAWAL_RATE):
    counts, names = demand["counts"], demand["names"]
    best_name = names.get(30) or names.get(90) or names.get(7)
    known_names = {marketplace_title(row["market_name"], candidates, sku) for row in candidates if row.get("market_name")}
    row = {"sku": sku, "name": best_name or next((r["market_name"] for r in candidates if r.get("market_name")), sku),
           "candidates": candidates, "demand": demand, "supplier_checks": [], "listings": [],
           "reserve": reserve, "term": term, "activation": "UNVERIFIED", "withdrawal_fee_rate": withdrawal_rate,
           "eligibility_policy": 1}
    if not candidates:
        return {**row, "status": "Mapping failure", "reason": "No direct SampleSupplier candidate found"}
    identity = marketplace_title(row["name"], candidates, sku)
    if best_name and (not identity or any(marketplace_title(name, candidates, sku) != identity for name in names.values())):
        return {**row, "status": "Mapping failure", "reason": "Market demand titles conflict or are outside PC Steam keys"}
    eligibility = demand_eligibility(demand)
    if eligibility:
        status, reason = eligibility
        return {**row, "status": status, "reason": reason}
    if not best_name and (len(known_names) != 1 or not identity):
        return {**row, "status": "Mapping failure", "reason": "No exact marketplace title for identity verification"}
    inventory = {}
    row["supplier_rating_policy"] = {"minimum": minimum_supplier_rating, "excluded_offers": []}
    for candidate in candidates:
        supplier = suppliers.get(candidate["supplier"])
        if supplier is None:
            row["supplier_checks"].append({"status": "Incomplete", "http": None,
                                           "reason": "Supplier adapter unavailable",
                                           "supplier_id": candidate["supplier_id"]})
            continue
        offers, source = supplier.inventory(candidate["supplier_id"], sku, row["name"], identity)
        row["supplier_checks"].append(source)
        for offer in offers:
            key = (offer.supplier, offer.offer_id)
            if key in inventory and inventory[key][0] != offer:
                return {**row, "status": "Mapping failure", "reason": "Conflicting stock duplicated across supplier products"}
            inventory[key] = (offer, source["checked_at"])
    if not inventory:
        states = {source["status"] for source in row["supplier_checks"]}
        status = "Incomplete" if "Incomplete" in states else "Mapping failure" if "Mapping failure" in states else "Unavailable"
        return {**row, "status": status, "reason": " | ".join(sorted({r["reason"] for r in row["supplier_checks"]}))}
    eligible = {}
    for key, (offer, at) in inventory.items():
        eligibility = rating_eligibility(offer.rating, minimum_supplier_rating)
        if eligibility == "eligible":
            eligible[key] = (offer, at)
        else:
            row["supplier_rating_policy"]["excluded_offers"].append({**asdict(offer), "eligibility": eligibility,
                                                                      "checked_at": at})
    if not eligible:
        excluded = row["supplier_rating_policy"]["excluded_offers"]
        has_missing = any(offer["eligibility"] == "missing_rating" for offer in excluded)
        if any(source["status"] in {"Incomplete", "Mapping failure"} for source in row["supplier_checks"]):
            return {**row, "status": "Incomplete", "reason": "No eligible stock and some supplier evidence is incomplete"}
        status = "Supplier rating missing" if has_missing else "Supplier rating below minimum"
        return {**row, "status": status, "reason": "No live offer meets the supplier rating policy"}
    inventory = eligible
    retail = v.retail_read(client, sku, OWN)
    row["retail"] = retail
    if retail["retail_status"] != "Complete":
        return {**row, "status": "Incomplete", "reason": retail["retail_status"]}
    if "market_cheapest_final_eur" not in retail:
        return {**row, "status": "Unavailable", "reason": "No comparable US competitor after seller exclusions"}
    # Simulations only test proposed bases or lower ones. The configured fee
    # models have nonnegative fees, so no supported net proceeds exceed this bound.
    upper_bound = proceeds_bound(retail, term, withdrawal_rate, MIN_MARGIN)
    cost = min(cost + reserve for offer, _ in inventory.values() for _, _, cost in offer.tiers)
    observed = min(retail["retail_first_at"], *(source["checked_at"] for source in row["supplier_checks"]
                                               if source["status"] in {"Complete", "Unavailable"}))
    if (not tracked and not demand["errors"] and upper_bound is not None and cost > upper_bound
            and v.now() < observed + freshness
            and all(source["status"] in {"Complete", "Unavailable"} for source in row["supplier_checks"])):
        row.update(status=v.CONFIRMED_NEGATIVE, reason="Verified supplier cost exceeds the qualifying margin bound",
                   nonpositive_bound={"minimum_cost_eur": cost, "maximum_proceeds_eur": upper_bound},
                   valid_until=observed + freshness)
        return row
    cache = {}
    trials = v.get_trials(client, sku, retail, term, cache)
    row["simulations"] = list(cache.values())
    row["listings"] = [offer_economics(offer, STANDARD, term, retail, trials, reserve, supplier_at, freshness, withdrawal_rate)
                       for offer, supplier_at in inventory.values()]
    return finish_evaluation(row, v.now())


def finish_evaluation(row, at):
    if not row["listings"]:
        return row
    main, qty, expiry, status, unresolved = select_economics(row, at)
    row.update(selection=main, profitable_stock=qty, valid_until=expiry, status=status,
               near_profitable_stock=near_stock(row, at), partial_inventory=unresolved, reason="")
    if status == "Incomplete":
        reasons = {tier.get("reason") for _, tier in tier_rows(row) if tier.get("reason")}
        row["reason"] = " | ".join(sorted(reasons)) or "Fresh, complete economics could not be confirmed"
        return row
    if status == v.CONFIRMED_NEGATIVE and row["demand"]["errors"]:
        row.update(status="Incomplete", reason="Marketplace demand lookup failed during the profitability refresh")
    if status in v.POSITIVE:
        demand = row["demand"]
        sold = demand["counts"].get(30)
        if sold is None or 30 not in demand["checked"]:
            row.update(status="Demand unverified", reason="No verified 30-day sales count")
        elif sold < MIN_SALES:
            row.update(status="Demand below threshold", reason="Fewer than 10 sales in the previous 30 days")
    return row


def present_evaluation(row, at):
    """Report quote age and review eligibility without rewriting the verified result."""
    expires = row.get("valid_until")
    freshness = "unverified" if expires is None else ("fresh" if expires > at else "stale")
    unresolved = {"Incomplete", "Demand unverified", "Mapping failure", "Deferred to final recheck"}
    complete = row["status"] not in unresolved and not row["demand"]["errors"] and not row.get("partial_inventory")
    row.update(presented_at=at, pricing_freshness=freshness,
               evaluation_complete=complete,
               actionable=row["status"] in v.POSITIVE and freshness == "fresh")
    return row
