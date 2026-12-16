"""Offline regressions for the systemd credential and bounded preflight."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import linux_credentials as credentials
import validated as v
import vendor_preflight


@unittest.skipUnless(sys.platform == "linux", "Linux systemd credential")
class VendorPreflightStages(unittest.TestCase):
    def test_credential_reader_accepts_systemd_acl_mask_and_rejects_world_access(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": folder}):
            fixture = Path(folder) / "marketplace.json"
            fixture.write_text('{"fixture":true}', encoding="utf-8")
            fixture.chmod(0o440)
            self.assertEqual(credentials.read_credential(fixture.name), {"fixture": True})
            fixture.chmod(0o444)
            with self.assertRaises(credentials.CredentialError):
                credentials.read_credential(fixture.name)

    def test_local_credential_failure_has_zero_request_stages(self):
        output = io.StringIO()
        with redirect_stdout(output), patch.object(credentials, "marketplace_credentials", side_effect=(
            credentials.CredentialError("credential_file_access")
        )), patch.object(vendor_preflight, "powershell_runtime") as powershell, patch.object(v, "Client") as client:
            self.assertEqual(vendor_preflight.main(), 2)
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertIn({"preflight_stage": "systemd_credential", "result": "failed",
                       "reason": "credential_file_access"}, events)
        self.assertEqual(events[-1], {"preflight_summary": "failed", "request_stages_started": 0,
                                      "known_http_responses": 0})
        powershell.assert_not_called()
        client.assert_not_called()

    def test_powershell_timeout_does_not_expose_subprocess_arguments(self):
        output = io.StringIO()
        with redirect_stdout(output), patch.object(
            credentials, "marketplace_credentials", return_value=("fake-key", ("fake-id", "fake-secret")),
        ), patch.object(vendor_preflight, "powershell_runtime", side_effect=(
            subprocess.TimeoutExpired(["fixture-sensitive-argument"], 1, stderr=b"fixture-sensitive-stderr")
        )), patch.object(v, "Client") as client:
            self.assertEqual(vendor_preflight.main(), 2)
        self.assertIn('"preflight_stage":"powershell_runtime","result":"failed","reason":"subprocess_timeout"',
                      output.getvalue())
        self.assertNotIn("fixture-sensitive", output.getvalue())
        client.assert_not_called()

    def test_oauth_denial_skips_retail_and_network_failure_contains_no_raw_status(self):
        events = []
        client = SimpleNamespace(
            login=lambda: (False, 403),
            keybin_product=lambda _: (None, "fixture-untrusted-status", None),
            keybin_edge_block=False,
        )
        result = vendor_preflight.checks(client, {"product_id": "sample", "keybin_product_id": "example"},
                                         lambda *event: events.append(event))
        self.assertIn(("g2a_oauth", "failed", 403), events)
        self.assertIn(("g2a_us_retail", "skipped", "oauth_failed"), events)
        self.assertIn(("keybin_product", "failed", "no_http_status"), events)
        self.assertNotIn("fixture-untrusted-status", json.dumps(result))
