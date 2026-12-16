import gzip
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import engine as e
import complete_scan
import scanner
import replay_coverage
import sheets
import sheets_auth
import validated as v
import vendor_preflight
from history import History, apply_transitions, request_timing, restore_opportunity
from suppliers import Keybin, build_catalog, read_catalog, recent_catalog, title

D = v.D
SKU = "93010000002001"
PRODUCT = "DEMO0201"
NAME = "Lantern Harbor (PC) - Steam Key - GLOBAL"
CANDIDATE = {"supplier": "Keybin", "supplier_id": PRODUCT, "g2a_id": SKU, "g2a_name": NAME,
             "supplier_name": "Lantern Harbor Steam Key GLOBAL", "archived_30d": 50,
             "bulk_base": "1.00", "supplier_hint": "50.00"}
RESERVE = D("0.15")
TEST_KEYBIN = {"token_header": "Fixture-Token", "product": {"path": "/fixture/product/{id}", "query": ""},
               "catalog": {"path": "/fixture/catalog", "query": "page={page}"}}


def listing(offer_id, price, stock, discount=None, discount2=None, minimum=1, rating="4.9"):
    return {"id": offer_id, "isActive": True, "activeStock": stock, "declaredStock": 500,
            "canDeliver": True, "price": {"price": price, "minOrderQty": minimum, "currency": "EUR",
                                         "tierPrice": discount, "tierPrice2": discount2},
            "merchant": {"name": "Test supplier", "rating": {"rating": rating, "numberOfRatings": 21,
                                                            "numberOfOrders": 80}}}


def offer(offer_id, seller, base, final):
    return {"id": offer_id, "seller": {"name": seller}, "price": {"retail": {
        "base": {"countryCode": "US", "currencyCode": "EUR", "value": base},
        "final": [{"countryCode": "US", "currencyCode": "EUR", "value": final}],
    }}}


class ApiFixture:
    def close_g2a(self):
        pass

    def __init__(self):
        self.own_sellers = {"fixture internal seller"}
        self.calls = []
        self.denied = {}
        self.cost = "10.00"
        self.sales = {90: 84, 30: 27, 7: 10}
        self.offers = None
        self.promo = False
        self.sim_status = 200
        self.supplier_status = 200
        self.demand_errors = set()
        self.preorder = False
        self.keybin_name = CANDIDATE["supplier_name"]
        self.retail = [offer("self", " Fixture Internal Seller ", "1", "1"),
                       offer("lowest-base", "US Seller A", "13.50", "16.00"),
                       offer("lowest-final", "US Seller B", "15.00", "14.39")]
        self.other_increment = D("0.20")

    def reply(self, label, payload, status=200):
        self.calls.append({"request": label, "status": status})
        return payload if status == 200 else None, status, v.now()

    def take_calls(self):
        calls, self.calls = self.calls, []
        return calls

    def login(self):
        self.reply("OAuth", {})
        return True, 200

    def keybin_product(self, product_id):
        return self.reply("Keybin individual", {
            "id": product_id, "name": self.keybin_name, "marketplaceProductIds": {"g2a": SKU},
            "type": "key", "platform": {"code": "STEAM"}, "isReleased": not self.preorder,
            "listings": self.offers if self.offers is not None else [listing("first", self.cost, 15)],
        }, self.supplier_status)

    def get(self, label, path, params):
        if path.endswith("/offers"):
            assert params["countryCode"] == "US" and params["visibility"] == "retail"
            return self.reply(label, {"meta": {"totalResults": len(self.retail)}, "data": self.retail})
        if path.endswith("/bestsellers"):
            window = params["daysNumber"]
            rows = []
            if window in self.sales:
                rows = [{"productId": SKU, "productName": NAME, "soldItemsQuantity": self.sales[window]}]
            return self.reply(label, {"meta": {"totalResults": len(rows), "page": params["page"],
                                                "itemsPerPage": params["itemsPerPage"]}, "data": rows},
                              503 if window in self.demand_errors else 200)
        base = D(params["price"])
        rate = D("0.04") if self.promo and base <= D("14.29") else D("0.099")
        income = v.money(base * (1 - rate) - D("0.40"))
        return self.reply(label, {"income": {"OTHER": str(income)},
                                  "finalePrice": {"OTHER": str(base + self.other_increment)}}, self.sim_status)


def evaluate(api, term=None, tracked=False, minimum_rating=D("4.00"), withdrawal_rate=v.DEFAULT_WITHDRAWAL_RATE):
    demand = e.demand_batch(api, [SKU])[SKU]
    keybin = Keybin(api)
    row = e.evaluate(api, {"Keybin": keybin}, SKU, [CANDIDATE], demand, term, RESERVE,
                     timedelta(minutes=10), tracked, minimum_rating, withdrawal_rate)
    row.update(checked_at=v.now(), presented_at=v.now())
    return row


