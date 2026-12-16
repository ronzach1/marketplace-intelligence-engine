"""SampleSupplier catalogue and individually verified instant-stock offers."""

import csv
import gzip
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

import validated as v

MARKET_ID = re.compile(r"[0-9]{14}")
SUPPLIER_ID = re.compile(r"[A-Za-z0-9]{1,32}")
STEAM = re.compile(r"\(PC(?:\s*[/,]\s*(?:MAC|LINUX))*\)\s*[-–—]\s*Steam Key\b", re.I)
LEGACY_STEAM = re.compile(r"(?:\bSteam[\s–—-]+(?:PC\s+)?Key|\bKey[\s–—-]+Steam)\b", re.I)
REGION_START = re.compile(
    r"^(?:global|europe|row|north america|latam|cis|ru/cis|united states|usa|us|asia|turkey|"
    r"china|poland|emea|germany|brazil|taiwan|hong kong|southeast asia|united kingdom|india|"
    r"eastern europe|australia|eu|uk|japan|mena|kazakhstan|russia|western asia|thailand|"
    r"eur|middle east and africa|oceania|ukraine|southern asia|worldwide|international|"
    r"canada|mexico|argentina|south africa|south korea|new zealand|pl|cz|ru|sea)\b", re.I)
NON_KEY_DELIVERY = re.compile(r"\bSteam[\s–—-]+(?:Account|Gift|Wallet)\b", re.I)
OTHER_DELIVERY = re.compile(
    r"(?:^|\s[-–—]\s)Steam[\s–—-]+(?:Account|Gift|Wallet)\b|"
    r"\b(?:Xbox(?: Live)?|Epic Games|PSN|PlayStation|Nintendo|GOG|EA App|Origin|Ubisoft Connect|Microsoft)"
    r"\s+(?:Key|Account|Gift)\b", re.I)
NON_KEY_PRODUCT = re.compile(
    r"^\s*(?:(?:steam\s+)?(?:gift card|wallet(?: code)?)\b|"
    r"(?:(?:grand|premium|ultimate|mystery|legendary)\s+)?"
    r"(?:\d+\s+)?random\s+(?:\d+\s+)?(?:steam\s+)?(?:keys?|games?)\b)", re.I)
EDITION_SUFFIX = re.compile(r"\b(?:edition|bundle|season pass|dlc|add-on|upgrade|collection)\b", re.I)
KEY_DELIVERY = {"key", "activation key", "digital key", "code", "cd key", "steam key"}
OUTSIDE_DELIVERY = {"account", "gift", "gift card", "giftcard", "wallet", "wallet code", "subscription",
                    "steam account", "steam gift", "steam wallet", "random key"}


def title(value, supplier=False, metadata=None):
    """Canonicalize a Steam activation-key title without dropping edition tokens."""
    value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    metadata = v.obj(metadata)
    platform = metadata.get("platform")
    if isinstance(platform, dict):
        platform = platform.get("code") or platform.get("name")
    platform = str(platform or "").strip().casefold()
    delivery = str(metadata.get("deliveryType") or metadata.get("delivery_type") or metadata.get("type") or "")
    delivery = " ".join(delivery.casefold().replace("_", " ").replace("-", " ").split())
    if (platform and platform != "steam" or delivery in OUTSIDE_DELIVERY
            or NON_KEY_PRODUCT.search(value) or OTHER_DELIVERY.search(value)):
        return ""
    # A game can contain "Gift" in its name. Keep that text when it
    # precedes an explicit activation-key delivery suffix.
    modern = STEAM.search(value)
    legacy = list(LEGACY_STEAM.finditer(value)) if modern is None else []
    match = modern or (legacy[-1] if legacy else None)
    if match is not None:
        tail = value[match.end():].strip(" ()-–—")
        tail = re.sub(r"^(?:pc|key)\s+", "", tail).strip(" ()-–—")
        if (NON_KEY_DELIVERY.search(tail) or EDITION_SUFFIX.search(tail)
                or (tail and tail != "pc" and not REGION_START.match(tail) and not supplier)):
            return ""
        stem = value[:match.start()]
        stem = re.sub(r"(?:\(pc(?:\s*[/,]\s*(?:mac|linux))*\)|\bpc)\s*[-–—]*\s*$", "", stem)
    elif platform == "steam" and delivery in KEY_DELIVERY and not NON_KEY_DELIVERY.search(value):
        stem = re.sub(r"\(pc(?:\s*[/,]\s*(?:mac|linux))*\)\s*$", "", value)
    else:
        return ""
    tokens = re.findall(r"[^\W_]+", stem, flags=re.UNICODE)
    return " ".join(tokens)


