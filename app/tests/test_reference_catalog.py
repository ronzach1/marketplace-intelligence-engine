from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import complete_scan
from deploy.qualify_reference import exercise, verify_network_isolation
from deploy.backup_state import copy_state
import engine
import reference_catalog as ref
import scanner


BASE = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
A, B, C, D, E, OTHER = (f"9300000000000{i}" for i in range(1, 7))


def item(sku, sales, name="Example - Steam - Key (GLOBAL)"):
    return {"productId": sku, "productName": name, "soldItemsQuantity": sales}


class Feed:
    def __init__(self, rows, start=BASE, page_size=2):
        self.rows = rows
        self.start = start
        self.page_size = page_size
        self.pages = []
        self.calls = []
        self.denied = {}
        self.modify = lambda page, body: (body, 200)

    def get(self, label, path, params):
        assert (label, path) == ("G2A demand", engine.DEMAND_ROUTE)
        assert params == dict(daysNumber=30, page=params["page"], itemsPerPage=self.page_size)
        page = params["page"]
        self.pages.append(page)
        offset = (page - 1) * self.page_size
        body, status = self.modify(page, {
            "meta": dict(page=page, itemsPerPage=self.page_size, totalResults=len(self.rows)),
            "data": self.rows[offset:offset + self.page_size],
        })
        return body, status, self.start + timedelta(seconds=page)


class ReferenceCatalogTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.catalog = ref.Catalog(self.state, writable=True)
        self.addCleanup(self.catalog.close)
        page_size = patch.object(engine, "DEMAND_PAGE_SIZE", 2)
        page_size.start()
        self.addCleanup(page_size.stop)

    def ranking(self, feed, minimum=15, max_pages=150):
        return engine.read_ranked_demand(feed.get, minimum=minimum, max_pages=max_pages)

    def save(self, feed, minimum=15, source="manual"):
        return self.catalog.record(self.ranking(feed, minimum), source, minimum,
                                   feed.start + timedelta(minutes=1))

    def test_inclusive_cutoff_crosses_pages_and_stops_at_first_below(self):
        feed = Feed([item(A, 30), item(B, 15), item(C, 15), item(OTHER, 15),
                     item(D, 14), item("93000000000007", 8), item(E, 3)])
        metadata = self.save(feed)
        data = self.catalog.current()
        self.assertEqual(feed.pages, [1, 2, 3])
        self.assertEqual((metadata["product_count"], data["duplicates"], data["last_sales"]), (4, 0, 8))
        self.assertEqual([r["sku"] for r in data["products"]], [A, B, C, OTHER])
        self.assertEqual(self.catalog.history(B)[0]["observed_at"], (BASE + timedelta(seconds=1)).isoformat())
        self.assertEqual(self.catalog.history(C)[0]["observed_at"], (BASE + timedelta(seconds=2)).isoformat())
        self.assertEqual(self.catalog.history(D)[0]["sales_30d"], 14)
        self.assertEqual(self.catalog.history(E), [])

    def test_exact_duplicates_preserve_trading_projection_but_block_reference_refresh(self):
        self.save(Feed([item(A, 25), item(B, 11)]))
        previous = self.catalog.current()
        later = BASE + timedelta(days=1)
        feed = Feed([item(B, 22), item(C, 15), item(C, 15), item(D, 9)], later)
        ranking = self.ranking(feed)
        self.assertEqual(engine.ranked_for_ids(ranking, {B, C})["duplicates"], 1)
        with self.assertRaisesRegex(ValueError, "Duplicate ranked SKUs"):
            self.catalog.refresh(15, lambda _: ranking, lambda: later + timedelta(minutes=1), force=True)
        config = scanner.read_config(Path("config.example.json"))
        work = complete_scan.Checkpoint(self.state / "complete-scan", config)
        with closing(work.db), work.db:
            work.db.execute("INSERT INTO candidates VALUES (?,1,'[]')", (C,))
            with redirect_stderr(StringIO()):
                trading = complete_scan.prepare_ranked_demand(work, feed, [C], config)
            self.assertEqual(trading["rows"], {C: (15, "Example - Steam - Key (GLOBAL)")})
        self.assertEqual(self.catalog.current(), previous)
        self.assertEqual(self.catalog.history(C), [])

    def test_reference_backup_rejects_invalid_db_and_supports_existing_state_without_it(self):
        from deploy.acceptance_fixture import seed

        original = self.state / "legacy"
        original.mkdir()
        seed(original)
        (original / "scanner.lock").touch()
        (original / "sheets.json").write_text('{"spreadsheet_id":"fixture"}', encoding="utf-8")
        backup = copy_state(original, self.state / "legacy-backup")
        self.assertNotIn("reference_catalog", backup)
        (original / ref.FILENAME).write_bytes(b"damaged")
        with self.assertRaises(sqlite3.DatabaseError):
            copy_state(original, self.state / "damaged-backup")

    def test_terminal_page_qualifies_even_if_every_observation_meets_cutoff(self):
        metadata = self.save(Feed([item(A, 50), item(B, 15), item(C, 15)]))
        self.assertEqual((metadata["product_count"], metadata["exhausted"], metadata["pages"]), (3, 1, 2))
        new = self.save(Feed([], BASE + timedelta(days=1)))
        self.assertEqual((new["product_count"], new["exhausted"]), (0, 1))
        self.assertEqual(self.catalog.changes()["left"][0]["reason"], "omitted_from_ranking")

    def test_only_steam_keys_are_members_and_change_reasons_preserve_unknowns(self):
        self.save(Feed([item(A, 30), item(B, 27), item(C, 20), item(D, 15),
                        item(OTHER, 14, "Example Steam Gift GLOBAL")]))
        next_day = BASE + timedelta(days=1)
        self.save(Feed([item(C, 40, "Example Steam Account GLOBAL"), item(E, 20),
                        item(D, 19), item(B, 14), item(OTHER, 10, "Example Xbox Key GLOBAL")], next_day))
        with closing(ref.Catalog(self.state)) as reader:
            self.assertEqual([r["sku"] for r in reader.current()["products"]], [E, D])
            self.assertEqual(reader.changes(), {"entered": [E], "left": [
                {"sku": A, "reason": "outside_ranked_prefix", "sales_30d": None},
                {"sku": B, "reason": "below_monthly_cutoff", "sales_30d": 14},
                {"sku": C, "reason": "outside_steam_key_scope", "sales_30d": 40},
            ]})
            self.assertEqual([r["sales_30d"] for r in reader.history(B)], [27, 14])
            self.assertEqual([r["sales_30d"] for r in reader.history(A)], [30])
            self.assertEqual(reader.history(C)[-1]["steam_title"], "")
            self.assertEqual(set(reader.current()["products"][0]),
                             {"sku", "name", "steam_title", "sales_30d", "observed_at"})

    def test_inconsistent_or_partial_walk_leaves_last_catalog_and_history_intact(self):
        self.save(Feed([item(A, 25), item(B, 11)]))
        previous = self.catalog.current()

        def different_total(body):
            body["meta"]["totalResults"] += 1
            return body, 200

        for max_pages, transform, message in (
            (1, lambda p, b: (b, 200), "page limit"),
            (150, lambda p, b: (None, 429) if p == 2 else (b, 200), "429"),
            (150, lambda p, b: different_total(b) if p == 2 else (b, 200), "pagination"),
            (150, lambda p, b: ({**b, "data": [item(A, 21)]}, 200) if p == 2 else (b, 200),
             "conflicting duplicate"),
            (150, lambda p, b: ({**b, "data": [item(E, 24)]}, 200) if p == 2 else (b, 200),
             "out of sales order"),
        ):
            with self.subTest(message=message):
                later = BASE + timedelta(days=1)
                feed = Feed([item(A, 22), item(C, 21), item(D, 14)], later)
                feed.modify = transform
                with self.assertRaisesRegex(ValueError, message):
                    self.catalog.refresh(15, lambda n: self.ranking(feed, n, max_pages),
                                         lambda: later + timedelta(minutes=1), force=True)
                self.assertEqual(self.catalog.current(), previous)
                self.assertEqual(self.catalog.history(C), [])
                self.assertEqual(self.catalog.db.execute("SELECT count(*) FROM rankings").fetchone()[0], 1)

    def test_incomplete_storage_transaction_rolls_back_rank_and_membership(self):
        self.save(Feed([item(A, 20)]))
        original = self.catalog.current()
        self.catalog.db.execute(f"""
            CREATE TRIGGER refuse_test_row BEFORE INSERT ON demand_observations WHEN new.sku='{C}'
            BEGIN SELECT RAISE(ABORT, 'test interrupt'); END;
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.save(Feed([item(B, 31), item(C, 24)], BASE + timedelta(days=1)))
        self.assertEqual(self.catalog.current(), original)
        self.assertEqual(self.catalog.history(B), [])
        self.assertEqual(self.catalog.db.execute("SELECT count(*) FROM rankings").fetchone()[0], 1)

    def test_manual_refresh_reuses_recent_complete_scan_and_can_reproject(self):
        self.save(Feed([item(A, 25), item(B, 19), item(C, 9), item(D, 8), item(E, 7)]), source="complete_scan")
        fetch = Mock(side_effect=AssertionError("No G2A requests expected"))
        clock = lambda: BASE + timedelta(days=2)
        before = self.catalog.current()
        same = self.catalog.refresh(15, fetch, clock)
        self.assertTrue(same["reused_ranking"])
        self.assertEqual(same["id"], before["id"])
        narrower = self.catalog.refresh(20, fetch, clock)
        self.assertEqual((narrower["product_count"], narrower["source"]), (1, "complete_scan"))
        self.assertEqual(self.catalog.changes()["left"], [
            {"sku": B, "reason": "below_monthly_cutoff", "sales_30d": 19},
        ])
        fetch.assert_not_called()
        self.assertEqual(self.catalog.history(B)[0]["observed_at"], (BASE + timedelta(seconds=1)).isoformat())

    def test_stale_or_too_shallow_rank_cannot_satisfy_manual_refresh(self):
        self.save(Feed([item(A, 30), item(B, 20), item(C, 11), item(D, 9), item(E, 8)]), source="complete_scan")
        for minimum, age in ((8, 1), (15, 8)):
            with self.subTest(minimum=minimum, age=age):
                now = BASE + timedelta(days=age)
                feed = Feed([item(A, 14), item(E, minimum)], now)
                if minimum == 15:
                    feed.rows.reverse()
                fetch = Mock(side_effect=lambda n: self.ranking(feed, n))
                result = self.catalog.refresh(minimum, fetch, lambda: now + timedelta(minutes=1))
                fetch.assert_called_once_with(minimum)
                self.assertFalse(result["reused_ranking"])
        self.assertEqual([row["sales_30d"] for row in self.catalog.history(A)], [30, 14, 14])

    def test_out_of_order_recovery_cannot_replace_newer_version(self):
        self.save(Feed([item(E, 20)], BASE + timedelta(days=2)))
        latest = self.catalog.current()
        older_feed = Feed([item(A, 100)], BASE + timedelta(days=1))
        earlier = self.ranking(older_feed)
        self.catalog.record(earlier, "complete_scan", 15, BASE + timedelta(days=2, minutes=1))
        self.assertEqual(self.catalog.current(), latest)
        self.assertEqual(self.catalog.history(A)[0]["sales_30d"], 100)

    def test_expired_checkpoint_evidence_is_archived_without_becoming_current(self):
        old = self.ranking(Feed([item(A, 100)]))
        time = BASE + timedelta(days=ref.MAX_AGE.days + 1)
        self.assertIsNone(self.catalog.record(old, "complete_scan", 15, time))
        self.assertIsNone(self.catalog.current())
        self.assertEqual(self.catalog.history(A)[0]["sales_30d"], 100)
        with self.assertRaisesRegex(ValueError, "fresh, complete"):
            self.catalog.refresh(15, lambda _: old, lambda: time, force=True)
        self.assertIsNone(self.catalog.current())

    def test_complete_scan_reuses_rank_without_changing_filtered_queue_on_resume(self):
        config = scanner.read_config(Path("config.example.json"))
        work = complete_scan.Checkpoint(self.state / "complete-scan", config)
        self.addCleanup(work.db.close)
        with work.db:
            work.db.execute("INSERT INTO candidates VALUES (?,1,'[]')", (A,))
        feed = Feed([item(A, 31), item(C, 15), item(B, 10), item(D, 9), item(E, 8)])
        with patch.object(complete_scan.v, "now", return_value=BASE + timedelta(minutes=1)):
            with patch.object(ref.Catalog, "record", side_effect=sqlite3.OperationalError("test unavailable")):
                with redirect_stderr(StringIO()):
                    result = complete_scan.prepare_ranked_demand(work, feed, [A], config)
            self.assertEqual(result["rows"], {A: (31, "Example - Steam - Key (GLOBAL)")})
            self.assertIsNone(self.catalog.current())
            self.assertIsNotNone(work.get("reference_ranking"))
            resumed = complete_scan.prepare_ranked_demand(work, feed, [A], config)
        self.assertEqual(resumed["rows"], {A: [31, "Example - Steam - Key (GLOBAL)"]})
        self.assertEqual(feed.pages, [1, 2])
        self.assertIsNone(work.get("reference_ranking"))
        self.assertEqual([row["sku"] for row in self.catalog.current()["products"]], [A, C])
        self.assertEqual(self.catalog.current()["source"], "complete_scan")

    def test_manual_command_uses_config_and_cached_rank_without_credentials(self):
        self.save(Feed([item(A, 20), item(B, 18), item(C, 14)]), source="complete_scan")
        config = self.state / "sample.json"
        config.write_text(json.dumps({ref.SETTING: 20}), encoding="utf-8")
        output = StringIO()
        with (patch.object(ref.v, "now", return_value=BASE + timedelta(minutes=1)),
              patch.object(ref, "read_credential", side_effect=AssertionError("No credential read expected")),
              redirect_stdout(output)):
            self.assertEqual(ref.main(["--state-dir", str(self.state), "refresh", "--config", str(config)]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual((result["minimum"], result["product_count"], result["reused_ranking"]), (20, 1, True))
        self.assertEqual(ref.configured_minimum({}), 15)
        for bad in (True, 0, -1, "15", 15.5):
            with self.assertRaises(ValueError):
                ref.configured_minimum({ref.SETTING: bad})

    def test_manual_live_transport_ends_on_denial_with_no_reauthorization(self):
        client = Mock()
        client.login.return_value = (True, 200)
        client.access = "test-access"
        client.expires = BASE + timedelta(minutes=30)
        client.g2a_request.return_value = (None, 401, BASE)
        credential = {"G2A_CLIENT_ID": "test-id", "G2A_CLIENT_SECRET": "test-secret"}
        with (patch.dict("os.environ", {"CREDENTIALS_DIRECTORY": "/fixture"}),
              patch.object(ref, "read_credential", return_value=credential),
              patch.object(ref.v, "now", return_value=BASE),
              patch.object(ref.v, "Client", return_value=client) as construct):
            result = ref.fetch_ranking(15, .25, 150)
        self.assertIn("401", result["error"])
        construct.assert_called_once_with("", ("test-id", "test-secret"), None, interval=.25, attempts=1)
        client.login.assert_called_once()
        client.g2a_request.assert_called_once()
        client.close_g2a.assert_called_once()
        client.get.assert_not_called()

    def test_realistic_rank_scale_and_manual_refresh_process_lock(self):
        sample = self.state / "qualification"
        sample.mkdir()
        with patch.object(engine, "DEMAND_PAGE_SIZE", 100):
            result = exercise(sample)
        self.assertEqual((result["observations"], result["concurrent_refresh"]), (13700, "blocked"))

    def test_qualification_verifies_namespace_without_network_sockets(self):
        loopback = "Inter-| Receive | Transmit\n face |bytes\n    lo: 0 0 0\n"
        with (patch("socket.if_nameindex", side_effect=OSError(97, "Address family not supported")),
              patch.object(Path, "read_text", return_value=loopback) as read):
            verify_network_isolation()
        read.assert_called_once_with(encoding="ascii")

        for contents in ("", loopback + "  eth0: 0 0 0\n", loopback.replace("lo:", "lo ")):
            with self.subTest(contents=contents), patch.object(Path, "read_text", return_value=contents):
                with self.assertRaisesRegex(SystemExit, "needs an isolated network namespace"):
                    verify_network_isolation()
        with patch.object(Path, "read_text", side_effect=PermissionError):
            with self.assertRaisesRegex(SystemExit, "could not verify"):
                verify_network_isolation()