class ScannerTests(unittest.TestCase):
    def test_modern_and_legacy_titles_preserve_editions_and_delivery(self):
        for name in ("Glasswood (PC) - Steam Key - GLOBAL", "Glasswood Steam Key GLOBAL",
                     "Glasswood - Steam - Key EUROPE", "Glasswood Steam PC Key GLOBAL", "Glasswood Key Steam GLOBAL"):
            self.assertEqual(title(name), "glasswood")
        self.assertEqual(title("Glasswood Deluxe Steam Key GLOBAL"), "glasswood deluxe")
        self.assertEqual(title("Glasswood Deluxe", metadata={"platform": "Steam", "deliveryType": "activation_key"}),
                         "glasswood deluxe")
        self.assertEqual(title("Glasswood", metadata={"platform": "Steam"}), "")
        self.assertEqual(title("Glasswood Steam Key", metadata={"platform": "Xbox"}), "")
        self.assertEqual(title("Glasswood Steam Key", metadata={"platform": "Steam", "type": "giftcard"}), "")
        for name in ("Glasswood (PC) - Steam Account - GLOBAL", "Glasswood Steam Gift GLOBAL",
                     "Steam Wallet 20 EUR (PC) - Steam Key", "Steam Gift Card 10 EUR - Steam Key - GLOBAL",
                     "Grand Random 1 Key - Steam Key - GLOBAL", "Glasswood (PC) - Xbox Live Key - EUROPE",
                     "Glasswood (PC) - Steam Key - GLOBAL - Deluxe Edition"):
            self.assertEqual(title(name, metadata={"platform": "Steam", "type": "key"}), "", name)

    def test_legacy_identity_still_requires_exact_live_mapping_and_edition(self):
        api = ApiFixture()
        demand = e.demand_batch(api, [SKU], windows=(30, 7))[SKU]
        demand["names"][7] = "Lantern Harbor - Steam - Key GLOBAL"
        demand["names"][30] = "Lantern Harbor - Steam - Key GLOBAL"
        args = (api, {"Keybin": Keybin(api)}, SKU, [CANDIDATE], demand, None, RESERVE, timedelta(minutes=10))
        self.assertIn(e.evaluate(*args)["status"], v.POSITIVE)
        api.keybin_name = "Lantern Harbor Deluxe Steam Key GLOBAL"
        self.assertEqual(e.evaluate(*args)["status"], "Mapping failure")
        raw, _, at = api.keybin_product(PRODUCT)
        wrong = {**raw, "marketplaceProductIds": {"g2a": "93010000002002"}}
        with patch.object(api, "keybin_product", return_value=(wrong, 200, at)):
            self.assertEqual(e.evaluate(*args)["reason"], "Live Keybin mapping differs or is missing")

    def test_ranked_demand_reads_cutoff_ties_and_deduplicates_exact_rows(self):
        ids = [f"9301000000200{i}" for i in range(1, 7)]
        records = [{"productId": sku, "productName": NAME, "soldItemsQuantity": sales}
                   for sku, sales in zip(ids, (31, 10, 10, 10, 9, 2))]
        pages = (records[:3], [records[2], records[3], records[4]], [records[5]])
        calls = []
        api = ApiFixture()

        def lookup(_label, path, params):
            self.assertEqual(path, e.DEMAND_ROUTE)
            self.assertNotIn("productIds[]", params)
            calls.append(params["page"])
            return {"meta": {"page": params["page"], "itemsPerPage": 3, "totalResults": 7},
                    "data": pages[params["page"] - 1]}, 200, v.now()

        with patch.object(e, "DEMAND_PAGE_SIZE", 3), patch.object(api, "get", side_effect=lookup):
            snapshot = e.ranked_demand(api, set(ids))
        self.assertEqual((calls, snapshot["duplicates"]), ([1, 2], 1))
        self.assertEqual([snapshot["rows"][sku][0] for sku in ids[:5]], [31, 10, 10, 10, 9])
        omitted = e.discovery_demand(api, [ids[5]], snapshot)[ids[5]]
        self.assertEqual(e.demand_state(omitted), "absent_from_ranked")
        self.assertNotIn(30, omitted["counts"])

    def test_ranked_demand_rejects_conflicts_and_falls_back_to_filtered(self):
        api = ApiFixture()
        row = {"productId": SKU, "productName": NAME, "soldItemsQuantity": 20}
        for second, total, reason in (({**row, "soldItemsQuantity": 19}, 2, "conflicting duplicate"),
                                      ({**row, "soldItemsQuantity": 21}, 2, "out of sales order"),
                                      (row, 3, "pagination")):
            with self.subTest(reason=reason):
                def lookup(_label, _path, params):
                    page = params["page"]
                    return {"meta": {"page": page, "itemsPerPage": 1, "totalResults": 2 if page == 1 else total},
                            "data": [row if page == 1 else second]}, 200, v.now()

                with patch.object(e, "DEMAND_PAGE_SIZE", 1), patch.object(api, "get", side_effect=lookup):
                    ranked = e.ranked_demand(api, {SKU})
                self.assertIn(reason, ranked["error"])
                self.assertEqual(e.discovery_demand(api, [SKU], ranked)[SKU]["counts"], {30: 27})

    def test_demand_states_distinguish_explicit_zero_omission_and_failure(self):
        api = ApiFixture()
        other = "93010000002002"
        api.sales[30] = 0
        demand = e.demand_batch(api, [SKU, other], windows=(30,))
        self.assertEqual((e.demand_state(demand[SKU]), demand[SKU]["counts"][30]), ("explicit_zero", 0))
        self.assertEqual(e.demand_state(demand[other]), "omitted")
        self.assertNotIn(30, demand[other]["counts"])
        api.demand_errors.add(30)
        failed = e.demand_batch(api, [SKU], windows=(30,))[SKU]
        self.assertEqual(e.demand_state(failed), "failed")
        self.assertNotIn(30, failed["checked"])

    def test_display_demand_only_enriches_positive_rows(self):
        api = ApiFixture()
        demand = e.demand_batch(api, [SKU], windows=(30,))[SKU]
        row = {"sku": SKU, "name": NAME, "candidates": [CANDIDATE], "demand": demand, "status": "STANDARD"}
        api.calls.clear()
        api.demand_errors = {7}
        with patch.object(api, "get", wraps=api.get) as lookup:
            e.display_demand(api, [row, {**row, "sku": "93010000002002", "status": v.CONFIRMED_NEGATIVE}])
        self.assertEqual([call.args[2]["daysNumber"] for call in lookup.call_args_list], [90])
        self.assertTrue(all(call.args[2]["productIds[]"] == [SKU] for call in lookup.call_args_list))
        self.assertEqual((demand["counts"], demand["states"].get(7), demand["errors"]), ({30: 27, 90: 84}, None, []))

    def test_fresh_verified_cost_bound_skips_only_safe_simulations(self):
        api = ApiFixture()
        api.cost = "15.00"
        row = evaluate(api)
        self.assertEqual(row["status"], v.CONFIRMED_NEGATIVE)
        self.assertEqual(row["nonpositive_bound"]["maximum_proceeds_eur"], D("13.7388"))
        self.assertIn("Retail US", [call["request"] for call in api.calls])
        self.assertNotIn("Seller simulation", [call["request"] for call in api.calls])
        api.calls.clear()
        # Keep simulating when priced just below the ceiling after buyer fee and reserve.
        api.cost = "12.80"
        self.assertNotIn("nonpositive_bound", evaluate(api))
        self.assertIn("Seller simulation", [call["request"] for call in api.calls])
        api.calls.clear()
        api.cost = "15.00"
        self.assertNotIn("nonpositive_bound", evaluate(api, tracked=True))
        self.assertIn("Seller simulation", [call["request"] for call in api.calls])

    def test_proceeds_bound_includes_promotion_caps_and_requires_terms(self):
        retail = {"market_cheapest_base_eur": D("15.009")}
        term = {"cap_eur": "14.29", "promo_rate": "0.04", "promo_fixed_eur": "0.15"}
        self.assertEqual(e.proceeds_bound(retail, term), D("13.4343"))
        self.assertIsNone(e.proceeds_bound(retail, {"cap_eur": "14.29"}))
        self.assertIsNone(e.proceeds_bound({}, None))

    def test_presentation_preserves_historical_economics_but_gates_actions(self):
        row = evaluate(ApiFixture())
        selection = row["selection"]
        finished = row["valid_until"] + timedelta(seconds=1)
        e.present_evaluation(row, finished)
        self.assertEqual((row["status"], row["selection"], row["pricing_freshness"], row["actionable"]),
                         ("STANDARD", selection, "stale", False))
        self.assertTrue(row["evaluation_complete"])
        self.assertEqual(apply_transitions([row], {}), ([], []))
        self.assertEqual(row["new_state"], "positive")
        row.update(status=v.CONFIRMED_NEGATIVE)
        self.assertEqual(apply_transitions([row], {SKU: {"state": "positive"}}), ([], []))
        self.assertEqual(row["new_state"], "positive")

    def test_reconciled_catalog_cache_reuses_only_current_snapshots(self):
        config = scanner.read_config(scanner.ROOT / "config.example.json")
        at = v.now()
        catalog = {"source": "Live Keybin catalog fixture", "observed_at": at.isoformat(),
                   "coverage": {"supplier_products": 1}, "entries": [CANDIDATE]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            cache = path / "catalog.json.gz"
            complete_scan.save_catalog(cache, catalog)
            checkpoint = complete_scan.Checkpoint(path / "complete-scan", config)
            self.assertTrue(complete_scan.collect_catalog(object(), config, path, checkpoint)["reused"])
            self.assertIsNone(recent_catalog(cache, 0, at))
            self.assertIsNone(recent_catalog(cache, 24, at + timedelta(hours=25)))
            complete_scan.save_catalog(cache, {**catalog, "coverage": {"supplier_products": 2}})
            self.assertIsNone(recent_catalog(cache, 24, at))
            checkpoint.db.close()

    def test_targeted_plan_validates_manifest_without_config_credentials_or_state(self):
        entry = {"sku": SKU, "archived_g2a_name": NAME, "archived_30d_sales": 27, "candidates": [CANDIDATE]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            manifest = path / "targets.json"
            manifest.write_text(json.dumps({"schema_version": 1, "targets": [entry]}), encoding="utf-8")
            with patch.object(scanner, "get_client") as client, patch.object(scanner, "read_config") as config, \
                    redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(scanner.main(["targeted-scan", "--targets", str(manifest), "--plan-only",
                                               "--state-dir", str(path / "unused")]), 0)
            self.assertIn("1 recovered candidates", stdout.getvalue())
            self.assertFalse((path / "unused").exists())
            config.assert_not_called()
            client.assert_not_called()
            manifest.write_text(json.dumps({"schema_version": 1, "targets": [entry, entry]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate"):
                replay_coverage.load_targets(manifest)

    def test_full_entry_point_reuses_catalog_and_defers_display_demand(self):
        api = ApiFixture()
        catalog = {"source": "Live Keybin catalog fixture", "observed_at": v.now().isoformat(),
                   "coverage": {"supplier_products": 1}, "entries": [CANDIDATE]}
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            complete_scan.save_catalog(state / "catalog.json.gz", catalog)
            with patch.object(scanner, "get_client", return_value=api), patch.object(scanner, "get_powershell"), \
                    patch.object(api, "get", wraps=api.get) as lookup, redirect_stdout(io.StringIO()):
                result = scanner.main(["full-scan", "--all", "--state-dir", str(state), "--local-only"])
            self.assertEqual(result, 0)
            sales_calls = [call.args[2] for call in lookup.call_args_list if call.args[1] == e.DEMAND_ROUTE]
            self.assertEqual([params["daysNumber"] for params in sales_calls], [30, 7, 30, 7, 90])
            self.assertNotIn("productIds[]", sales_calls[0])
            self.assertTrue(all(params["productIds[]"] == [SKU] for params in sales_calls[1:]))
            report = json.loads(next(state.glob("runs/*/coverage.json")).read_text(encoding="utf-8"))
            self.assertTrue(report["catalog"]["reused"])
            self.assertEqual(report["active_count"], 1)
            self.assertEqual(report["coverage"]["demand_by_source"],
                             {"ranked": {"checked": 1, "qualified": 1, "observed": 1}})
            self.assertEqual(report["requests_by_phase"]["display_demand"], 1)
            self.assertNotIn("catalog", report["requests_by_phase"])

    def test_targeted_entry_point_runs_only_manifest_and_keeps_history(self):
        api = ApiFixture()
        entry = {"sku": SKU, "archived_g2a_name": NAME, "archived_30d_sales": 27, "candidates": [CANDIDATE]}
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            manifest = state / "targets.json"
            manifest.write_text(json.dumps({"schema_version": 1, "targets": [entry]}), encoding="utf-8")
            history = History(state)
            stamp = v.now().isoformat()
            history.save({"id": "prior", "mode": "full-scan", "status": "COMPLETE",
                          "started_at": stamp, "finished_at": stamp}, [], [])
            history.close()
            with patch.object(scanner, "get_client", return_value=api), patch.object(scanner, "get_powershell"), \
                    patch.object(scanner, "refresh_catalog") as catalog, patch.object(scanner, "SheetsPublisher") as sheets, \
                    patch.object(api, "get", wraps=api.get) as lookup, redirect_stdout(io.StringIO()):
                result = scanner.main(["targeted-scan", "--targets", str(manifest), "--state-dir", str(state)])
            self.assertEqual(result, 0)
            slices = [call.args[2]["productIds[]"] for call in lookup.call_args_list if call.args[1] == e.DEMAND_ROUTE]
            self.assertEqual(slices, [[SKU], [SKU], [SKU]])
            catalog.assert_not_called()
            sheets.assert_not_called()
            history = History(state)
            self.assertEqual([mode for (mode,) in history.db.execute("SELECT mode FROM runs ORDER BY started_at")],
                             ["full-scan", "targeted-scan"])
            self.assertEqual(list(history.db.execute("SELECT sku FROM evaluations")), [(SKU,)])
            history.close()

    def test_request_audit_measures_attempts_and_retry_wait(self):
        client = v.Client("dummy-keybin", ("dummy-id", "dummy-secret"), "unused", interval=0, attempts=2, keybin_contract=TEST_KEYBIN)
        response = json.dumps({"status": 200, "body": '{"id":"fixture"}'})
        with patch.object(client, "keybin_transport", side_effect=[OSError, response]), \
                patch.object(v, "retry_delay", return_value=0.001):
            self.assertEqual(client.keybin_product("fixture")[1], 200)
        calls = client.take_calls()
        self.assertEqual([call["attempt"] for call in calls], [1, 2])
        self.assertEqual(calls[0]["retry_wait_ms"], 0)
        self.assertGreater(calls[1]["retry_wait_ms"], 0)
        self.assertTrue(all(call["started_at_utc"] <= call["checked_at_utc"] and call["duration_ms"] >= 0
                            and call["pacing_ms"] >= 0 for call in calls))
        self.assertEqual(request_timing(calls)["Keybin product"]["measured_requests"], 2)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell loader")
    def test_direct_console_write_is_captured_in_the_parent_with_dummy_credentials(self):
        data = {"G2A_CLIENT_ID": "dummy-console-client-id", "G2A_CLIENT_SECRET": "dummy-console-client-secret",
                "KEYBIN_API_TOKEN": "dummy-console-keybin-token"}
        with tempfile.TemporaryDirectory() as directory:
            loader = Path(directory) / "dummy-loader.ps1"
            loader.write_text(f"[Console]::Out.WriteLine('{json.dumps(data)}')\n", encoding="utf-8")
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                keybin, seller = scanner.load_windows_credentials(scanner.get_powershell(), loader)
            self.assertEqual((keybin, *seller), (data["KEYBIN_API_TOKEN"], data["G2A_CLIENT_ID"], data["G2A_CLIENT_SECRET"]))
            self.assertEqual(out.getvalue() + err.getvalue(), "")

    def test_dummy_secrets_are_redacted_in_errors_and_audit_files(self):
        from urllib.parse import quote

        keybin = "dummy-Keybin#token"
        seller_id = "dummy-G2A-client-id"
        seller_secret = "dummy-G2A+client-secret"
        access = "dummy-G2A-bearer-token"
        message = " / ".join((keybin, seller_id, seller_secret, quote(seller_secret, safe=""), access))
        with patch("redaction._spellings", set()), tempfile.TemporaryDirectory() as directory:
            client = v.Client(keybin, (seller_id, seller_secret), "unused", attempts=1)
            with patch.object(client, "g2a_request", return_value=({"access_token": access}, 200, v.now())):
                self.assertEqual(client.login(), (True, 200))
            client.record("dummy endpoint", "https://fixture.invalid", message, 403)
            self.assertEqual(client.calls[0]["params"], " / ".join(["[REDACTED]"] * 5))
            path = Path(directory)
            ledger = History(path)
            report = {"id": "test", "mode": "dummy", "started_at": v.now().isoformat(),
                      "finished_at": v.now().isoformat(), "status": "FAILED", "message": message}
            row = {"sku": SKU, "checked_at": v.now(), "status": "Incomplete", "reason": message}
            ledger.save(report, [row], client.calls)
            ledger.publication("test", "FAILED", message)
            ledger.close()
            scanner.write_json(path / "audit.json", {"nested": [message]})
            with redirect_stderr(io.StringIO()) as stderr, patch.object(scanner, "read_config", side_effect=ValueError(message)):
                self.assertEqual(scanner.main(["check"]), 2)
            saved = (path / "audit.json").read_bytes() + (path / "scanner.sqlite3").read_bytes() + stderr.getvalue().encode()
            for secret in (keybin, seller_id, seller_secret, quote(seller_secret, safe=""), access):
                self.assertNotIn(secret.encode(), saved)
            self.assertIn(b"[REDACTED]", saved)

    def test_minimal_preflight_stops_after_one_keybin_403(self):
        client = v.Client("dummy-keybin-preflight", ("dummy-preflight-client-id", "dummy-preflight-client-secret"),
                          "unused", attempts=1, keybin_contract=TEST_KEYBIN)
        order = []

        def g2a(label, path, *args, **kwargs):
            order.append(path)
            body = {"access_token": "dummy-preflight-access"} if path == "/oauth/token" else {"data": []}
            return body, 200, v.now()

        def keybin(_args):
            order.append("Keybin")
            return json.dumps({"status": 403, "body": "dummy-provider-body", "edgeBlock": True})

        with patch.object(client, "g2a_request", side_effect=g2a), patch.object(client, "keybin_transport", side_effect=keybin):
            result = vendor_preflight.checks(client, {"product_id": SKU, "keybin_product_id": PRODUCT})
        self.assertEqual(order, ["/oauth/token", f"/v3/products/{SKU}/offers", "Keybin"])
        self.assertEqual(result["keybin"]["status"], 403)
        self.assertNotIn("dummy-provider-body", json.dumps(result))

    def test_complete_catalog_checkpoints_resume_without_double_counting(self):
        class CatalogFixture:
            def __init__(self):
                self.calls = []
                self.fail = True
                self.pages = []

            def keybin_page(self, page):
                self.pages.append(page)
                status = 503 if page == 2 and self.fail else 200
                self.calls.append({"request": "catalog page", "status": status})
                start = (page - 1) * 50
                data = [{"id": str(i), "name": f"Test item {i}", "type": "other"}
                        for i in range(start, min(51, start + 50))]
                return {"total": 51, "take": 50, "page": page, "data": data}, status, v.now()

        config = scanner.read_config(scanner.ROOT / "config.example.json")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            checkpoint = complete_scan.Checkpoint(path / "complete-scan", config)
            fake = CatalogFixture()
            with self.assertRaisesRegex(ValueError, "paused at page 2"):
                complete_scan.collect_catalog(fake, config, path, checkpoint)
            self.assertEqual(checkpoint.db.execute("SELECT count(*) FROM catalog_items").fetchone()[0], 50)
            checkpoint.db.close()
            checkpoint = complete_scan.Checkpoint(path / "complete-scan", config)
            fake.fail = False
            catalog = complete_scan.collect_catalog(fake, config, path, checkpoint)
            self.assertEqual(fake.pages, [1, 2, 1, 2])
            self.assertEqual(catalog["coverage"]["supplier_products"], 51)
            checkpoint.db.close()

    def test_complete_discovery_keeps_low_bulk_spreads_and_rechecks_opportunities(self):
        config = scanner.read_config(scanner.ROOT / "config.example.json")
        at = v.now()
        catalog = {"observed_at": at.isoformat(), "coverage": {}, "entries": [CANDIDATE]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            ledger = History(path)
            checkpoint = complete_scan.Checkpoint(path / "complete-scan", config)
            fake = ApiFixture()
            complete_scan.prepare_candidates(checkpoint, catalog, {}, {}, ledger, {})
            queue = [(SKU, [CANDIDATE])]
            complete_scan.scan_phase(checkpoint, fake, config, {}, {}, queue, "discovery", 1)
            found = {row["sku"]: row for row in checkpoint.rows("discovery")}
            self.assertIn(found[SKU]["status"], v.POSITIVE)
            self.assertEqual(found[SKU]["demand"]["counts"][30], 27)
            self.assertIsInstance(found[SKU]["valid_until"], type(at))
            fake.cost = "30.00"
            complete_scan.scan_phase(checkpoint, fake, config, {}, {}, queue, "recheck", 1)
            with checkpoint.db:
                checkpoint.set("previous", {})
            seal = {"finished_at": v.now().isoformat(), "catalog": {"observed_at": at.isoformat()},
                    "promotions": [], "promotion_source_url": config["promotion_source_url"]}
            report, active, lost = complete_scan.finalize(checkpoint, ledger, seal)
            self.assertEqual((report["coverage"]["checked"], report["coverage"]["discovered_profitable"]), (1, 1))
            self.assertEqual(report["coverage"]["states"], {v.CONFIRMED_NEGATIVE: 1})
            self.assertEqual((active, lost), ([], []))
            stored = json.loads(ledger.db.execute("SELECT evidence FROM evaluations WHERE sku=?", (SKU,)).fetchone()[0])
            self.assertEqual(stored["discovery_evaluation"]["status"], "STANDARD")
            self.assertEqual(stored["status"], v.CONFIRMED_NEGATIVE)
            checkpoint.db.close()
            ledger.close()

    def test_complete_defers_tracked_pricing_and_keeps_unresolved_prior_quote(self):
        api = ApiFixture()
        at = v.now()
        catalog = {"source": "Live Keybin catalog fixture", "observed_at": at.isoformat(),
                   "coverage": {"supplier_products": 1}, "entries": [CANDIDATE]}
        prior = evaluate(ApiFixture())
        prior["new_state"] = "positive"
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            history = History(state)
            history.save({"id": "prior", "mode": "quick-refresh", "status": "COMPLETE",
                          "started_at": at.isoformat(), "finished_at": at.isoformat()}, [prior], [])
            history.close()
            complete_scan.save_catalog(state / "catalog.json.gz", catalog)
            product_read = api.keybin_product
            with patch.object(scanner, "get_client", return_value=api), patch.object(scanner, "get_powershell"), \
                    patch.object(api, "keybin_product") as keybin, redirect_stdout(io.StringIO()):
                def response(product_id):
                    data, status, observed = product_read(product_id)
                    if keybin.call_count > 1:
                        data.pop("listings")
                    return data, status, observed

                keybin.side_effect = response
                result = scanner.main(["full-scan", "--all", "--state-dir", str(state), "--local-only"])
                self.assertEqual(keybin.call_count, 2)  # Preflight and final verification.
            self.assertEqual(result, 1)
            snapshot = json.loads(next(state.glob("runs/*/action.json")).read_text(encoding="utf-8"))
            self.assertEqual(snapshot["report"]["coverage"]["tracked_pricing_deferred"], 1)
            self.assertEqual(snapshot["report"]["coverage"]["carried_forward"], 1)
            self.assertEqual(snapshot["report"]["active_count"], 0)
            self.assertEqual(snapshot["active"][0]["refresh_status"], "Incomplete")
            self.assertFalse(snapshot["active"][0]["actionable"])
            prior_quote = restore_opportunity(snapshot["active"][0])
            e.present_evaluation(prior_quote, v.now())
            self.assertIn("refresh Incomplete", sheets.action_row(prior_quote)[sheets.ACTION.index("Commission")]["userEnteredValue"]["stringValue"])
            self.assertIn("refresh Incomplete", next(sheets.details_rows(prior_quote))[
                sheets.DETAILS.index("Commission")]["userEnteredValue"]["stringValue"])
            history = History(state)
            self.assertEqual(history.previous()[SKU]["state"], "positive")
            history.close()

    def test_complete_resumes_after_final_price_checkpoint(self):
        at = v.now()
        prior = evaluate(ApiFixture())
        prior["new_state"] = "positive"
        catalog = {"source": "Live Keybin catalog fixture", "observed_at": at.isoformat(),
                   "coverage": {"supplier_products": 1}, "entries": [CANDIDATE]}
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            ledger = History(state)
            ledger.save({"id": "prior", "mode": "quick-refresh", "status": "COMPLETE",
                         "started_at": at.isoformat(), "finished_at": at.isoformat()}, [prior], [])
            ledger.close()
            complete_scan.save_catalog(state / "catalog.json.gz", catalog)
            call = ["full-scan", "--all", "--state-dir", str(state), "--local-only"]
            with patch.object(scanner, "get_powershell"), patch.object(scanner, "get_client", return_value=ApiFixture()) as client, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with patch.object(complete_scan, "finalize", side_effect=ValueError("fixture interruption")):
                    self.assertEqual(scanner.main(call), 2)
                self.assertEqual(scanner.main(call), 0)
                client.assert_called_once()
            report = json.loads(next(state.glob("runs/*/coverage.json")).read_text(encoding="utf-8"))
            self.assertEqual(report["coverage"]["tracked_pricing_deferred"], 1)
            self.assertEqual(report["coverage"]["final_rechecks"], 1)
            self.assertEqual(report["active_count"], 1)
            calls = json.loads(next(state.glob("runs/*/requests.json")).read_text(encoding="utf-8"))
            self.assertEqual([x["phase"] for x in calls if x["request"] == "Keybin individual"],
                             ["preflight", "recheck"])

    def test_complete_resumes_after_ledger_commit_without_replaying_transitions(self):
        at = v.now()
        catalog = {"source": "Live Keybin catalog fixture", "observed_at": at.isoformat(),
                   "coverage": {"supplier_products": 1}, "entries": [CANDIDATE]}
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            complete_scan.save_catalog(state / "catalog.json.gz", catalog)
            call = ["full-scan", "--all", "--state-dir", str(state), "--local-only"]
            with patch.object(scanner, "get_powershell"), \
                    patch.object(scanner, "get_client", return_value=ApiFixture()) as client, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with patch.object(complete_scan, "archive_checkpoint", side_effect=ValueError("fixture interruption")):
                    self.assertEqual(scanner.main(call), 2)
                original = (state / "scanner.sqlite3").read_bytes()
                self.assertEqual(scanner.main(call), 0)
                client.assert_called_once()
                self.assertEqual((state / "scanner.sqlite3").read_bytes(), original)
            self.assertEqual(len(list(state.glob("runs/*/checkpoint/complete-scan.sqlite3"))), 1)

    def test_catalog_resume_rebuilds_a_shifted_suffix(self):
        class CatalogFixture:
            def __init__(self):
                self.calls = []
                self.ids = [str(i) for i in range(101)]
                self.fail = True

            def keybin_page(self, page):
                status = 503 if page == 3 and self.fail else 200
                self.calls.append({"request": "catalog page", "status": status})
                offset = (page - 1) * 50
                items = [{"id": pid, "name": f"Test {pid}"} for pid in self.ids[offset:offset + 50]]
                return {"total": len(self.ids), "take": 50, "page": page, "data": items}, status, v.now()

        config = scanner.read_config(scanner.ROOT / "config.example.json")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            checkpoint = complete_scan.Checkpoint(path / "complete-scan", config)
            api = CatalogFixture()
            with self.assertRaisesRegex(ValueError, "paused at page 3"):
                complete_scan.collect_catalog(api, config, path, checkpoint)
            original_first = checkpoint.db.execute("SELECT collected_at FROM pages WHERE page=1").fetchone()[0]
            api.fail = False
            api.ids.insert(60, "new-id")
            catalog = complete_scan.collect_catalog(api, config, path, checkpoint)
            self.assertEqual(catalog["coverage"]["supplier_products"], 102)
            self.assertEqual(catalog["pagination_rewinds"][0]["from_page"], 2)
            count = checkpoint.db.execute("SELECT count(*) FROM catalog_items WHERE id='new-id'").fetchone()[0]
            self.assertEqual(count, 1)
            self.assertEqual(checkpoint.db.execute("SELECT collected_at FROM pages WHERE page=1").fetchone()[0], original_first)
            checkpoint.db.close()

    def test_dpapi_loader_passes_only_required_values_to_the_api_client(self):
        payload = {"KEYBIN_API_TOKEN": "fixture-token", "G2A_CLIENT_ID": "fixture-client",
                   "G2A_CLIENT_SECRET": "fixture-secret", "unrelated": "discard me"}
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory)
            loader = local / "dummy-loader.ps1"
            loader.parent.mkdir(parents=True, exist_ok=True)
            loader.touch()
            completed = subprocess.CompletedProcess([], 0, json.dumps(payload).encode("utf-8-sig"), b"fixture diagnostic")
            with patch.dict(os.environ, {"MARKETPLACE_CREDENTIAL_LOADER": str(loader), "KEYBIN_API_TOKEN": "fixture-env-token"}), \
                    patch.object(scanner, "PLATFORM", "win32"), \
                    patch.object(scanner.subprocess, "run", return_value=completed) as launch, \
                    patch.object(scanner.v, "secret") as fallback:
                client = scanner.get_client(0.25, "pwsh")
            self.assertEqual((client.keybin, client.seller), ("fixture-token", ("fixture-client", "fixture-secret")))
            self.assertEqual(launch.call_args.args[0][-2:], ["-File", str(loader)])
            self.assertTrue(launch.call_args.kwargs["capture_output"])
            self.assertEqual(launch.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertNotIn("KEYBIN_API_TOKEN", launch.call_args.kwargs["env"])
            fallback.assert_not_called()

    def test_invalid_loader_output_is_discarded_and_manual_fallback_remains(self):
        with tempfile.TemporaryDirectory() as directory:
            loader = Path(directory) / "approved-loader.ps1"
            loader.touch()
            results = [subprocess.CompletedProcess([], 1, b"failed fixture payload", b"fixture stderr"),
                       subprocess.CompletedProcess([], 0, b"bad fixture payload", b"fixture stderr"),
                       subprocess.CompletedProcess([], 0, b'{"KEYBIN_API_TOKEN":"fixture-token"}', b"fixture stderr"),
                       subprocess.TimeoutExpired(["pwsh"], 20, output=b"timed-out fixture payload")]
            for result in results:
                with self.subTest(case=type(result).__name__), redirect_stdout(io.StringIO()) as out, \
                        redirect_stderr(io.StringIO()) as err, \
                        patch.object(scanner, "PLATFORM", "win32"), \
                        patch.object(scanner.subprocess, "run", side_effect=[result]), \
                        patch.object(scanner.v, "secret", side_effect=["fallback-token", "fallback-id", "fallback-secret"]):
                    client = scanner.get_client(0.25, "pwsh", loader)
                    self.assertEqual(client.seller, ("fallback-id", "fallback-secret"))
                    self.assertEqual(out.getvalue() + err.getvalue(), "")

    def test_cost_rating_profit_roi_and_distinct_market_prices(self):
        row = evaluate(ApiFixture())
        offer_info, tier = row["selection"]
        self.assertEqual(row["status"], "STANDARD")
        self.assertEqual(row["retail"]["own_offer_count"], 1)
        self.assertEqual(row["retail"]["market_lowest_base_eur"], D("13.50"))
        self.assertEqual(row["retail"]["market_cheapest_base_eur"], D("15.00"))
        self.assertEqual(row["retail"]["market_cheapest_final_eur"], D("14.39"))
        self.assertEqual(tier["tested_base_eur"], D("14.18"))
        self.assertEqual(tier["other_buyer_eur"], D("14.38"))
        self.assertEqual(tier["current_proceeds_eur"], D("12.2562"))
        self.assertEqual(tier["cost"], D("10.025"))
        self.assertEqual(offer_info["rating"], D("4.9"))
        self.assertEqual(tier["current_profit_eur"], D("2.0812"))
        self.assertEqual(tier["roi"], D("2.0812") / D("10.025"))
        self.assertEqual(tier["current_margin_pct"], v.margin(D("2.0812"), D("14.18")))
        self.assertIn("tested €14.18", sheets.action_row(row)[sheets.ACTION.index("Commission")]["userEnteredValue"]["stringValue"])

    def test_stock_is_counted_once_per_offer_across_profitable_tiers(self):
        api = ApiFixture()
        api.offers = [listing("a", "12.10", 150, "11.50", "10.40", rating="4.5"),
                      listing("b", "11.00", 4, minimum=2, rating="4.8"),
                      listing("declared-only", "1.00", 0),
                      listing("unattainable", "1.00", 2, minimum=3),
                      listing("nonpositive", "13.60", 20)]
        row = evaluate(api)
        main, tier = row["selection"]
        self.assertEqual(row["profitable_stock"], 154)
        self.assertEqual((main["offer_id"], main["rating"], tier["minimum"], tier["maximum"]),
                         ("a", D("4.5"), 100, 150))
        self.assertEqual(tier["cost"], D("10.426"))
        details = list(sheets.details_rows(row))
        self.assertEqual(len(details), 4)
        self.assertIn("10–98", [detail[13]["userEnteredValue"]["stringValue"] for detail in details])

    def test_rating_threshold_excludes_cheaper_stock_and_keeps_audit_evidence(self):
        api = ApiFixture()
        api.offers = [listing("unrated", "1.00", 80, rating=None),
                      listing("below", "2.00", 60, rating="3.999"),
                      listing("boundary", "10.00", 4, rating="4.00")]
        row = evaluate(api)
        self.assertEqual(row["selection"][0]["offer_id"], "boundary")
        self.assertEqual(row["profitable_stock"], 4)
        self.assertEqual(row["selection"][1]["cost"], D("10.025"))
        self.assertEqual({offer["offer_id"]: offer["eligibility"]
                          for offer in row["supplier_rating_policy"]["excluded_offers"]},
                         {"unrated": "missing_rating", "below": "below_minimum"})
        self.assertEqual(evaluate(api, minimum_rating=D("3.90"))["profitable_stock"], 64)
        self.assertEqual(evaluate(api, minimum_rating=D("4.01"))["status"], "Supplier rating missing")
        api.offers = [listing("below", "2.00", 60, rating="3.999")]
        self.assertEqual(evaluate(api)["status"], "Supplier rating below minimum")
        action_cost = sheets.action_row(row)[3]
        self.assertEqual(action_cost["userEnteredValue"]["numberValue"], 10.025)
        self.assertEqual(action_cost["userEnteredFormat"]["numberFormat"]["pattern"], '"€"0.00;-"€"0.00')
        detail_cost = next(sheets.details_rows(row))[7]
        self.assertEqual(detail_cost["userEnteredFormat"]["numberFormat"], action_cost["userEnteredFormat"]["numberFormat"])

    def test_promotion_expiry_and_cap(self):
        api = ApiFixture()
        api.cost, api.promo, api.other_increment = "13.05", True, D(0)
        api.retail = [offer("rival", "Rival", "14.29", "14.29")]
        at = v.now()
        ends = at + timedelta(minutes=2)
        term = {"cap_eur": "14.29", "promo_rate": "0.04", "promo_fixed_eur": "0.40",
                "starts_cet": (at - timedelta(days=1)).isoformat(), "ends_cet": ends.isoformat()}
        self.assertEqual(evaluate(api, term, withdrawal_rate=D("0"))["status"], "PROMO ONLY")
        self.assertEqual(evaluate(api, term)["status"], e.NEAR)
        api.cost = "12.90"
        row = evaluate(api, term)
        self.assertEqual(row["status"], "PROMO ONLY")
        self.assertEqual(row["selection"][1]["current_profit_eur"], D("0.104550"))
        self.assertEqual(row["valid_until"], ends)
        self.assertEqual(v.fee_model(e.STANDARD, term, D("14.30"), D("12.48"), at)[2], "Standard fee")
        self.assertEqual(v.fee_model(e.STANDARD, term, D("14.29"), D("12.48"), ends)[2], "Standard fee")
        e.finish_evaluation(row, ends)
        self.assertEqual(row["status"], "Incomplete")
        api.promo = False
        api.cost = "10.00"
        self.assertEqual(evaluate(api, term)["status"], "STANDARD")
        api.promo = True
        self.assertEqual(evaluate(api, term)["status"], "PROMO ENHANCED")

    def test_sales_missing_and_zero_are_distinct(self):
        api = ApiFixture()
        api.sales = {90: 84, 30: 27, 7: 0}
        self.assertEqual(sheets.sales_cells(evaluate(api))[2]["userEnteredValue"]["numberValue"], 0)
        self.assertEqual(evaluate(api)["status"], "Demand below threshold")
        del api.sales[7]
        self.assertNotIn("userEnteredValue", sheets.sales_cells(evaluate(api))[2])
        self.assertEqual(evaluate(api)["status"], "Demand unverified")
        api.sales[30] = 9
        self.assertEqual(evaluate(api)["status"], "Demand below threshold")
        del api.sales[30]
        self.assertEqual(evaluate(api)["status"], "Demand unverified")

    def test_failed_unavailable_mapping_and_stale_results_never_trigger_loss(self):
        api = ApiFixture()
        previous = {SKU: {"state": "positive", "candidates": [CANDIDATE]}}
        api.cost = "30"
        api.preorder = True
        self.check_preserved(api, previous, "Unavailable")
        api.preorder = False
        api.supplier_status = 503
        self.check_preserved(api, previous, "Incomplete")
        api.supplier_status = 200
        api.keybin_name = "Lantern Harbor Deluxe Steam Key GLOBAL"
        self.check_preserved(api, previous, "Mapping failure")
        api.keybin_name = CANDIDATE["supplier_name"]
        api.sim_status = 503
        self.check_preserved(api, previous, "Incomplete")
        api.sim_status = 200
        api.demand_errors = {30}
        self.check_preserved(api, previous, "Demand unverified")

    def check_preserved(self, api, previous, state):
        row = evaluate(api, tracked=True)
        self.assertEqual(row["status"], state)
        self.assertEqual(apply_transitions([row], previous), ([], []))
        self.assertEqual(row["new_state"], "positive")

    def test_all_three_modes_and_lost_transition_with_persistent_history(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            catalog = path / "catalog.json.gz"
            with gzip.open(catalog, "wt", encoding="utf-8") as stream:
                json.dump({"source": "test", "observed_at": "", "entries": [CANDIDATE]}, stream)
            config = scanner.read_config(scanner.ROOT / "config.example.json")
            config["catalog_seed"], config["cost_reserve_eur"] = catalog, RESERVE
            api = ApiFixture()
            ledger = History(path)
            parser = scanner.make_parser()
            terms = e.promotion_terms(scanner.ROOT / "data" / "promotion.csv")
            with patch.object(scanner, "get_client", return_value=api), patch.object(scanner, "get_powershell"), \
                    patch.object(complete_scan, "KeybinStream") as stream:
                report, active, lost = scanner.execute(parser.parse_args(["full-scan"]), config, terms, path, ledger)
                self.assertEqual((report["status"], len(active), len(lost)), ("COMPLETE", 1, 0))
                self.assertEqual(ledger.previous()[SKU]["state"], "positive")
                ledger.close()
                ledger = History(path)
                api.sim_status = 503
                report, active, lost = scanner.execute(parser.parse_args(["quick-refresh"]), config, terms, path, ledger)
                self.assertEqual((report["status"], len(active), len(lost)), ("FAILED", 0, 0))
                self.assertEqual(ledger.previous()[SKU]["state"], "positive")
                api.sim_status, api.cost = 200, "30"
                for count in (1, 0):
                    report, active, lost = scanner.execute(parser.parse_args(["quick-refresh"]), config, terms, path, ledger)
                    self.assertEqual((report["status"], len(active), len(lost)), ("COMPLETE", 0, count))
                    if lost:
                        self.assertIn("NO LONGER PROFITABLE", sheets.action_row(lost[0], True)[sheets.ACTION.index("Commission")]["userEnteredValue"]["stringValue"])
                api.cost = "10"
                at = v.now()
                terms[SKU] = {**terms[SKU], "starts_cet": (at - timedelta(hours=1)).isoformat(),
                              "ends_cet": (at + timedelta(hours=1)).isoformat()}
                report, active, lost = scanner.execute(parser.parse_args(["promotion-scan"]), config, terms, path, ledger)
                self.assertEqual((len(active), len(lost)), (1, 0))
                self.assertEqual(ledger.previous()[SKU]["state"], "positive")
                self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 5)
                self.assertEqual(stream.call_count, 3)
                self.assertEqual(stream.return_value.close.call_count, 3)
            ledger.close()

    def test_retail_pagination_is_complete_before_using_prices(self):
        api = ApiFixture()
        first, second = api.retail[:2], api.retail[2:]

        def pages(label, path, params):
            return api.reply(label, {"meta": {"totalResults": 3}, "data": first if params["page"] == 1 else second})

        with patch.object(api, "get", side_effect=pages):
            retail = v.retail_read(api, SKU, api.own_sellers)
        self.assertEqual(retail["retail_status"], "Complete")
        self.assertEqual(retail["market_cheapest_final_eur"], D("14.39"))
        with patch.object(api, "get", side_effect=lambda *args: api.reply("retail", {"meta": {"totalResults": 3}, "data": first})):
            retail = v.retail_read(api, SKU, api.own_sellers)
        self.assertNotIn("market_cheapest_final_eur", retail)

    def test_keybin_stream_clears_dead_worker_after_broken_pipe(self):
        stream = complete_scan.KeybinStream(Mock(keybin="offline-fixture"))
        worker = Mock()
        worker.poll.return_value = 1
        worker.stdin.flush.side_effect = BrokenPipeError
        worker.stdin.close.side_effect = BrokenPipeError
        stream.process = worker
        with self.assertRaisesRegex(OSError, "streaming transport unavailable"):
            stream({"id": "fixture"})
        self.assertIsNone(stream.process)
        worker.wait.assert_called_once()
        worker.stdout.close.assert_called_once()

    def test_rate_limits_and_token_refresh(self):
        self.assertEqual(v.retry_delay(429, "21", 0), 21)
        self.assertIsNone(v.retry_delay(429, "120", 0))
        self.assertIsNone(v.retry_delay(403, None, 0))
        client = v.Client("fixture", ("fixture", "fixture"), "fixture")
        client.access, client.expires = "old", v.now() + timedelta(seconds=30)
        replies = [(None, 401, v.now()), ({"access_token": "new", "expires_in": 200}, 200, v.now()),
                   ({"data": []}, 200, v.now())]
        with patch.object(client, "g2a_request", side_effect=replies) as send:
            payload, status, _ = client.get("fixture", "/v3/sales/bestsellers", {})
        self.assertEqual((payload, status), ({"data": []}, 200))
        self.assertEqual(send.call_args_list[-1].kwargs["headers"], {"Authorization": "Bearer new"})
        self.assertEqual(client.denied, {})

    def test_demand_rejects_unfiltered_response(self):
        api = ApiFixture()
        record = e.demand_batch(api, ["93000000000001"])["93000000000001"]
        self.assertEqual(len(record["errors"]), 3)
        self.assertEqual(record["counts"], {})

    def test_bulk_price_and_coverage_are_never_hard_filters(self):
        other_id = "93010000002002"
        other = {**CANDIDATE, "g2a_id": other_id, "bulk_base": None}
        catalog = {"entries": [CANDIDATE, other]}
        first, unchecked, _ = e.grouped_candidates(catalog, {}, "full-scan", {}, {}, {}, 1)
        self.assertEqual(len(unchecked), 1)
        second, _, _ = e.grouped_candidates(catalog, {}, "full-scan", {}, {first[0][0]: v.now().isoformat()}, {}, 1)
        self.assertEqual(second[0][0], unchecked[0])

    def test_incremental_coverage_and_all_scan_reach_the_same_universe(self):
        entries = [{**CANDIDATE, "g2a_id": str(93010000002001 + i)} for i in range(13)]
        catalog = {"entries": entries}
        all_rows, unchecked, _ = e.grouped_candidates(catalog, {}, "full-scan", {}, {}, {}, None)
        self.assertEqual(unchecked, [])
        seen = {}
        for i in range(5):
            rows, _, _ = e.grouped_candidates(catalog, {}, "full-scan", {}, seen, {}, 3)
            seen.update((sku, str(i)) for sku, _ in rows)
        self.assertEqual(set(seen), {sku for sku, _ in all_rows})

    def test_catalog_refresh_discovers_mappings_and_restock_without_replacing_on_error(self):
        live = {"id": PRODUCT, "name": CANDIDATE["supplier_name"], "marketplaceProductIds": {"g2a": SKU},
                "type": "key", "platform": {"code": "STEAM"}, "isReleased": True,
                "listings": [listing("stock", "10", 15)]}
        new_sku = "93010000002002"
        other = {**live, "id": "DEMO0202", "marketplaceProductIds": {"g2a": new_sku}}
        at = v.now().isoformat()
        previous = {"entries": [{**CANDIDATE, "supplier_hint": None}]}
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "catalog.json.gz"
            page = {"total": 2, "take": 50, "page": 1, "data": [live, other]}
            catalog = build_catalog([(page, at)], {}, target, "fixture", previous=previous)
            self.assertEqual(catalog["coverage"]["new_mapping"], 1)
            self.assertEqual(catalog["coverage"]["restocked"], 1)
            self.assertEqual(catalog["coverage"]["removed_mappings"], 0)
            self.assertEqual(read_catalog(target)["entries"][0]["supplier_hint"], "10.0250")
            before = target.read_bytes()
            with self.assertRaisesRegex(ValueError, "pagination"):
                build_catalog([({**page, "total": 3}, at)], {}, target, "invalid", previous=catalog)
            self.assertEqual(target.read_bytes(), before)
            reduced = build_catalog([({**page, "total": 1, "data": [live]}, at)], {}, target, "fixture", previous=catalog)
            self.assertEqual(reduced["coverage"]["removed_mappings"], 1)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_google_token_cache_uses_windows_dpapi(self):
        fixture = b"Google OAuth test data, no credentials"
        protected = sheets_auth.dpapi(fixture, protect=True)
        self.assertNotIn(fixture, protected)
        self.assertEqual(sheets_auth.dpapi(protected, protect=False), fixture)

    def test_sheet_failure_preserves_last_published_tables_and_expiration(self):
        managed = [{"properties": {"sheetId": index, "title": title}, "developerMetadata": [
            {"metadataKey": sheets.MARKER, "metadataValue": title}]} for index, title in enumerate(sheets.TABS, 1)]
        failure = {"status": "FAILED", "finished_at": "2026-11-30T08:00:00Z", "message": "Vendor API unavailable"}
        requests = sheets.publication_requests(failure, {}, managed)
        self.assertEqual(len(requests), 2)
        for request in requests:
            update = request["updateCells"]
            self.assertEqual((update["start"]["rowIndex"], update["start"]["columnIndex"]), (0, 0))
            self.assertEqual(update["fields"], "userEnteredValue")
            self.assertIn("original freshness cutoff", update["rows"][0]["values"][0]["userEnteredValue"]["stringValue"])

    def test_sheet_setup_removes_only_its_own_placeholder(self):
        initial = [{"properties": {"sheetId": 0, "title": sheets.SETUP_TAB}}]
        workbook = sheets.batch({title: [] for title in sheets.TABS}, initial)
        self.assertEqual([r["addSheet"]["properties"]["title"] for r in workbook if "addSheet" in r], list(sheets.TABS))
        self.assertEqual(workbook[-1], {"deleteSheet": {"sheetId": 0}})
        unrelated = [{"properties": {"sheetId": 0, "title": "Sheet1"}}]
        other = sheets.batch({title: [] for title in sheets.TABS}, unrelated)
        self.assertFalse(any("deleteSheet" in r for r in other))

    def test_sheet_verification_reads_back_both_tabs_and_product_details(self):
        url = sheets.product_link(SKU, NAME)
        metadata, data = [], []
        for i, (title, (headers, _)) in enumerate(sheets.TABS.items(), 1):
            props = {"sheetId": i, "title": title, "gridProperties": {"frozenRowCount": 5}}
            metadata.append({"properties": props, "basicFilter": {"range": {"sheetId": i}},
                             "developerMetadata": [{"metadataKey": sheets.MARKER, "metadataValue": title}]})
            rows = [[{}], [{}], [{"formattedValue": "Promo ends December 10, 2026 at 11:59 CET"}], [{}],
                    [{"formattedValue": name, "userEnteredFormat": {"textFormat": {"bold": True}}} for name in headers],
                    [{} for _ in headers]]
            rows[-1][0] = {"formattedValue": NAME, "hyperlink": url}
            rows[-1][3 if i == 1 else 7] = {"userEnteredFormat": {"numberFormat": {"type": "CURRENCY"}}}
            rows[-1][7 if i == 1 else 14] = {"note": "Pricing evidence"}
            data.append({"properties": props, "data": [{"rowData": [{"values": row} for row in rows]}]})
        session = unittest.mock.Mock()
        session.get.side_effect = [unittest.mock.Mock(status_code=200, **{"json.return_value": {"properties": {
            "title": sheets.WORKBOOK_TITLE}, "sheets": metadata}}),
            unittest.mock.Mock(status_code=200, **{"json.return_value": {"sheets": data}})]
        verified = sheets.SheetsPublisher("example_spreadsheet_1234", session).verify()
        self.assertEqual(verified["title"], sheets.WORKBOOK_TITLE)
        for result in verified["tabs"].values():
            self.assertEqual((result["product_links"], result["currency_sample_rows"], result["pricing_note_samples"]), (1, 1, 1))
            self.assertIn("11:59 CET", result["promotion"])

    def test_archived_sources_keep_historical_positives_out_of_live_state(self):
        rows = [row for row in v.csvread(scanner.ARCHIVE) if title(row["product_name"])]
        self.assertEqual(len(rows), 3)
        positive = [r for r in rows if (v.number(r["current_profit_eur"]) or 0) > 0]
        self.assertEqual({r["product_id"] for r in positive}, {"93000000000001", "93000000000002"})
        for row in positive:
            quote = D(row["keybin_quote_eur"])
            proceeds = D(row["current_proceeds_eur"])
            self.assertEqual(proceeds - quote * (1 + v.BUYER_RATE), D(row["current_profit_eur"]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            scanner.replay_archive(path)
            self.assertFalse((path / "scanner.sqlite3").exists())

    def test_sheet_batch_preserves_prices_and_marks_freshness(self):
        class Response:
            status_code = 200

            def json(self):
                return {"sheets": []}

        class Session:
            def get(self, *args, **kwargs):
                return Response()

            def post(self, endpoint, **kwargs):
                self.endpoint, self.payload = endpoint, kwargs["json"]
                return Response()

        row = evaluate(ApiFixture())
        report = {"status": "PARTIAL", "mode": "full-scan", "coverage": {"unchecked": 100},
                  "finished_at": v.now().isoformat(), "message": "Bounded scan.", "promotions": [],
                  "promotion_source_url": "https://www.g2a.com/news/features/security/reduced-selling-fees-deals/"}
        session = Session()
        self.assertIn("docs.google.com", sheets.SheetsPublisher("example_spreadsheet_1234", session).publish(report, [row], []))
        requests = session.payload["requests"]
        self.assertTrue(session.endpoint.endswith(":batchUpdate"))
        self.assertEqual(sum("updateCells" in request for request in requests), 2)
        self.assertEqual(sum("setBasicFilter" in request for request in requests), 2)
        colors = [r["addConditionalFormatRule"]["rule"]["booleanRule"] for r in requests
                  if "addConditionalFormatRule" in r]
        greens = [rule for rule in colors if rule["format"]["backgroundColor"] == sheets.AVAILABLE]
        self.assertEqual(len(greens), 2)
        for rule in greens:
            formula = rule["condition"]["values"][0]["userEnteredValue"]
            self.assertIn('5)<>"Stale"', formula)
            self.assertIn('SEARCH(" · refresh "', formula)
        self.assertEqual(sum(rule["format"]["backgroundColor"] == sheets.RED for rule in colors), 1)
        self.assertEqual(sum(rule["format"]["backgroundColor"] == sheets.STALE for rule in colors), 2)
        action = next(r["updateCells"] for r in requests if "updateCells" in r)
        self.assertEqual(len(action["rows"][4]["values"]), len(sheets.ACTION))
        product_formula = action["rows"][5]["values"][0]["userEnteredValue"]["formulaValue"]
        self.assertTrue(product_formula.startswith('=HYPERLINK('))
        self.assertIn('i' + SKU + '",', product_formula)
        self.assertNotIn("NOW()", product_formula)
        published = action["rows"][5]["values"]
        self.assertIn("numberValue", published[3]["userEnteredValue"])
        self.assertEqual(published[sheets.ACTION.index("Last Checked")]["userEnteredValue"]["stringValue"], sheets.timestring(row["checked_at"]))
        self.assertIn('"Stale · "', published[sheets.ACTION.index("Time Since Last Update")]["userEnteredValue"]["formulaValue"])
        self.assertIn("minutesOld", published[sheets.ACTION.index("Time Since Last Update")]["userEnteredValue"]["formulaValue"])
        self.assertEqual(published[8]["userEnteredFormat"]["numberFormat"]["pattern"], '"€"0.00;-"€"0.00')
        self.assertEqual([published[sheets.ACTION.index(name)]["userEnteredFormat"]["numberFormat"]["pattern"]
                          for name in ("Margin %", "ROI %")], ["0.00%"] * 2)
        self.assertNotIn("Stale", sheets.action_row(row, lost=True)[sheets.ACTION.index("Time Since Last Update")]["userEnteredValue"]["formulaValue"])
        supplier = next(sheets.details_rows(row))
        self.assertEqual(supplier[sheets.DETAILS.index("Last Checked")]["userEnteredValue"]["stringValue"],
                         sheets.timestring(row["checked_at"]))
        self.assertIn("numberValue", supplier[7]["userEnteredValue"])
        self.assertNotIn("NOW()", supplier[0]["userEnteredValue"]["formulaValue"])
        self.assertIn('"Stale · "', supplier[sheets.DETAILS.index("Time Since Last Update")]["userEnteredValue"]["formulaValue"])
        self.assertEqual(supplier[15]["userEnteredFormat"]["numberFormat"]["pattern"], '"€"0.00;-"€"0.00')
        self.assertEqual([supplier[sheets.DETAILS.index(name)]["userEnteredFormat"]["numberFormat"]["pattern"]
                          for name in ("Margin %", "ROI %")], ["0.00%"] * 2)
        self.assertTrue(any("NO LONGER PROFITABLE" in str(r) for r in requests if "addConditionalFormatRule" in r))
        grid = [{"properties": {"sheetId": 2, "title": "Action Sheet"}}]
        with self.assertRaisesRegex(ValueError, "not managed"):
            sheets.batch(sheets.content(report, [], []), grid)
        failed = {**report, "status": "FAILED", "message": "Preflight failed"}
        self.assertIn("SCAN FAILED", sheets.content(failed, [], [])["Action Sheet"][0][0]["userEnteredValue"]["stringValue"])


if __name__ == "__main__":
    unittest.main()
