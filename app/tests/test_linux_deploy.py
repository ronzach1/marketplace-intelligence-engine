"""Regression tests for Linux service credentials and mutual exclusion."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import scanner
from history import run_lock
from linux_credentials import DRIVE_FILE, MARKETPLACE_FIELDS, TOKEN_URI
from sheets_auth import authorized_session


@unittest.skipUnless(sys.platform == "linux", "Linux deployment")
class LinuxDeployTests(unittest.TestCase):
    def setUp(self):
        fixtures = tempfile.TemporaryDirectory()
        self.addCleanup(fixtures.cleanup)
        self.directory = Path(fixtures.name)
        env = patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(self.directory)})
        env.start()
        self.addCleanup(env.stop)

    def credential(self, name, info, mode=0o400):
        path = self.directory / name
        if path.exists():
            path.chmod(0o600)
        path.write_text(json.dumps(info), encoding="utf-8")
        path.chmod(mode)
        return path

    def test_service_credentials_do_not_use_fallback_or_log_values(self):
        values = ("fixture-keybin-value", "fixture-client-value", "fixture-secret-value")
        info = dict(zip(MARKETPLACE_FIELDS, values))
        path = self.credential("marketplace.json", info)
        with patch.object(scanner.v, "secret") as fallback, patch.object(scanner, "load_windows_credentials") as loader:
            client = scanner.get_client(0.5, "pwsh")
            self.assertEqual((client.keybin, *client.seller), values)
            self.assertEqual(client.interval, 0.5)
            self.assertEqual(client.attempts, 4)
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "^The scanner's systemd credential is unavailable or invalid$"):
                scanner.get_client(0.5, "pwsh")
            path.unlink()
            with self.assertRaises(ValueError):
                scanner.get_client(0.5, "pwsh")
            fallback.assert_not_called()
            loader.assert_not_called()

    def test_symlink_and_fifo_credentials_are_refused(self):
        source = self.credential("source", dict.fromkeys(MARKETPLACE_FIELDS, "fixture-value"))
        link = self.directory / "marketplace.json"
        link.symlink_to(source)
        with self.assertRaises(ValueError):
            scanner.get_client(0.25, "pwsh")
        link.unlink()
        os.mkfifo(link, 0o600)
        with self.assertRaises(ValueError):
            scanner.get_client(0.25, "pwsh")

    def test_google_credential_preserves_per_file_scope(self):
        info = {"client_id": "fixture-id", "client_secret": "fixture-google-secret", "refresh_token": "fixture-refresh",
                "token_uri": TOKEN_URI, "scopes": [DRIVE_FILE], "token": "discard-current-access-token"}
        self.credential("google.json", info)
        with patch("google.auth.load_credentials_from_file") as adc, authorized_session() as session:
            self.assertEqual(session.credentials.scopes, [DRIVE_FILE])
            self.assertIsNone(session.credentials.token)
            self.assertEqual(session.credentials.refresh_token, "fixture-refresh")
            adc.assert_not_called()
        info["scopes"].append("https://www.googleapis.com/auth/spreadsheets")
        self.credential("google.json", info)
        with self.assertRaises(ValueError):
            authorized_session()

    def test_process_lock_is_released_when_worker_is_killed(self):
        worker = subprocess.Popen(
            [sys.executable, "-c",
             "import time; from pathlib import Path; from history import run_lock;"
             "\nwith run_lock(Path(__import__('sys').argv[1])): print('locked', flush=True); time.sleep(30)",
             str(self.directory)],
            stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(worker.stdout.readline().strip(), "locked")
            with self.assertRaisesRegex(ValueError, "already running"):
                with run_lock(self.directory):
                    self.fail("A conflicting process acquired the state lock")
        finally:
            worker.kill()
            worker.wait(timeout=5)
            worker.stdout.close()
        with run_lock(self.directory):
            self.assertEqual(worker.returncode, -9)

    def test_power_shell_stream_rejects_invalid_routes_without_echoing_credentials(self):
        # Invalid stream input exercises the genuine subprocess and its envelope.
        # The suite runs inside the kernel socket filter, including this child.
        from complete_scan import KeybinStream

        code = ("import errno, socket\n"
                "try: socket.socket(socket.AF_INET)\n"
                "except OSError as error: assert error.errno == errno.EPERM\n"
                "else: raise AssertionError('IPv4 is available')")
        subprocess.run([sys.executable, "deploy/offline.py", sys.executable, "-c", code], check=True)
        client = scanner.v.Client("fixture-invalid-route-token", ("fixture-id", "fixture-secret"), scanner.get_powershell())
        stream = KeybinStream(client)
        try:
            first_line = stream({"id": "../off-route"})
            second_line = stream({"page": 10001})
            self.assertNotIn(client.keybin, first_line + second_line)
            first, second = map(json.loads, (first_line, second_line))
            self.assertEqual(first["status"], "Keybin transport error")
            self.assertEqual(second["status"], "Keybin transport error")
            self.assertIsNone(first["body"])
            self.assertIsNone(second["body"])
        finally:
            stream.close()
