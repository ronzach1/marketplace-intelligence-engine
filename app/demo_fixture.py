"""In-memory catalog, demand and offer responses generated for the public demo."""

from datetime import datetime, timedelta, timezone

import engine
import validated as v
from deploy.acceptance_fixture import inventory, product_name


ANCHOR = "93010000002001"
TIER = "93010000002002"
LOSS = "93010000002003"
STALE = "93010000002004"
UNAVAILABLE = "93010000002005"
DEMAND_DROP = "93010000002006"
AMBIGUOUS = "93010000002007"
REFERENCE_OLD = "93010000002101"
REFERENCE_NEW = "93010000002102"

NAMES = {
    TIER: "Copper Orchard", LOSS: "Station Echo", STALE: "Cloud Cartographer",
    UNAVAILABLE: "Mosslight Circuit", DEMAND_DROP: "Tern Signal", AMBIGUOUS: "Northglass",
    REFERENCE_OLD: "Aster Relay", REFERENCE_NEW: "Harbor Atlas",
}
PRODUCTS = (ANCHOR, TIER, LOSS, STALE, UNAVAILABLE, DEMAND_DROP, AMBIGUOUS)
SUPPLY_IDS = {sku: f"DEMO02{index:02d}" for index, sku in enumerate(PRODUCTS, 1)}
SKU_BY_SUPPLY = {supplier: sku for sku, supplier in SUPPLY_IDS.items()}
MARKET_START = datetime(2032, 4, 5, 9, tzinfo=timezone.utc)


def title(sku):
    if sku == ANCHOR:
        return product_name(sku)
    return f"{NAMES[sku]} (PC) - Steam Key - GLOBAL"


class DemoClient:
    def __init__(self, round_number):
        self.round_number = round_number
        self.at = MARKET_START + timedelta(days=round_number)
        self.calls = []
        self.denied = {}

    def respond(self, request, payload, status=200):
        self.calls.append({"request": request, "status": status, "at": self.at.isoformat()})
        return payload, status, self.at

    def take_calls(self):
        current, self.calls = self.calls, []
        return current

    def login(self):
        self.respond("Synthetic market session", {})
        return True, 200

    def close_market(self):
        pass

    def item(self, sku):
        product = inventory(ANCHOR)
        product_id = SUPPLY_IDS[sku]
        product.update(id=product_id, name=title(sku), marketplaceMappings={"market": sku})
        listing = product["listings"][0]
        listing.update(id=f"offer-{product_id}", activeStock=20)
        price = listing["price"]
        price["price"] = "8.25"
        if sku == TIER:
            price.update(price="14.50", tierPrice="9.80")
            listing["activeStock"] = 42
        if sku == AMBIGUOUS:
            product["name"] = product["name"].replace("Northglass", "Northglass Deluxe")
        if self.round_number:
            if sku == UNAVAILABLE:
                listing["activeStock"] = 0
            elif sku == LOSS:
                price["price"] = "17.50"
            elif sku == ANCHOR:
                price["price"] = "9.45"
        return product

    def supplier_page(self, page):
        products = [self.item(sku) for sku in PRODUCTS]
        products.extend({"id": f"PAD{index:03d}", "name": f"Fixture gift {index}", "type": "gift"}
                        for index in range(46))
        start = (page - 1) * 50
        return self.respond("Supplier catalog", {"total": len(products), "take": 50,
                                                  "page": page, "data": products[start:start + 50]})

    def supplier_product(self, product_id):
        sku = SKU_BY_SUPPLY[product_id]
        if self.round_number and sku == STALE:
            return self.respond("Supplier inventory", None, 503)
        return self.respond("Supplier inventory", self.item(sku))

    def demand(self, sku, window):
        if self.round_number and sku in {DEMAND_DROP, REFERENCE_OLD}:
            return {7: 0, 30: 2, 90: 18}[window]
        if not self.round_number and sku == REFERENCE_NEW:
            return {7: 1, 30: 4, 90: 10}[window]
        return {7: 8, 30: 26, 90: 81}[window]

    def get(self, label, route, params):
        if route == engine.DEMAND_ROUTE:
            window = params["daysNumber"]
            ids = params.get("productIds[]", (*PRODUCTS, REFERENCE_OLD, REFERENCE_NEW))
            rows = [dict(productId=sku, productName=title(sku), soldItemsQuantity=self.demand(sku, window))
                    for sku in ids]
            rows.sort(key=lambda row: (-row["soldItemsQuantity"], row["productId"]))
            page, size = params["page"], params["itemsPerPage"]
            data = rows[(page - 1) * size:page * size]
            return self.respond(label, {"meta": {"page": page, "itemsPerPage": size, "totalResults": len(rows)},
                                        "data": data})
        if route.endswith("/offers"):
            sku = route.split("/")[-2]
            base = "15.60" if self.round_number and sku == ANCHOR else "15.00"
            retail = {"base": {"countryCode": v.MARKET, "currencyCode": "EUR", "value": base},
                      "final": [{"countryCode": v.MARKET, "currencyCode": "EUR", "value": "15.90"}]}
            row = {"id": "fixture-retail", "seller": {"name": "Fixture retail"}, "price": {"retail": retail}}
            return self.respond(label, {"data": [row], "meta": {"totalResults": 1}})
        if route == "/pricing/simulations":
            base = v.D(params["price"])
            terms = engine.STANDARD
            net = v.modeled_proceeds(base, terms["standard_rate"], terms["standard_fixed_eur"])
            return self.respond(label, {"income": {"OTHER": str(net)}, "buyerPrice": {"OTHER": str(base + v.D(".20"))}})
        raise ValueError(f"Unrecognized synthetic route {route}")