def marketplace_title(value, candidates, sku):
    matching = [row["market_metadata"] for row in candidates
                if row.get("market_id") == sku and row.get("market_metadata")]
    names = {title(value, metadata=metadata) for metadata in matching} if matching else {title(value)}
    return next(iter(names)) if len(names) == 1 else ""


def is_steam_key(product):
    platform = v.obj(product.get("platform")).get("code")
    return platform == "STEAM" and product.get("type") == "key"


@dataclass(frozen=True)
class Listing:
    supplier: str
    product_id: str
    product_name: str
    offer_id: str
    merchant: str
    rating: object
    rating_count: object
    order_count: object
    stock: int
    minimum_order: int
    tiers: tuple


class Supplier(Protocol):
    name: str

    def inventory(self, product_id, market_id, marketplace_name, marketplace_identity=None): ...


def active_listings(product):
    """Extract each listing once. Active stock is inventory delivered instantly."""
    result = []
    seen = set()
    for entry in product["listings"]:
        if not isinstance(entry, dict) or type(entry.get("isActive")) is not bool:
            raise ValueError("Malformed SampleSupplier listing")
        if not entry["isActive"]:
            continue
        stock = entry.get("activeStock")
        if type(stock) is not int or stock < 0:
            raise ValueError("Invalid SampleSupplier active stock")
        if not stock:
            continue
        price = v.obj(entry.get("price"))
        currency = price.get("currency")
        if not currency:
            raise ValueError("Missing SampleSupplier listing currency")
        if currency != "EUR":
            continue
        offer_id = str(entry.get("id") or "")
        minimum = price.get("minOrderQty")
        minimum = 1 if minimum is None else minimum
        if not offer_id or offer_id in seen or type(minimum) is not int or minimum < 1:
            raise ValueError("Missing or duplicate SampleSupplier offer ID or invalid minimum order")
        seen.add(offer_id)
        default = v.positive(price.get("price"))
        if default is None:
            raise ValueError("Invalid SampleSupplier unit price")
        tiers = []
        # The archived supplier export overlaps at 99 when both volume brackets are quoted.
        second = v.positive(price.get("tierPrice")) or default
        third = v.positive(price.get("tierPrice2"))
        mid_cap = 98 if third is not None and third != second else 99
        for low, high, field in ((1, 9, "price"), (10, mid_cap, "tierPrice"), (100, stock, "tierPrice2")):
            low, high = max(low, minimum), min(high, stock)
            if low > high:
                continue
            published = price.get(field)
            if published is None:
                # The base quote remains available when a volume discount is absent.
                unit = default
            else:
                unit = v.positive(published)
                if unit is None:
                    raise ValueError("Invalid SampleSupplier volume price")
            landed = unit * (1 + v.BUYER_RATE)
            if tiers and tiers[-1][1] + 1 == low and tiers[-1][2] == landed:
                low = tiers.pop()[0]
            tiers.append((low, high, landed))
        if not tiers:
            continue
        merchant = v.obj(entry.get("merchant"))
        feedback = v.obj(merchant.get("rating"))
        orders = feedback.get("numberOfOrders")
        count = feedback.get("numberOfRatings", feedback.get("ratingsCount"))
        result.append(Listing("SampleSupplier", str(product["id"]), str(product["name"]), offer_id,
                              str(merchant.get("name") or merchant.get("id") or ""),
                              v.number(feedback.get("rating")),
                              count if type(count) is int and count >= 0 else None,
                              orders if type(orders) is int and orders >= 0 else None, stock, minimum, tuple(tiers)))
    return result


