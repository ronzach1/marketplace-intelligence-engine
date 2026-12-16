"""US retail and proceeds code adapted from the authenticated validation runner."""

import time
from email.utils import parsedate_to_datetime
from http.client import HTTPException, HTTPSConnection, IncompleteRead
from pathlib import Path
import csv
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import warnings
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener, getproxies, proxy_bypass

from redaction import remember, scrub

ROOT = Path(__file__).resolve().parent
G2A = "https://api.g2a.com"
KEYBIN = "https://api.keybin.net"
MARKET = "US"
CENT = D("0.01")
BUYER_RATE = D("0.0025")
FRESH = timedelta(minutes=10)
POSITIVE = {"STANDARD", "PROMO ENHANCED", "PROMO ONLY"}
CONFIRMED_NEGATIVE = "Confirmed nonpositive"
AUTH_FAILURES = {401, 403}
DEFAULT_WITHDRAWAL_RATE = D("0.01")
G2A_TIMEOUT = 15
G2A_RESPONSE_LIMIT = 8_000_000
CREDENTIAL_NAMES = {"G2A_CLIENT_ID", "G2A_CLIENT_SECRET", "KEYBIN_API_TOKEN", "KEYBIN_TOKEN", "KEYBIN_PERSONAL_TOKEN"}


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
    if status not in {429, 500, 502, 503, 504, "G2A network error", "Keybin transport error"}:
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


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, keybin, seller, pwsh, interval=0.25, attempts=4, *, keybin_contract=None):
        self.keybin_contract = keybin_contract
        self.keybin, self.seller, self.pwsh = keybin, seller, pwsh
        remember(keybin, *seller)
        self.access = None
        self.expires = now()
        self.calls = []
        self.calls_lock = threading.Lock()
        self.denied = {}
        self.opener = build_opener(NoRedirect())
        self.https_proxy = getproxies().get("https")
        self.g2a_connection = None
        self.g2a_authority = None
        self.interval = interval
        self.attempts = attempts
        self.keybin_edge_block = False
        self.last_request = {}
        self.before_request = None

    def pace(self, group):
        tick = time.perf_counter()
        before = time.monotonic()
        delay = self.last_request.get(group, 0) + self.interval - before
        if delay > 0:
            time.sleep(delay)
        self.last_request[group] = time.monotonic()
        return time.perf_counter() - tick

    def record(self, label, route, query, status, started=None, elapsed=0.0, pacing=0.0, retry_wait=0.0, attempt=0,
               **transport):
        at = now()
        timing = {} if started is None else dict(
            started_at_utc=started, duration_ms=round(elapsed * 1000, 3), pacing_ms=round(pacing * 1000, 3),
            retry_wait_ms=round(retry_wait * 1000, 3), attempt=attempt + 1)
        with self.calls_lock:
            self.calls.append(scrub(dict(request=label, route=route, params=query, status=status,
                                         checked_at_utc=at, **timing, **transport)))
        return at

    def take_calls(self):
        with self.calls_lock:
            calls, self.calls = self.calls, []
        return calls

    def keybin_product(self, product_id):
        if not re.fullmatch(r"[A-Za-z0-9]{1,32}", product_id):
            raise ValueError("Invalid supplier product identifier")
        return self.keybin_lookup("product", "id", product_id)

    def keybin_page(self, page):
        if type(page) is not int or not 1 <= page <= 10000:
            raise ValueError("Invalid supplier catalog page")
        return self.keybin_lookup("catalog", "page", page)

    def keybin_lookup(self, operation, field, value):
        if self.keybin_contract is None:
            return None, "Keybin contract unavailable", now()
        spec = self.keybin_contract[operation]
        path = spec["path"].replace("{" + field + "}", str(value))
        query = spec["query"].replace("{" + field + "}", str(value))
        args = {field: value, "route": path, "query": query, "header": self.keybin_contract["token_header"]}
        return self.keybin_read(args, path, query)

    def keybin_transport(self, args):
        result = subprocess.run(
            [self.pwsh, "-NoProfile", "-NonInteractive", "-File", str(ROOT / "keybin-read.ps1")],
            input=json.dumps({**args, "token": self.keybin}),
            encoding="utf-8", capture_output=True, timeout=36, check=True,
            env={k: v for k, v in os.environ.items() if k.upper() not in CREDENTIAL_NAMES},
        )
        return result.stdout

    def keybin_read(self, args, path, query):
        if "Keybin" in self.denied:
            return None, self.denied["Keybin"], now()
        retry_wait = 0.0
        for attempt in range(self.attempts):
            pacing = self.pace("Keybin")
            if self.before_request is not None:
                self.before_request("Keybin", path, query)
            started, tick = now(), time.perf_counter()
            status, data, header = "Keybin transport error", None, None
            try:
                envelope = json.loads(self.keybin_transport(args))
                status, header = envelope["status"], envelope.get("retryAfter")
                if type(status) is not int and status not in ("Keybin transport error", "Keybin response exceeds size limit"):
                    raise ValueError("Unexpected Keybin transport status")
                self.keybin_edge_block = status == 403 and envelope.get("edgeBlock") is True
                if status == 200:
                    data = json.loads(envelope["body"], parse_float=D)
            except (OSError, UnicodeError, subprocess.SubprocessError):
                status = "Keybin transport error"
            except (ValueError, TypeError, KeyError):
                status = "Invalid Keybin JSON"
            at = self.record("Keybin product" if "id" in args else "Keybin catalog", KEYBIN + path, query, status,
                             started, time.perf_counter() - tick, pacing, retry_wait, attempt)
            delay = retry_delay(status, header, attempt)
            if delay is None or attempt == self.attempts - 1:
                break
            tick = time.perf_counter()
            time.sleep(delay)
            retry_wait = time.perf_counter() - tick
        if status in AUTH_FAILURES | {429}:
            self.denied["Keybin"] = f"Keybin requests stopped after HTTP {status}"
        return data, status, at

    def g2a_request(self, label, path, params=(), form=None, headers=None):
        oauth = path == "/oauth/token" and form is not None
        read = form is None and (path in {"/v3/sales/bestsellers", "/v3/pricing/simulations"}
                                or re.fullmatch(r"/v3/products/[0-9]{14}/offers", path))
        if not (oauth or read):
            raise ValueError("Unsupported G2A operation")
        query = urlencode(params, doseq=True)
        route = G2A + path
        body = urlencode(form).encode() if form is not None else None
        request = Request(route + ("?" + query if query else ""), data=body,
                          headers={"Accept": "application/json", **(headers or {})})
        retry_wait = 0.0
        for attempt in range(self.attempts):
            pacing = self.pace("G2A")
            if self.before_request is not None:
                self.before_request("G2A", path, query)
            started, tick = now(), time.perf_counter()
            status, result, header = "G2A network error", None, None
            transport = {}
            try:
                status, header, data = self.g2a_exchange(request, transport)
                if status == 200:
                    if len(data) <= G2A_RESPONSE_LIMIT:
                        result = json.loads(data, parse_float=D)
                    else:
                        status = "G2A response exceeds size limit"
            except HTTPError as exc:
                status, header = exc.code, exc.headers.get("Retry-After")
                exc.close()
            except (HTTPException, OSError):
                self.close_g2a()
                status = "G2A network error"
            except (UnicodeError, ValueError):
                self.close_g2a()
                status = "Invalid G2A JSON"
            at = self.record(label, route, query, status, started, time.perf_counter() - tick, pacing, retry_wait,
                             attempt, **transport)
            delay = retry_delay(status, header, attempt)
            if delay is None or attempt == self.attempts - 1:
                break
            tick = time.perf_counter()
            time.sleep(delay)
            retry_wait = time.perf_counter() - tick
        return result, status, at

    def close_g2a(self):
        if self.g2a_connection is not None:
            self.g2a_connection.close()
            self.g2a_connection = None

    def g2a_exchange(self, request, transport):
        # Production connects directly. Preserve urllib's behavior for explicitly configured HTTPS proxies.
        if self.https_proxy and not proxy_bypass(request.host):
            transport["g2a_connection"] = "proxy"
            with self.opener.open(request, timeout=G2A_TIMEOUT) as response:
                return response.status, response.headers.get("Retry-After"), response.read(G2A_RESPONSE_LIMIT + 1)

        if self.g2a_connection is None or self.g2a_authority != request.host:
            self.close_g2a()
            self.g2a_connection = HTTPSConnection(request.host, timeout=G2A_TIMEOUT)
            self.g2a_authority = request.host
        connection = self.g2a_connection
        transport["g2a_connection"] = "reused"
        transport["g2a_connect_ms"] = 0.0
        if connection.sock is None:
            transport["g2a_connection"] = "new"
            started = time.perf_counter()
            try:
                connection.connect()
            finally:
                transport["g2a_connect_ms"] = round((time.perf_counter() - started) * 1000, 3)

        headers = dict(request.header_items())
        headers.setdefault("User-agent", self.opener.addheaders[0][1])
        if request.data is not None:
            headers.setdefault("Content-type", "application/x-www-form-urlencoded")
        connection.request(request.get_method(), request.selector, body=request.data, headers=headers)
        with connection.getresponse() as response:
            status, retry_after = response.status, response.headers.get("Retry-After")
            if status != 200:
                self.close_g2a()
                return status, retry_after, b""
            data = response.read(G2A_RESPONSE_LIMIT + 1)
            if len(data) > G2A_RESPONSE_LIMIT:
                self.close_g2a()
            elif response.length or not response.isclosed():
                # A short response must never leave unread bytes on a persistent socket.
                raise IncompleteRead(data)
            return status, retry_after, data

    def login(self):
        client_id, client_secret = self.seller
        data, status, at = self.g2a_request("G2A seller login", "/oauth/token", form={
            "grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret,
        })
        access = obj(data).get("access_token")
        if status != 200 or not isinstance(access, str) or not access.strip() or "\n" in access or "\r" in access:
            self.denied["G2A"] = f"G2A seller OAuth failed ({status})"
            return False, status
        lifetime = obj(data).get("expires_in")
        seconds = lifetime if type(lifetime) is int and 0 < lifetime <= 86400 else 300
        remember(access)
        self.access, self.expires = access, at + timedelta(seconds=max(1, seconds - 10))
        return True, status

    def get(self, label, path, params):
        if "G2A" in self.denied:
            return None, self.denied["G2A"], now()
        if self.access is None or now() >= self.expires:
            ok, status = self.login()
            if not ok:
                return None, status, now()
        result, status, at = self.g2a_request(label, path, params,
                                             headers={"Authorization": "Bearer " + self.access})
        if status == 401:
            ok, login_status = self.login()
            if not ok:
                return None, login_status, now()
            result, status, at = self.g2a_request(label, path, params,
                                                 headers={"Authorization": "Bearer " + self.access})
        if status in AUTH_FAILURES | {429}:
            self.denied["G2A"] = f"G2A requests stopped after HTTP {status}"
        return result, status, at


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
        data, code, at = client.get("Retail US", f"/v3/products/{product_id}/offers",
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
        result, status, at = client.get("Seller simulation", "/v3/pricing/simulations",
                                        {"productId": product_id, "price": str(base)})
        body = obj(result)
        cache[base] = dict(product_id=product_id, tested_base_eur=base, simulation_http=status,
                           simulation_at=at, other_income_eur=number(obj(body.get("income")).get("OTHER")),
                           other_buyer_eur=positive(obj(body.get("finalePrice")).get("OTHER")),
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
        raise ValueError("Invalid G2A fee model")


def secret(names, prompt):
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    if not sys.stdin.isatty():
        raise SystemExit("Use an interactive terminal with hidden input or authorized process credentials.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = getpass.getpass(prompt).strip()
        except (getpass.GetPassWarning, EOFError):
            raise SystemExit("Hidden input unavailable. Use a terminal with hidden input.") from None
    if not value:
        raise SystemExit("Missing credential. Live validation did not run.")
    return value
