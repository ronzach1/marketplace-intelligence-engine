"""Synthetic supplier records and seed data adapted from isolated acceptance."""

import json
import gzip


SKUS = {"93010000002001": ("DEMO0201", "Lantern Harbor", "10.00"),
        "9301000000208": ("DEMO0208", "Fixture Runner", "20.00")}


def product_name(sku):
    return SKUS[sku][1] + " (PC) - Steam Key - GLOBAL"


def inventory(sku):
    supplier, title, price = SKUS[sku]
    return {"id": supplier, "name": f"{title} Steam Key GLOBAL", "marketplaceMappings": {"market": sku},
            "type": "key", "platform": {"code": "STEAM"}, "isReleased": True,
            "listings": [{"id": f"offer-{supplier}", "isActive": True, "activeStock": 15, "canDeliver": True,
                          "price": {"price": price, "currency": "EUR"},
                          "merchant": {"name": "Fixture Supplier", "rating": {"rating": "4.9"}}}]}


def seed(folder):
    from history import History

    staging = History(folder)
    candidates = []
    try:
        with staging.db:
            for sku, (supplier, name, _) in SKUS.items():
                candidate = {"supplier": "SampleSupplier", "supplier_id": supplier, "market_id": sku,
                             "market_name": product_name(sku), "supplier_name": f"{name} Steam Key GLOBAL"}
                candidates.append(candidate)
                staging.db.execute("INSERT INTO tracked VALUES(?,?,?)", (sku, "positive", json.dumps([candidate])))
    finally:
        staging.close()
    with gzip.open(folder / "catalog.json.gz", "wt", encoding="utf-8") as stream:
        json.dump({"entries": candidates, "source": "offline acceptance"}, stream)
