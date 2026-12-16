"""Create synthetic defaults only in a disposable copy of the application."""

import csv
import gzip
import json
import sys
from pathlib import Path


def write_csv(path, headings, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(headings)
        writer.writerows(rows)


def prepare(app):
    data = app / "data"
    data.mkdir(exist_ok=True)
    write_csv(data / "panel.csv",
              ("product_id", "product_name", "panel_group", "keybin_product_id", "standard_rate",
               "standard_fixed_eur", "listed_region", "region_status"),
              [("93010000002001", "Lantern Harbor (PC) - Steam Key - GLOBAL", "fixture",
                "DEMO0201", "0.099", "0.40", "GLOBAL", "UNVERIFIED")])
    write_csv(data / "promotion.csv",
              ("product_id", "listed_region", "category", "cap_eur", "promo_rate", "promo_fixed_eur",
               "starts_cet", "ends_cet"),
              [("93010000002001", "GLOBAL", "Games", "14.29", "0.04", "0.40",
                "2000-01-01T00:00:00+00:00", "2000-01-02T00:00:00+00:00")])
    write_csv(data / "archived-evaluations.csv",
              ("product_id", "product_name", "keybin_quote_eur", "current_proceeds_eur", "current_profit_eur", "status"),
              [("93000000000001", "Synthetic One Steam Key GLOBAL", "10.00", "12.00", "1.975", "STANDARD"),
               ("93000000000002", "Synthetic Two Steam Key GLOBAL", "10.00", "13.00", "2.975", "STANDARD"),
               ("93000000000003", "Synthetic Three Steam Key GLOBAL", "10.00", "9.00", "-1.025", "Confirmed nonpositive")])
    with gzip.open(data / "catalog.json.gz", "xt", encoding="utf-8") as stream:
        json.dump({"source": "offline fixture", "observed_at": "", "entries": []}, stream)


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
