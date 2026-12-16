"""Copy an explicitly selected scanner state into a new staging directory."""

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from history import run_lock
from reference_catalog import FILENAME as REFERENCE_DB


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def metrics(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute(
            "PRAGMA foreign_key_check"
        ).fetchone():
            raise ValueError("SQLite integrity or foreign-key check failed")
        tables = db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        counts = {}
        for (name,) in tables:
            quoted_name = name.replace('"', '""')
            counts[name] = db.execute(f'SELECT COUNT(*) FROM "{quoted_name}"').fetchone()[0]
        if path.name == "scanner.sqlite3":
            counts["tracked_states"] = dict(db.execute("SELECT state, COUNT(*) FROM tracked GROUP BY state"))
            counts["publication_states"] = dict(db.execute("SELECT status, COUNT(*) FROM publications GROUP BY status"))
        return counts


def sqlite_backup(source, target):
    before = metrics(source)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
    if metrics(target) != before:
        raise ValueError("Source and destination SQLite row counts differ")


def checkpoint_files(folder):
    return sorted(path for path in folder.rglob("complete-scan.sqlite3") if path.is_file())


def reference_metrics(folder):
    path = folder / REFERENCE_DB
    if not os.path.lexists(path):
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError("Reference catalog backup requires a regular database file")
    counts = metrics(path)
    if not {"rankings", "demand_observations", "catalog_versions"} <= counts.keys():
        raise ValueError("Reference catalog database schema is incomplete")
    return counts


def backup_databases(source, destination):
    reference = reference_metrics(source)
    sqlite_backup(source / "scanner.sqlite3", destination / "scanner.sqlite3")
    if reference is not None:
        sqlite_backup(source / REFERENCE_DB, destination / REFERENCE_DB)
        if reference_metrics(destination) != reference:
            raise ValueError("Reference catalog backup counts differ")


def manifest(folder):
    with gzip.open(folder / "catalog.json.gz", "rt", encoding="utf-8") as stream:
        catalog_size = len(json.load(stream)["entries"])
    db = folder / "scanner.sqlite3"
    files = sorted(path for path in folder.rglob("*") if path.is_file() and path.name != "scanner.lock")
    result = {
        "database": metrics(db),
        "checkpoints": {path.relative_to(folder).as_posix(): metrics(path) for path in checkpoint_files(folder)},
        "catalog_entries": catalog_size,
        "audit_run_directories": sum(path.is_dir() for path in (folder / "runs").glob("*")),
        "file_sha256": {path.relative_to(folder).as_posix(): sha256(path) for path in files},
    }
    reference = reference_metrics(folder)
    if reference is not None:
        result["reference_catalog"] = reference
    return result


def copy_state(source, destination):
    if not (source / "scanner.lock").is_file() or not (source / "scanner.sqlite3").is_file():
        raise ValueError("The specified source is missing the existing scanner ledger or lock")
    destination.mkdir(mode=0o700, parents=False)
    with run_lock(source):
        backup_databases(source, destination)
        for name in ("catalog.json.gz",):
            path = source / name
            if path.is_file():
                shutil.copy2(path, destination / name)
        audit_names = {
            "coverage.json", "requests.json", "evaluations.json", "action.json", "publication.json",
            "discovery-evaluations.json", "catalog.json.gz", "complete-scan.sqlite3",
        }
        for area in ("runs", "complete-scan"):
            for path in sorted((source / area).rglob("*")):
                if not path.is_file() or path.name not in audit_names:
                    continue
                target = destination / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                if path.name == "complete-scan.sqlite3":
                    sqlite_backup(path, target)
                else:
                    shutil.copy2(path, target)
        (destination / "scanner.lock").touch(mode=0o600)
    return manifest(destination)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--backup-to", type=Path)
    mode.add_argument("--restore-to", type=Path)
    mode.add_argument("--compare", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    destination = args.backup_to or args.restore_to
    actual = copy_state(args.state, destination) if destination else manifest(args.state)
    if args.compare:
        if actual != json.loads(args.compare.read_text(encoding="utf-8-sig")):
            raise SystemExit("Migration verification failed")
        actual.pop("file_sha256")
    print(json.dumps(actual, indent=2))


if __name__ == "__main__":
    main()
