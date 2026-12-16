"""Independent, versioned Market Steam-key demand catalog."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import sys
import os
from pathlib import Path

import engine
from linux_credentials import CredentialError, read_credential, text_field
from history import run_lock
from suppliers import G2A_ID, title
import validated as v


FILENAME = "g2a-reference.sqlite3"
DEFAULT_MINIMUM = 15
MAX_AGE = timedelta(days=7)
SETTING = "reference_min_monthly_sales"
SCHEMA = """
CREATE TABLE IF NOT EXISTS rankings (
    id INTEGER PRIMARY KEY,
    observed_at TEXT NOT NULL UNIQUE,
    finished_at TEXT NOT NULL,
    source TEXT NOT NULL,
    pages INTEGER NOT NULL,
    total INTEGER NOT NULL,
    duplicates INTEGER NOT NULL,
    last_sales INTEGER,
    exhausted INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS demand_observations (
    ranking_id INTEGER NOT NULL REFERENCES rankings(id),
    sku TEXT NOT NULL,
    name TEXT NOT NULL,
    steam_title TEXT NOT NULL,
    sales_30d INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (ranking_id, sku)
);
CREATE INDEX IF NOT EXISTS demand_observations_by_sku ON demand_observations(sku, ranking_id);
CREATE TABLE IF NOT EXISTS catalog_versions (
    id INTEGER PRIMARY KEY,
    ranking_id INTEGER NOT NULL REFERENCES rankings(id),
    minimum INTEGER NOT NULL,
    saved_at TEXT NOT NULL
);
"""


def configured_minimum(config):
    minimum = config.get(SETTING, DEFAULT_MINIMUM)
    if type(minimum) is not int or minimum < 1:
        raise ValueError("Reference catalog minimum monthly sales must be a positive integer")
    return minimum


def timestamp(value):
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(parsed, datetime) or parsed.utcoffset() is None:
        raise ValueError("Reference ranking requires a timezone-aware timestamp")
    return parsed.astimezone(timezone.utc).isoformat()


class Catalog:
    def __init__(self, state, writable=False):
        path = (state / FILENAME).resolve()
        uri = path.as_uri() + ("?mode=rwc" if writable else "?mode=ro")
        self.db = sqlite3.connect(uri, uri=True)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        if writable:
            self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def _version(self):
        return self.db.execute("""
            SELECT c.id, c.ranking_id, c.minimum, c.saved_at, r.observed_at, r.finished_at, r.source, r.pages,
                   r.total, r.duplicates, r.last_sales, r.exhausted
            FROM catalog_versions c JOIN rankings r ON c.ranking_id=r.id ORDER BY c.id DESC LIMIT 1
        """).fetchone()

    def _members(self, version):
        return self.db.execute("""
            SELECT sku, name, steam_title, sales_30d, observed_at FROM demand_observations
            WHERE ranking_id=? AND steam_title<>'' AND sales_30d>=? ORDER BY sales_30d DESC, sku
        """, (version["ranking_id"], version["minimum"]))

    def current(self):
        """Read one immutable catalog version with native Market SKUs and no supplier data."""
        version = self._version()
        if version is None:
            return None
        return {**dict(version), "products": [dict(row) for row in self._members(version)]}

    def history(self, sku):
        """Return the saved observations for a native SKU, with unknown counts left absent."""
        return [dict(row) for row in self.db.execute("""
            SELECT o.sku, o.name, o.steam_title, o.sales_30d, o.observed_at, r.source
            FROM demand_observations o JOIN rankings r ON o.ranking_id=r.id WHERE o.sku=?
            ORDER BY o.observed_at, r.id
        """, (sku,))]

    def changes(self):
        """Compare the last two catalog versions and explain membership departures."""
        current = self._version()
        if current is None:
            return {"entered": [], "left": []}
        previous = self.db.execute(
            "SELECT * FROM catalog_versions WHERE id<? ORDER BY id DESC LIMIT 1", (current["id"],)
        ).fetchone()
        old = {row["sku"] for row in self._members(previous)} if previous is not None else set()
        new = {row["sku"] for row in self._members(current)}
        ranking = {row["sku"]: row for row in self.db.execute(
            "SELECT sku, steam_title, sales_30d FROM demand_observations WHERE ranking_id=?", (current["ranking_id"],)
        )}
        left = []
        for sku in sorted(old - new):
            row = ranking.get(sku)
            if row is None:
                reason = "omitted_from_ranking" if current["exhausted"] else "outside_ranked_prefix"
            else:
                reason = "outside_steam_key_scope" if not row["steam_title"] else "below_monthly_cutoff"
            left.append({"sku": sku, "reason": reason, "sales_30d": row["sales_30d"] if row else None})
        return {"entered": sorted(new - old), "left": left}

    def _publish_available(self, minimum, now):
        ranked = self.db.execute("""
            SELECT * FROM rankings WHERE observed_at>=? AND finished_at<=? AND duplicates=0
                AND (exhausted OR last_sales<?) ORDER BY observed_at DESC LIMIT 1
        """, (timestamp(now - MAX_AGE), timestamp(now), minimum)).fetchone()
        if ranked is None:
            return None
        current = self._version()
        if current is not None and current["observed_at"] > ranked["observed_at"]:
            return None
        if current is None or (current["ranking_id"], current["minimum"]) != (ranked["id"], minimum):
            self.db.execute("INSERT INTO catalog_versions(ranking_id, minimum, saved_at) VALUES (?, ?, ?)",
                            (ranked["id"], minimum, timestamp(now)))
        version = self._version()
        return {**dict(version), "product_count": self.db.execute("""
            SELECT count(*) FROM demand_observations WHERE ranking_id=? AND steam_title<>'' AND sales_30d>=?
        """, (version["ranking_id"], minimum)).fetchone()[0]}

    def record(self, ranked, source, minimum, now):
        """Save validated ranking evidence and advance membership in one transaction."""
        if "error" in ranked:
            raise ValueError(ranked["error"])
        if ranked["duplicates"]:
            raise ValueError("Duplicate ranked SKUs leave reference catalog coverage unresolved")
        started, finished = timestamp(ranked["at"]), timestamp(ranked["finished_at"])
        if not started <= finished <= timestamp(now):
            raise ValueError("Reference ranking timestamps are inconsistent")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            prior = self.db.execute("SELECT id FROM rankings WHERE observed_at=?", (started,)).fetchone()
            if prior is None:
                insert = self.db.execute("""
                    INSERT INTO rankings(observed_at, finished_at, source, pages, total, duplicates, last_sales, exhausted)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (started, finished, source, ranked["pages"], ranked["total"], ranked["duplicates"],
                      ranked["last_sales"], ranked["exhausted"]))
                self.db.executemany("INSERT INTO demand_observations VALUES (?, ?, ?, ?, ?, ?)",
                                    ((insert.lastrowid, sku, name, title(name), sales, timestamp(observed))
                                     for sku, (sales, name, observed) in ranked["rows"].items()))
            return self._publish_available(minimum, now)

    def refresh(self, minimum, fetch, clock, *, force=False):
        if not force:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                cached = self._publish_available(minimum, clock())
            if cached is not None:
                return {"reused_ranking": True, **cached}
        ranked = fetch(minimum)
        if "error" in ranked:
            raise ValueError(ranked["error"])
        boundary = ranked["last_sales"]
        now = clock()
        if (not ranked["exhausted"] and (boundary is None or boundary >= minimum)
                or timestamp(ranked["at"]) < timestamp(now - MAX_AGE)):
            raise ValueError("Reference refresh did not produce a fresh, complete catalog")
        saved = self.record(ranked, "manual", minimum, now)
        if saved is None or saved["observed_at"] != timestamp(ranked["at"]):
            raise ValueError("Reference refresh did not produce a fresh, complete catalog")
        return {"reused_ranking": False, **saved}


