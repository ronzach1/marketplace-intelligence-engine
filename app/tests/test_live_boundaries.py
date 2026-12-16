"""Exercise live request boundaries with generated credentials and no network."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import keybin_contract
import scanner
import validated as v


class LiveBoundaries(unittest.TestCase):
    def test_default_scan_client_cannot_load_credentials(self):
        config = scanner.read_config(scanner.ROOT / "config.example.json")
        options = scanner.make_parser().parse_args(["full-scan"])
        with patch.object(scanner, "get_powershell") as shell, patch.object(v, "secret") as secret:
            with self.assertRaisesRegex(ValueError, "Pass --live"):
                scanner.scan_client(config, options)
        shell.assert_not_called()
        secret.assert_not_called()

    def test_keybin_contract_places_only_fixture_routes_in_transport(self):
        data = {"token_header": "Fixture-Token", "product": {"path": "/fixture/{id}", "query": ""},
                "catalog": {"path": "/fixture", "query": "page={page}"}}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "request-contract.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            client = v.Client("dummy-keybin", ("dummy-client", "dummy-secret"), "unused",
                              keybin_contract=keybin_contract.load(path), interval=0)
            response = json.dumps({"status": 200, "body": '{"id":"DEMO0201"}'})
            with patch.object(client, "keybin_transport", return_value=response) as send:
                self.assertEqual(client.keybin_product("DEMO0201")[1], 200)
                self.assertEqual(send.call_args.args[0]["route"], "/fixture/DEMO0201")
                self.assertEqual(client.keybin_page(2)[1], 200)
                self.assertEqual(send.call_args.args[0]["query"], "page=2")

            for route in ("//fixture.invalid/{id}", "/../{id}", "https://fixture.invalid/{id}"):
                with self.subTest(route=route):
                    data["product"]["path"] = route
                    path.write_text(json.dumps(data), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "contract"):
                        keybin_contract.load(path)

    def test_g2a_rejects_writes_before_network_exchange(self):
        client = v.Client("unused", ("dummy-client", "dummy-secret"), None, interval=0)
        with patch.object(client, "g2a_exchange") as exchange:
            for route, form in (("/v3/offers", {"price": 1}), ("/v3/sales/bestsellers", {"period": 7})):
                with self.subTest(route=route):
                    with self.assertRaisesRegex(ValueError, "Unsupported G2A"):
                        client.g2a_request("fixture", route, form=form)
        exchange.assert_not_called()