class CatalogSupplier:
    name = "SampleSupplier"

    def __init__(self, client):
        self.client = client

    def inventory(self, product_id, sku, market_name, marketplace_identity=None):
        product, status, at = self.client.supplier_product(product_id)
        summary = {"supplier": self.name, "supplier_id": product_id, "http": status, "checked_at": at}
        if status != 200 or not isinstance(product, dict):
            return [], {**summary, "status": "Incomplete", "reason": f"{self.name} product lookup failed ({status})"}
        direct = str(v.obj(product.get("marketplaceMappings")).get("market") or "")
        if str(product.get("id")) != product_id or direct != sku:
            return [], {**summary, "status": "Mapping failure", "reason": "Live SampleSupplier mapping differs or is missing"}
        identity = title(market_name) if marketplace_identity is None else marketplace_identity
        if not is_steam_key(product) or not identity or title(product.get("name"), supplier=True, metadata=product) != identity:
            return [], {**summary, "status": "Mapping failure", "reason": "PC Steam key identity or edition differs"}
        if type(product.get("isReleased")) is not bool or not isinstance(product.get("listings"), list):
            return [], {**summary, "status": "Incomplete", "reason": "Missing SampleSupplier release or listing data"}
        if not product["isReleased"]:
            return [], {**summary, "status": "Unavailable", "reason": "SampleSupplier preorder"}
        try:
            offers = active_listings(product)
        except (ValueError, TypeError, KeyError, v.InvalidOperation) as exc:
            return [], {**summary, "status": "Incomplete", "reason": str(exc)}
        if not offers:
            return [], {**summary, "status": "Unavailable", "reason": "No instant EUR stock with attainable order size"}
        return offers, {**summary, "status": "Complete", "reason": ""}


def catalog_entry(product, metrics, counts):
    counts["supplier_products"] += 1
    if not is_steam_key(product):
        counts["outside_supplier_scope"] += 1
        return None
    product_id = str(product.get("id") or "")
    market_id = str(v.obj(product.get("marketplaceMappings")).get("market") or "")
    if not SUPPLIER_ID.fullmatch(product_id) or not MARKET_ID.fullmatch(market_id):
        counts["steam_without_direct_mapping"] += 1
        return None
    metric = metrics.get(market_id, {})
    known_market_name = metric.get("product_name")
    entry = {"supplier": "SampleSupplier", "supplier_id": product_id, "market_id": market_id,
             "supplier_name": str(product.get("name") or ""),
             "market_name": known_market_name or "", "bulk_base": None, "archived_30d": None, "supplier_hint": None}
    metadata = {key: metric[key] for key in ("platform", "deliveryType", "delivery_type", "type") if metric.get(key)}
    if metadata:
        entry["market_metadata"] = metadata
    if metric.get("currency") == "EUR":
        entry["bulk_base"] = v.positive(metric.get("min_price"))
    entry["archived_30d"] = v.number(metric.get("sold_30d"))
    if product.get("isReleased") is True:
        try:
            entry["supplier_hint"] = min((cost for o in active_listings(product)
                                          for _, _, cost in o.tiers), default=None)
        except (ValueError, KeyError, TypeError):
            counts["malformed_catalog_quotes"] += 1
    return entry


def bulk_metrics(paths):
    result = {}
    for path in paths:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                sku = row["product_id"]
                prior = result.get(sku, {})
                result[sku] = {field: row.get(field) for field in ("product_name", "currency", "min_price", "sold_30d")}
                result[sku].update({field: row.get(field) or prior.get(field)
                                    for field in ("platform", "deliveryType", "delivery_type", "type")})
    return result


