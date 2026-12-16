"""Run the regression suite against an ephemeral copy with synthetic inputs."""

import os
import shutil
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from prepare_test_fixtures import prepare


def guard_network():
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_resolve = socket.getaddrinfo

    def local(host):
        if host not in (None, "localhost", "127.0.0.1", "::1"):
            raise AssertionError("Offline tests may use loopback only")

    def check_connect(connect):
        def checked(sock, address):
            if isinstance(address, tuple):
                local(address[0])
            return connect(sock, address)
        return checked

    def resolve(host, *args, **kwargs):
        local(host)
        return original_resolve(host, *args, **kwargs)

    socket.socket.connect = check_connect(original_connect)
    socket.socket.connect_ex = check_connect(original_connect_ex)
    socket.getaddrinfo = resolve


def main():
    source = Path(__file__).resolve().parents[1] / "app"
    guard_network()
    with tempfile.TemporaryDirectory(prefix="wholesale-offline-") as folder:
        app = Path(folder) / "app"
        shutil.copytree(source, app, ignore=shutil.ignore_patterns(
            "data", "recovered-targets.json", "replay-coverage.json", "config.json",
            "state", "validation-state", "targeted-state", "__pycache__"))
        prepare(app)
        sys.path.insert(0, str(app))
        os.chdir(app)
        result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover("tests"))
        os.chdir(source.parent)
        return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