def fetch_ranking(minimum, interval, max_pages):
    info = read_credential("marketplace.json") if os.environ.get("CREDENTIALS_DIRECTORY") else os.environ
    try:
        seller = tuple(text_field(info.get(key)) for key in ("G2A_CLIENT_ID", "G2A_CLIENT_SECRET"))
    except ValueError:
        raise CredentialError("g2a_seller_fields_invalid") from None
    client = v.Client("", seller, None, interval=interval, attempts=1)

    def get(label, path, params):
        if v.now() >= client.expires:
            return None, "G2A token expired during refresh", v.now()
        return client.g2a_request(label, path, params, headers={"Authorization": "Bearer " + client.access})

    try:
        ok, status = client.login()
        if not ok:
            return {"error": f"G2A seller authorization failed ({status})"}
        return engine.read_ranked_demand(get, minimum=minimum, max_pages=max_pages)
    finally:
        client.close_g2a()


def main(argv=None, *, fetch=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    refresh = commands.add_parser("refresh")
    refresh.add_argument("--config", type=Path, required=True)
    refresh.add_argument("--live", action="store_true", help="Allow a fresh authorized G2A ranking")
    refresh.add_argument("--force-live", action="store_true")
    refresh.add_argument("--max-pages", type=int, choices=range(1, 1001), default=150, metavar="1..1000")
    commands.add_parser("current")
    commands.add_parser("changes")
    history = commands.add_parser("history")
    history.add_argument("sku")
    args = parser.parse_args(argv)
    if args.command == "history" and not G2A_ID.fullmatch(args.sku):
        parser.error("history requires a native Market product ID")
    try:
        if args.command == "refresh":
            config = json.loads(args.config.read_text(encoding="utf-8-sig"))
            minimum = configured_minimum(config)
            interval = config.get("request_interval_seconds", .25)
            if type(interval) not in {float, int} or not .25 <= interval <= 60:
                raise ValueError("Set a valid request interval from .25 to 60 seconds")
            if args.force_live and not args.live:
                parser.error("--force-live requires --live")
            def unavailable(_):
                raise ValueError("No reusable ranking. Run the offline fixture scan to collect observations.")

            with run_lock(args.state_dir), closing(Catalog(args.state_dir, writable=True)) as catalog:
                reader = fetch
                if reader is None:
                    reader = (lambda n: fetch_ranking(n, interval, args.max_pages)) if args.live else unavailable
                data = catalog.refresh(minimum, reader, v.now, force=args.force_live)
        else:
            with closing(Catalog(args.state_dir)) as catalog:
                if args.command == "history":
                    data = catalog.history(args.sku)
                else:
                    data = catalog.current() if args.command == "current" else catalog.changes()
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("Reference catalog storage or configuration is unavailable", file=sys.stderr)
        return 2
    print(json.dumps(data, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
