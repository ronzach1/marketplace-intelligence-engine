"""Qualify the reference catalog at realistic ranking scale under the scanner's service limits."""
from contextlib import closing, contextmanager, redirect_stdout
from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import complete_scan
from deploy.acceptance_fixture import seed
from deploy.backup_state import copy_state, sha256
import reference_catalog as ref
import scanner
import validated as v


class RankingFixture:
    calls = []
    denied = {}

    def __init__(self):
        self.pages = 0
        self.observed = v.now() - timedelta(minutes=1)

    def get(self, label, path, params):
        self.pages += 1
        page = self.pages
        assert label == "G2A demand" and path == "/v3/sales/bestsellers"
        assert params == dict(daysNumber=30, page=page, itemsPerPage=100)
        rows = []
        for index in range((page - 1) * 100, page * 100):
            sales = 17 if index < 10500 else 10 if index < 13699 else 9
            platform = "Xbox" if index % 5 == 0 else "Steam"
            rows.append(dict(productId=93000000000000 + index, soldItemsQuantity=sales,
                             productName=f"Fixture product {index} {platform} Key GLOBAL"))
        return {"meta": dict(page=page, itemsPerPage=100, totalResults=42000), "data": rows}, 200, self.observed


@contextmanager
def checkpoint(state, config):
    work = complete_scan.Checkpoint(state / "complete-scan", config)
    with closing(work.db):
        yield work


def exercise(state):
    seed(state)
    preserved = {name: sha256(state / name) for name in ("scanner.sqlite3", "catalog.json.gz")}
    config_path = APP / "config.example.json"
    feed = RankingFixture()
    config = scanner.read_config(config_path)
    with ref.run_lock(state), checkpoint(state, config) as work:
        with work.db:
            work.db.execute("INSERT INTO candidates VALUES ('93000000000001',1,'[]')")
        ranked = complete_scan.prepare_ranked_demand(work, feed, ["93000000000001"], config)
        assert list(ranked["rows"]) == ["93000000000001"]
        assert feed.pages == 137
        command = [sys.executable, "-B", str(APP / "reference_catalog.py"), "--state-dir", str(state),
                   "refresh", "--config", str(config_path)]
        busy = subprocess.run(command + ["--live", "--force-live"], capture_output=True, text=True, timeout=10)
        assert busy.returncode == 2 and "already running" in busy.stderr, busy.stderr
    output = StringIO()
    with redirect_stdout(output):
        assert ref.main(command[3:]) == 0
    cached = json.loads(output.getvalue())
    assert cached["product_count"] == 8400 and cached["reused_ranking"]
    with closing(ref.Catalog(state)) as catalog:
        assert len(catalog.current()["products"]) == 8400
        assert catalog.db.execute("SELECT count(*) FROM demand_observations").fetchone()[0] == 13700
        assert catalog.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not catalog.db.execute("PRAGMA foreign_key_check").fetchall()
        original_view = catalog.current()
        original_history = catalog.history("93000000000001")
    (state / "runs").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="reference-restore-") as folder:
        backup, restored = (Path(folder) / name for name in ("backup", "restored"))
        backed_up = copy_state(state, backup)
        recovered = copy_state(backup, restored)
        assert backed_up["reference_catalog"] == recovered["reference_catalog"]
        assert backed_up["database"] == recovered["database"]
        assert sha256(state / "catalog.json.gz") == sha256(restored / "catalog.json.gz")
        with closing(ref.Catalog(restored)) as catalog:
            assert catalog.current() == original_view
            assert catalog.history("93000000000001") == original_history
    assert all(sha256(state / name) == digest for name, digest in preserved.items())
    return dict(ranked_pages=feed.pages, observations=13700, reference_steam_keys=8400,
                concurrent_refresh="blocked", complete_scan_reuse="passed", preserved_ledger_and_supplier="passed",
                reference_backup_restore="passed")


def verify_network_isolation():
    # /proc/self/net exposes this process's network namespace without opening a socket.
    try:
        lines = Path("/proc/self/net/dev").read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        raise SystemExit("Reference qualification could not verify its network namespace") from None
    if (len(lines) != 3 or not lines[0].startswith("Inter-|")
            or not lines[1].lstrip().startswith("face |") or lines[2].partition(":")[0].strip() != "lo"
            or ":" not in lines[2]):
        raise SystemExit("Reference qualification needs an isolated network namespace")


def main():
    verify_network_isolation()
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="reference-qualification-") as folder:
        result = exercise(Path(folder))

    print(json.dumps(dict(reference_catalog_qualification="passed",
                          elapsed_seconds=round(time.monotonic()-started, 3),
                          external_requests=0, **result)), flush=True)


if __name__ == "__main__":
    main()