def catalog_hints(catalog):
    return {row["market_id"]: {**row.get("market_metadata", {}), "product_name": row["market_name"],
                            "currency": "EUR", "min_price": row["bulk_base"], "sold_30d": row["archived_30d"]}
            for row in catalog["entries"]}


def archive_pages(folder):
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8-sig"))
    for page in range(1, manifest["pages"] + 1):
        path = folder / f"page_{page:05d}.json"
        yield json.loads(path.read_text(encoding="utf-8-sig"), parse_float=v.D), manifest["finished_at"]


def live_pages(client, page_limit=10000):
    for page in range(1, page_limit + 1):
        body, status, at = client.supplier_page(page)
        if status != 200 or not isinstance(body, dict):
            raise ValueError(f"SampleSupplier catalog page {page} failed ({status})")
        yield body, at.isoformat()
        if page * 50 >= body.get("total", 0):
            return
    raise ValueError("SampleSupplier catalog page limit reached")


def build_catalog(pages, metrics, target, source, previous=None):
    counts, entries, seen, expected, at = Counter(), [], set(), None, None
    old_entries = {(row["supplier_id"], row["market_id"]): row for row in (previous or {}).get("entries", [])}
    for number, (body, at) in enumerate(pages, 1):
        total, items = body.get("total"), body.get("data")
        if (type(total) is not int or total < 1 or body.get("take") != 50 or body.get("page") != number
                or not isinstance(items, list) or len(items) != min(50, total - (number - 1) * 50)
                or expected is not None and total != expected):
            raise ValueError(f"Inconsistent SampleSupplier catalog pagination at page {number}")
        expected = total
        for item in items:
            item_id = item.get("id")
            if not item_id or item_id in seen:
                raise ValueError(f"Missing or duplicate SampleSupplier product ID on catalog page {number}")
            seen.add(item_id)
            entry = catalog_entry(item, metrics, counts)
            if entry:
                if previous is not None:
                    old = old_entries.get((entry["supplier_id"], entry["market_id"]))
                    if old is None:
                        entry["supply_change"] = "new_mapping"
                    elif old.get("supplier_hint") is None and entry["supplier_hint"] is not None:
                        entry["supply_change"] = "restocked"
                    if entry.get("supply_change"):
                        counts[entry["supply_change"]] += 1
                entries.append(entry)
    if expected is None or len(seen) != expected:
        raise ValueError("SampleSupplier catalog did not finish")
    if previous is not None:
        counts["removed_mappings"] = len(old_entries.keys() - {(row["supplier_id"], row["market_id"]) for row in entries})
    result = {"source": source, "observed_at": at, "coverage": dict(counts), "entries": entries}
    pending = target.with_suffix(".tmp")
    with gzip.open(pending, "wt", encoding="utf-8") as stream:
        json.dump(result, stream, default=str, ensure_ascii=False, separators=(",", ":"))
    pending.replace(target)
    return result


def read_catalog(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)


def recent_catalog(path, max_age_hours, now):
    """Accept only a reconciled live snapshot, including compatible older snapshots."""
    if not max_age_hours or not path.is_file():
        return None
    try:
        catalog = read_catalog(path)
        at = datetime.fromisoformat(catalog["observed_at"])
        counts = catalog["coverage"]
        entries = catalog["entries"]
        supplier_ids = [row["supplier_id"] for row in entries]
        if (catalog["source"].startswith("Live SampleSupplier catalog") and at.tzinfo is not None
                and timedelta(0) <= now - at <= timedelta(hours=max_age_hours)
                and len(set(supplier_ids)) == len(supplier_ids)
                and all(SUPPLIER_ID.fullmatch(row["supplier_id"]) and MARKET_ID.fullmatch(row["market_id"])
                        and row["supplier"] == "SampleSupplier" for row in entries)
                and counts["supplier_products"] == (counts.get("outside_supplier_scope", 0)
                                                    + counts.get("steam_without_direct_mapping", 0) + len(entries))):
            return catalog
    except (OSError, EOFError, TypeError, ValueError, KeyError, AttributeError):
        return None
    return None
