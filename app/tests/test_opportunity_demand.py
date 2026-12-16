import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import engine
import publication
import sheets
import validated as v
from history import History, apply_transitions, estimate_daily_sales
from test_publication_acceptance import report
from test_scanner import ApiFixture, evaluate


class OpportunityDemandTests(unittest.TestCase):
    def test_two_inclusive_demand_gates_run_before_pricing(self):
        for sales, expected in (({30: 11, 7: 4}, "STANDARD"), ({30: 10, 7: 4}, "Demand below threshold"),
                                ({30: 11, 7: 3}, "Demand below threshold"), ({30: 11}, "Demand unverified")):
            with self.subTest(sales=sales):
                api = ApiFixture()
                api.sales = sales
                row = evaluate(api, tracked=True)
                self.assertEqual(row["status"], expected)
                self.assertEqual(any(call["request"] == "SampleSupplier individual" for call in api.calls), expected == "STANDARD")

    def test_inclusive_margin_and_single_loss_on_positive_to_near(self):
        api = ApiFixture()
        api.cost = "12.18"
        row = evaluate(api)
        self.assertEqual(row["status"], engine.NEAR)
        self.assertGreater(row["near_profitable_stock"], 0)
        self.assertEqual(row["profitable_stock"], 0)
        tier = row["selection"][1]
        self.assertTrue(engine.qualifying_tier({**tier, "current_margin_pct": engine.MIN_MARGIN}))
        self.assertFalse(engine.qualifying_tier({**tier, "current_margin_pct": engine.MIN_MARGIN - v.D(".0001")}))
        row.update(evaluation_complete=True, pricing_freshness="fresh")
        active, lost = apply_transitions([row], {row["sku"]: {"state": "positive"}})
        self.assertEqual(active, lost)
        self.assertEqual(row["new_state"], "near")
        self.assertFalse(apply_transitions([row], {row["sku"]: {"state": "near"}})[1])
        info = report("20320406T120000000000Z")
        action = sheets.content(info, active, lost)["Action Sheet"]
        self.assertEqual(len(action), sheets.HEADER + 2)
        self.assertTrue(action[-1][sheets.ACTION.index("Commission")]["userEnteredValue"]["stringValue"]
                        .startswith("NO LONGER PROFITABLE"))

    def test_filter_view_migration_and_ratio_rule(self):
        previous = sheets.OLD_ACTION
        old_range = sheets.gr(12, sheets.HEADER, 80, 0, len(previous))
        view = {"filterViewId": 31, "range": old_range,
                "sortSpecs": [{"dimensionIndex": previous.index("Last Checked"), "sortOrder": "DESCENDING"}],
                "filterSpecs": [{"columnIndex": previous.index("Margin %"), "filterCriteria": {"hiddenValues": ["0"]}},
                                {"columnIndex": previous.index("Sales (90/30/7d)"), "filterCriteria": {"hiddenValues": ["x"]}}]}
        grid = [{"properties": {"sheetId": 12, "title": "Action Sheet",
                                "gridProperties": {"rowCount": 100, "columnCount": len(previous)}},
                 "developerMetadata": [{"metadataKey": sheets.MARKER, "metadataValue": "Action Sheet"}],
                 "filterViews": [view]}]
        calls = sheets.batch({"Action Sheet": [[]] * 9}, grid)
        migrated, = [item["updateFilterView"]["filter"] for item in calls if "updateFilterView" in item]
        self.assertEqual(migrated["filterViewId"], 31)
        self.assertEqual(migrated["sortSpecs"][0]["dimensionIndex"], sheets.ACTION.index("Last Checked"))
        self.assertEqual([item["columnIndex"] for item in migrated["filterSpecs"]], [sheets.ACTION.index("Margin %")])
        ratio, = [item["addConditionalFormatRule"]["rule"] for item in calls
                  if item.get("addConditionalFormatRule", {}).get("rule", {}).get("booleanRule", {})
                  .get("format", {}).get("backgroundColor") == sheets.RATIO_YELLOW]
        self.assertEqual(ratio["ranges"][0]["startColumnIndex"], sheets.ACTION.index("30d/7d Sales Ratio"))
        self.assertIn(">=5", str(ratio["booleanRule"]["condition"]))

    def test_weekly_profit_and_ratio_are_numeric_with_display_rounding_only(self):
        row = evaluate(ApiFixture())
        row["demand"]["counts"].update({30: 34, 7: 7})
        for profit in (v.D("0.123456"), v.D("-0.123456"), None):
            row["selection"][1]["current_profit_eur"] = profit
            for listing in row["listings"]:
                listing["tiers"][0]["current_profit_eur"] = profit
            for columns, rendered in ((sheets.ACTION, sheets.action_row(row)),
                                      (sheets.DETAILS, next(sheets.details_rows(row)))):
                idx = columns.index(sheets.WEEKLY_POTENTIAL)
                self.assertEqual(idx, columns.index("Profit / Key (€)") + 1)
                cell = rendered[idx]
                self.assertEqual(cell.get("userEnteredValue"),
                                 None if profit is None else {"numberValue": float(profit * 7)})
                self.assertEqual(cell["userEnteredFormat"]["numberFormat"]["pattern"], '"€"0.00;-"€"0.00')
                ratio = rendered[columns.index("30d/7d Sales Ratio")]
                self.assertEqual(ratio["userEnteredValue"]["numberValue"], float(v.D(34) / 7))
                self.assertEqual(ratio["userEnteredFormat"]["numberFormat"]["pattern"], "0.00")
        row["selection"][1]["current_profit_eur"] = v.D("0.123456")
        del row["demand"]["counts"][7]
        self.assertNotIn("userEnteredValue", sheets.action_row(row)[sheets.ACTION.index(sheets.WEEKLY_POTENTIAL)])
        row["demand"]["counts"][7] = 0
        self.assertEqual(sheets.weekly_profit(row, row["selection"][1]), 0)

    def test_opportunity_schema_filters_migrate_without_column_drift(self):
        for title, old in (("Action Sheet", sheets.V2_ACTION), ("Supplier Details", sheets.V2_DETAILS)):
            columns = sheets.TABS[title][0]
            for schema, source in ((sheets.V2_SCHEMA_MARKER, old), (sheets.SCHEMA_MARKER, columns)):
                with self.subTest(title=title, schema=schema):
                    saved = {"range": sheets.gr(12, sheets.HEADER, 80, 0, len(source)),
                             "sortSpecs": [{"dimensionIndex": source.index("Margin %"), "sortOrder": "DESCENDING"}],
                             "filterSpecs": [{"columnIndex": source.index("Sales 7d"),
                                              "filterCriteria": {"hiddenValues": ["3"]}}]}
                    grid = [{"properties": {"sheetId": 12, "title": title,
                                            "gridProperties": {"rowCount": 100, "columnCount": len(source)}},
                             "developerMetadata": [{"metadataKey": sheets.MARKER, "metadataValue": title},
                                                   {"metadataKey": schema}],
                             "basicFilter": saved, "filterViews": [{**saved, "filterViewId": 31}]}]
                    calls = sheets.batch({title: [[]] * 9}, grid)
                    basic, = [call["setBasicFilter"]["filter"] for call in calls if "setBasicFilter" in call]
                    view, = [call["updateFilterView"]["filter"] for call in calls if "updateFilterView" in call]
                    for result in (basic, view):
                        self.assertEqual(result["sortSpecs"][0]["dimensionIndex"], columns.index("Margin %"))
                        self.assertEqual(result["filterSpecs"][0]["columnIndex"], columns.index("Sales 7d"))
                    self.assertEqual(view["filterViewId"], 31)
                    self.assertEqual(sum("unmergeCells" in call for call in calls),
                                     sheets.HEADER if schema == sheets.V2_SCHEMA_MARKER else 0)

    def test_conservative_daily_estimate_and_historical_seed(self):
        api = ApiFixture()
        api.cost = "12.18"
        quote = evaluate(api)
        quote.pop("eligibility_policy")
        quote["status"] = v.CONFIRMED_NEGATIVE
        at = quote["demand"]["checked"][7]
        with tempfile.TemporaryDirectory() as folder:
            history = History(Path(folder))
            try:
                self.assertIsNone(estimate_daily_sales(history.db, quote))
                for offset, count in ((192, 14), (24, 9), (2, 8)):
                    stamp = at - timedelta(hours=offset)
                    old = {**quote, "checked_at": stamp, "demand": {
                        **quote["demand"], "checked": {**quote["demand"]["checked"], 7: stamp},
                        "counts": {**quote["demand"]["counts"], 7: count}}}
                    history.save(report(stamp.strftime("%Y%m%dT%H%M%S%fZ")), [old], [])
                self.assertEqual(estimate_daily_sales(history.db, quote), v.D("3.0"))
                history.save(report("20320406T120000000000Z"), [quote], [])
                self.assertIn(quote["sku"], history.pending_review())
                self.assertFalse(publication.consolidated(history.db, "", at, v.D("4")))
            finally:
                history.close()
