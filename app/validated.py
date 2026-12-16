"""US retail and proceeds code adapted from the authenticated validation runner."""

from email.utils import parsedate_to_datetime
from pathlib import Path
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP


ROOT = Path(__file__).resolve().parent
MARKET = "US"
CENT = D("0.01")
BUYER_RATE = D("0.003")
FRESH = timedelta(minutes=10)
POSITIVE = {"STANDARD", "PROMO ENHANCED", "PROMO ONLY"}
CONFIRMED_NEGATIVE = "Confirmed nonpositive"
AUTH_FAILURES = {401, 403}
DEFAULT_WITHDRAWAL_RATE = D("0.018")


def now():
    return datetime.now(timezone.utc)


def money(value):
    return value.quantize(CENT, ROUND_HALF_UP)


def number(value):
    try:
        result = D(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def positive(value):
    result = number(value)
    return result if result is not None and result > 0 else None


def obj(value):
    return value if isinstance(value, dict) else {}


def csvread(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def retry_delay(status, header, attempt):
    if status not in {429, 500, 502, 503, 504, "Market network error", "SampleSupplier transport error"}:
        return None
    if not header:
        return 2 ** attempt
    try:
        seconds = float(header)
    except (TypeError, ValueError):
        try:
            seconds = (parsedate_to_datetime(header) - now()).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 2 ** attempt
    # Stop this run instead of retrying ahead of a long server-imposed cooldown.
    return max(2 ** attempt, seconds) if seconds <= 60 else None


def has_access_denial(client):
    return bool(client and any(
        str(reason).endswith(("HTTP 401", "HTTP 403", "(401)", "(403)"))
        for reason in client.denied.values()
    ))


def matching_final(offer):
    retail = obj(obj(offer.get("price")).get("retail"))
    base = obj(retail.get("base"))
    finals = retail.get("final")
    finals = [p for p in finals if isinstance(p, dict) and p.get("countryCode") == MARKET] if isinstance(finals, list) else []
    final = finals[0] if len(finals) == 1 else {}
    if base.get("countryCode") != MARKET or base.get("currencyCode") != "EUR" or final.get("currencyCode") != "EUR":
        return None, None
    return positive(base.get("value")), positive(final.get("value"))


def retail_read(client, product_id, own_sellers):
    seen, prices, own_count = set(), [], 0
    expected = None
    first = at = now()
    status = "Incomplete US retail pagination"
    for page in range(1, 201):
        data, code, at = client.get("Retail US", f"/market/products/{product_id}/offers",
                                    {"countryCode": MARKET, "visibility": "retail", "page": page, "itemsPerPage": 100})
        if code != 200 or not isinstance(data, dict):
            status = f"US retail read failed ({code})"
            break
        total, offers = obj(data.get("meta")).get("totalResults"), data.get("data")
        if type(total) is not int or total < 0 or not isinstance(offers, list):
            break
        expected = total if expected is None else expected
        if expected != total:
            break
        for item in offers:
            offer = obj(item)
            offer_id = str(offer.get("id") or "")
            seller = obj(offer.get("seller")).get("name")
            if not offer_id or offer_id in seen or not isinstance(seller, str) or not seller.strip():
                status = "Missing or duplicate US offer or unidentified seller"
                break
            seen.add(offer_id)
            if seller.strip().casefold() in own_sellers:
                own_count += 1
                continue
            base, final = matching_final(offer)
            if base is None or final is None:
                status = "Missing explicit US EUR base or final competitor price"
                break
            prices.append((final, base, offer_id, seller))
        else:
            if len(seen) == expected:
                status = "Complete"
                break
            if offers and len(seen) < expected:
                continue
        break
    result = dict(retail_status=status, retail_first_at=first, retail_at=at, reported_count=expected,
                  offer_count=len(seen), own_offer_count=own_count, competitor_count=len(seen) - own_count)
    if prices and status == "Complete":
        final, base, offer_id, seller = min(prices)
        lowest_base = min(price[1] for price in prices)
        result.update(market_cheapest_offer_id=offer_id, market_cheapest_seller=seller,
                      market_cheapest_final_eur=final, market_cheapest_base_eur=base,
                      market_lowest_base_eur=lowest_base)
    return result


def simulation(client, product_id, base, cache):
    if base not in cache:
        result, status, at = client.get("Seller simulation", "/pricing/simulations",
                                        {"productId": product_id, "price": str(base)})
        body = obj(result)
        cache[base] = dict(product_id=product_id, tested_base_eur=base, simulation_http=status,
                           simulation_at=at, other_income_eur=number(obj(body.get("income")).get("OTHER")),
                           other_buyer_eur=positive(obj(body.get("buyerPrice")).get("OTHER")),
                           business_income_eur=number(obj(body.get("businessIncome")).get("ALL")))
    return cache[base]


def valid_simulation(trial):
    return (trial["simulation_http"] == 200 and trial["other_income_eur"] is not None
            and trial["other_buyer_eur"] is not None)


def promo_active(term, at):
    return bool(term and datetime.fromisoformat(term["starts_cet"]) <= at <
                datetime.fromisoformat(term["ends_cet"]))


def modeled_proceeds(base, rate, fixed):
    return money(base * (1 - D(rate)) - D(fixed))


def fee_model(product, term, base, observed, at):
    standard = modeled_proceeds(base, product["standard_rate"], product["standard_fixed_eur"])
    eligible = promo_active(term, at) and base <= D(term["cap_eur"])
    reduced = modeled_proceeds(base, term["promo_rate"], term["promo_fixed_eur"]) if eligible else None
    standard_match = observed is not None and abs(standard - observed) <= CENT
    promo_match = reduced is not None and observed is not None and abs(reduced - observed) <= CENT
    if promo_match and standard_match:
        behavior = "Both models within 1 cent"
    elif promo_match:
        behavior = "Reduced fee"
    elif standard_match:
        behavior = "Standard fee"
    else:
        behavior = "Income missing or unexplained"
    return standard, reduced, behavior


def price_bases(retail, term, at):
    initial = retail["market_cheapest_base_eur"].quantize(CENT, ROUND_DOWN)
    bases = [initial] if initial > 0 else []
    if promo_active(term, at) and D(term["cap_eur"]) < initial:
        bases.append(D(term["cap_eur"]))
    return bases


def select_simulation_trials(retail, term, lookup):
    trials = {}
    ceiling = retail["market_cheapest_final_eur"]
    for base in price_bases(retail, term, retail["retail_at"]):
        trial = lookup(base)
        buyer = trial["other_buyer_eur"]
        if valid_simulation(trial) and buyer > ceiling:
            lowered = (base - (buyer - ceiling) - CENT).quantize(CENT, ROUND_DOWN)
            if lowered > 0:
                trial = lookup(lowered)
        trials[trial["tested_base_eur"]] = trial
    return list(trials.values())


def get_trials(client, product_id, retail, term, cache):
    return select_simulation_trials(retail, term, lambda base: simulation(client, product_id, base, cache))


def margin(profit, base):
    return 100 * profit / base


def assess_trial(product, term, cost, ceiling, trial, withdrawal_rate=DEFAULT_WITHDRAWAL_RATE,
                 *, evidence_withdrawal_rate=None):
    if not valid_simulation(trial):
        return {**trial, "reason": "Seller simulation failed or lacks OTHER income or buyer price"}
    if trial["other_buyer_eur"] > ceiling:
        return {**trial, "reason": "Simulated buyer price above observed US ceiling"}
    base, income = trial["tested_base_eur"], trial["other_income_eur"]
    raw_standard, raw_promo, behavior = fee_model(product, term, base, income, trial["simulation_at"])
    factor = 1 - withdrawal_rate
    standard = raw_standard * factor
    promo = raw_promo * factor if raw_promo is not None else None
    result = dict(**trial, simulator_fee_match=behavior, standard_marketplace_proceeds_eur=raw_standard,
                  standard_proceeds_eur=standard,
                  standard_fee_eur=base - standard, standard_profit_eur=standard - cost,
                  standard_margin_pct=margin(standard - cost, base))
    if promo is not None:
        result.update(promo_marketplace_proceeds_eur=raw_promo,
                      promo_proceeds_eur=promo, promo_fee_eur=base - promo,
                      promo_profit_eur=promo - cost, promo_margin_pct=margin(promo - cost, base))
    current = {"Standard fee": min(raw_standard, income)}
    if promo is not None:
        current.update({"Reduced fee": min(raw_promo, income), "Both models within 1 cent": min(raw_standard, raw_promo, income)})
    if behavior not in current:
        return {**result, "reason": "Seller proceeds do not reconcile with the applicable fee models"}
    raw_proceeds = current[behavior]
    proceeds = raw_proceeds * factor
    profit = proceeds - cost
    evidence_factor = factor if evidence_withdrawal_rate is None else 1 - evidence_withdrawal_rate
    if (behavior != "Reduced fee" and raw_promo is not None
            and raw_proceeds * evidence_factor <= cost < raw_promo * evidence_factor):
        return {**result, "reason": "The simulator did not confirm the modeled promotional profit"}
    status = CONFIRMED_NEGATIVE
    if profit > 0:
        status = "STANDARD"
        if behavior == "Reduced fee":
            status = "PROMO ONLY" if standard <= cost else "PROMO ENHANCED"
    return dict(**result, status=status, current_proceeds_eur=proceeds, current_profit_eur=profit,
                withdrawal_fee_rate=withdrawal_rate, marketplace_proceeds_eur=raw_proceeds,
                withdrawal_fee_eur=raw_proceeds - proceeds, effective_fee_eur=base - proceeds,
                current_margin_pct=margin(profit, base))


def choose(rows):
    complete = [row for row in rows if row.get("status") in POSITIVE | {CONFIRMED_NEGATIVE}]
    positive_rows = [row for row in complete if row["status"] in POSITIVE]
    if positive_rows:
        chosen = max(positive_rows, key=lambda row: (row["current_profit_eur"], row["tested_base_eur"]))
        return with_standard_comparison(chosen, complete)
    unresolved = [row for row in rows if "status" not in row]
    if unresolved:
        return {**unresolved[0], "status": "Incomplete"}
    if complete:
        chosen = max(complete, key=lambda row: (row["current_margin_pct"], row["current_profit_eur"], row["tested_base_eur"]))
        return with_standard_comparison(chosen, complete)
    return {**(rows[0] if rows else {}), "status": "Incomplete", "reason": "No competitive simulated price"}


def with_standard_comparison(chosen, complete):
    standard = max(complete, key=lambda row: (row["standard_profit_eur"], row["tested_base_eur"]))
    status = chosen["status"]
    if status == "PROMO ONLY" and standard["standard_profit_eur"] > 0:
        status = "PROMO ENHANCED"
    return {**chosen, "status": status, "best_standard_profit_eur": standard["standard_profit_eur"],
            "best_standard_tested_base_eur": standard["tested_base_eur"]}


def validate_fees(row, prefix):
    rate, fixed = (number(row[f"{prefix}_{name}"]) for name in ("rate", "fixed_eur"))
    if rate is None or not 0 <= rate < 1 or fixed is None or fixed < 0:
        raise ValueError("Invalid Market fee model")
