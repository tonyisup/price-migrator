"""SQLite record of connections, migrations, plan/review rows, the audit log and reports.

The database is a record, not the truth: Stripe is re-checked before every write, and nothing
here ever decides on its own that a subscription should be written.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import platformdirs

from .core.formatting import now_iso

APP_NAME = "PriceMigrate"

# Migration states (SPEC §7): draft -> previewing -> previewed -> running -> stopped | finished -> verified
STATES = ("draft", "previewing", "previewed", "running", "stopped", "finished", "verified")
RUNNABLE = ("previewed", "stopped", "finished", "verified")
VERIFIABLE = ("stopped", "finished", "verified")

# Forward-only schema migrations; PRAGMA user_version is the number applied.
SCHEMA = [
    """
    CREATE TABLE connections (
        id                INTEGER PRIMARY KEY,
        label             TEXT NOT NULL,
        stripe_account_id TEXT,
        account_name      TEXT,
        livemode          INTEGER NOT NULL,
        keychain_account  TEXT NOT NULL,
        created_at        TEXT NOT NULL
    );
    CREATE TABLE migrations (
        id             INTEGER PRIMARY KEY,
        connection_id  INTEGER NOT NULL REFERENCES connections(id),
        new_price      TEXT NOT NULL,   -- JSON price snapshot
        current_prices TEXT NOT NULL,   -- JSON list of price snapshots
        statuses       TEXT NOT NULL,   -- JSON list
        state          TEXT NOT NULL DEFAULT 'draft',
        preview_counts TEXT,            -- JSON
        warnings       TEXT,            -- JSON list
        previewed_at   TEXT,
        error          TEXT,            -- last job error, plain language
        created_at     TEXT NOT NULL,
        updated_at     TEXT NOT NULL
    );
    CREATE TABLE plan_rows (
        migration_id         INTEGER NOT NULL REFERENCES migrations(id),
        position             INTEGER NOT NULL,
        subscription_id      TEXT NOT NULL,
        customer_id          TEXT,
        customer_name        TEXT,
        customer_email       TEXT,
        status               TEXT,
        item_id              TEXT NOT NULL,
        old_price_id         TEXT NOT NULL,
        quantity             INTEGER,
        old_amount           INTEGER,
        new_amount           INTEGER,
        currency             TEXT,
        next_renewal         TEXT,
        cancel_at_period_end INTEGER,
        outcome              TEXT,       -- display and resume ordering only
        outcome_detail       TEXT,
        updated_at           TEXT,
        PRIMARY KEY (migration_id, subscription_id)
    );
    CREATE TABLE review_rows (
        migration_id    INTEGER NOT NULL REFERENCES migrations(id),
        subscription_id TEXT NOT NULL,
        customer_id     TEXT,
        customer_name   TEXT,
        customer_email  TEXT,
        status          TEXT,
        reason_code     TEXT NOT NULL,
        reason_text     TEXT NOT NULL,
        detail          TEXT,
        PRIMARY KEY (migration_id, subscription_id)
    );
    CREATE TABLE events (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        migration_id    INTEGER NOT NULL REFERENCES migrations(id),
        run_id          TEXT,
        ts              TEXT NOT NULL,
        subscription_id TEXT,
        kind            TEXT NOT NULL,   -- preview | run_start | row | run_end | verify
        result          TEXT,
        detail          TEXT             -- JSON
    );
    CREATE INDEX events_by_migration ON events(migration_id, id);
    CREATE TRIGGER events_no_update BEFORE UPDATE ON events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
    CREATE TRIGGER events_no_delete BEFORE DELETE ON events
        BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
    CREATE TABLE reports (
        migration_id INTEGER PRIMARY KEY REFERENCES migrations(id),
        generated_at TEXT NOT NULL,
        counts       TEXT NOT NULL,      -- JSON
        details      TEXT NOT NULL       -- JSON
    );
    """,
]

PLAN_FIELDS = ("subscription_id", "customer_id", "customer_name", "customer_email", "status", "item_id",
               "old_price_id", "quantity", "old_amount", "new_amount", "currency", "next_renewal",
               "cancel_at_period_end")
REVIEW_FIELDS = ("subscription_id", "customer_id", "customer_name", "customer_email", "status",
                 "reason_code", "reason_text", "detail")


class StateError(Exception):
    """The migration is not in a state that allows this. The message is shown to the user."""


def data_dir() -> Path:
    """~/Library/Application Support/PriceMigrate on a Mac, created with mode 0700.
    PRICEMIGRATE_DATA_DIR overrides it (development and the sandbox acceptance run)."""
    override = os.environ.get("PRICEMIGRATE_DATA_DIR")
    d = Path(override) if override else Path(platformdirs.user_data_dir(APP_NAME, appauthor=False))
    d.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":  # On Windows inherit the private LocalAppData directory ACL.
        os.chmod(d, 0o700)
    return d


def default_db_path() -> Path:
    return data_dir() / "pricemigrate.db"


def _loads(v: str | None) -> Any:
    return json.loads(v) if v else None


class Store:
    """One connection shared by the web handlers and the worker thread, serialised by a lock.
    Every public method is its own committed transaction."""

    def __init__(self, path: str | os.PathLike):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            # Create the file 0600 before SQLite opens it (it holds customer names and emails).
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        if os.name != "nt":
            os.chmod(path, 0o600)
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._migrate_schema()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _migrate_schema(self) -> None:
        with self._lock:
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            for n, script in enumerate(SCHEMA[version:], start=version + 1):
                self._db.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")

    @property
    def schema_version(self) -> int:
        return self._query("PRAGMA user_version")[0][0]

    # ------------------------------------------------------------------ connections

    def demo_connection(self) -> int:
        """Reserve one internal connection. No key or user-supplied label selects demo mode."""
        with self.tx() as db:
            row = db.execute("SELECT id FROM connections WHERE keychain_account = 'demo'").fetchone()
            if row:
                return row[0]
            return db.execute(
                "INSERT INTO connections (label, livemode, keychain_account, created_at) "
                "VALUES ('Book Club demo', 0, 'demo', ?)", (now_iso(),)).lastrowid

    def add_connection(self, label: str, livemode: bool, keychain_account: str | None = None,
                       stripe_account_id: str | None = None, account_name: str | None = None) -> int:
        """Save a connection (never its key). The Keychain account defaults to the connection id."""
        with self.tx() as db:
            cur = db.execute(
                "INSERT INTO connections (label, stripe_account_id, account_name, livemode, keychain_account,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (label, stripe_account_id, account_name, int(livemode), keychain_account or "", now_iso()))
            cid = cur.lastrowid
            if keychain_account is None:
                db.execute("UPDATE connections SET keychain_account = ? WHERE id = ?", (str(cid), cid))
            return cid

    def update_connection(self, connection_id: int, **fields: Any) -> None:
        allowed = {"label", "stripe_account_id", "account_name"}
        if not fields or not set(fields) <= allowed:
            raise ValueError(f"Can only update {sorted(allowed)}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.tx() as db:
            db.execute(f"UPDATE connections SET {cols} WHERE id = ?", (*fields.values(), connection_id))

    def find_connection(self, stripe_account_id: str, livemode: bool) -> dict | None:
        rows = self._query("SELECT * FROM connections WHERE stripe_account_id = ? AND livemode = ? ORDER BY id",
                           (stripe_account_id, int(livemode)))
        return self._connection(rows[0]) if rows else None

    def connection_in_use(self, connection_id: int) -> bool:
        return bool(self._query("SELECT 1 FROM migrations WHERE connection_id = ? LIMIT 1", (connection_id,)))

    def delete_connection(self, connection_id: int) -> None:
        """Remove a connection with no migrations (history keeps the ones that have some)."""
        with self.tx() as db:
            if db.execute("SELECT 1 FROM migrations WHERE connection_id = ? LIMIT 1", (connection_id,)).fetchone():
                raise StateError("This account has price changes in the history, so it can't be removed. "
                                 "You can replace its key instead.")
            db.execute("DELETE FROM connections WHERE id = ?", (connection_id,))

    def get_connection(self, connection_id: int) -> dict | None:
        rows = self._query("SELECT * FROM connections WHERE id = ?", (connection_id,))
        return self._connection(rows[0]) if rows else None

    def list_connections(self) -> list[dict]:
        return [self._connection(r) for r in self._query("SELECT * FROM connections ORDER BY id")]

    @staticmethod
    def _connection(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["livemode"] = bool(d["livemode"])
        d["demo"] = d["keychain_account"] == "demo"
        return d

    # ------------------------------------------------------------------ migrations

    def create_migration(self, connection_id: int, new_price: dict, current_prices: list[dict],
                         statuses: list[str]) -> int:
        ts = now_iso()
        with self.tx() as db:
            cur = db.execute(
                "INSERT INTO migrations (connection_id, new_price, current_prices, statuses, state, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, 'draft', ?, ?)",
                (connection_id, json.dumps(new_price), json.dumps(current_prices), json.dumps(sorted(statuses)),
                 ts, ts))
            return cur.lastrowid

    def get_migration(self, migration_id: int) -> dict | None:
        rows = self._query("SELECT * FROM migrations WHERE id = ?", (migration_id,))
        return self._migration(rows[0]) if rows else None

    def list_migrations(self) -> list[dict]:
        rows = self._query("SELECT * FROM migrations ORDER BY id DESC")
        return [self._migration(r) for r in rows]

    @staticmethod
    def _migration(r: sqlite3.Row) -> dict:
        d = dict(r)
        for k in ("new_price", "current_prices", "statuses", "preview_counts", "warnings"):
            d[k] = _loads(d[k])
        return d

    def set_statuses(self, migration_id: int, statuses: list[str]) -> None:
        """Change the selected statuses (the trial checkbox) before the first run."""
        with self.tx() as db:
            self._require_no_run(db, migration_id)
            db.execute("UPDATE migrations SET statuses = ?, updated_at = ? WHERE id = ?",
                       (json.dumps(sorted(statuses)), now_iso(), migration_id))

    def transition(self, migration_id: int, to: str, allowed_from: tuple[str, ...],
                   error: str | None = None) -> str:
        """Move to state `to` if the current state is in `allowed_from`; returns the old state."""
        assert to in STATES
        with self.tx() as db:
            row = db.execute("SELECT state FROM migrations WHERE id = ?", (migration_id,)).fetchone()
            if row is None:
                raise StateError("That migration doesn't exist.")
            if row["state"] not in allowed_from:
                raise StateError(f"This migration is {row['state']}; it can't be {to} now.")
            db.execute("UPDATE migrations SET state = ?, error = ?, updated_at = ? WHERE id = ?",
                       (to, error, now_iso(), migration_id))
            return row["state"]

    def set_error(self, migration_id: int, error: str | None) -> None:
        with self.tx() as db:
            db.execute("UPDATE migrations SET error = ?, updated_at = ? WHERE id = ?",
                       (error, now_iso(), migration_id))

    def has_run(self, migration_id: int) -> bool:
        return bool(self._query("SELECT 1 FROM events WHERE migration_id = ? AND kind = 'run_start' LIMIT 1",
                                (migration_id,)))

    @staticmethod
    def _require_no_run(db: sqlite3.Connection, migration_id: int) -> None:
        if db.execute("SELECT 1 FROM events WHERE migration_id = ? AND kind = 'run_start' LIMIT 1",
                      (migration_id,)).fetchone():
            raise StateError("This migration has already started running, so its preview can't change. "
                             "Start a new migration instead.")

    def save_preview(self, migration_id: int, result) -> None:
        """Replace the plan and review rows with a finished preview (core.planner.PlanResult),
        and move to `previewed`. Refused once a run has started."""
        pre = result.preflight
        ts = now_iso()
        with self.tx() as db:
            self._require_no_run(db, migration_id)
            db.execute("DELETE FROM plan_rows WHERE migration_id = ?", (migration_id,))
            db.execute("DELETE FROM review_rows WHERE migration_id = ?", (migration_id,))
            db.executemany(
                f"INSERT INTO plan_rows (migration_id, position, {', '.join(PLAN_FIELDS)}, updated_at)"
                f" VALUES (?, ?, {', '.join('?' * len(PLAN_FIELDS))}, ?)",
                [(migration_id, n, *(_sql(row[f]) for f in PLAN_FIELDS), ts) for n, row in enumerate(result.plan)])
            db.executemany(
                f"INSERT INTO review_rows (migration_id, {', '.join(REVIEW_FIELDS)})"
                f" VALUES (?, {', '.join('?' * len(REVIEW_FIELDS))})",
                [(migration_id, *(row[f] for f in REVIEW_FIELDS)) for row in result.review])
            db.execute(
                "UPDATE migrations SET new_price = ?, current_prices = ?, statuses = ?, preview_counts = ?,"
                " warnings = ?, previewed_at = ?, state = 'previewed', error = NULL, updated_at = ? WHERE id = ?",
                (json.dumps(pre.new), json.dumps(pre.current), json.dumps(result.statuses),
                 json.dumps(result.counts), json.dumps(pre.warnings), ts, ts, migration_id))
            self._event(db, migration_id, None, "preview", detail=result.counts)

    # ------------------------------------------------------------------ rows

    def plan_rows(self, migration_id: int, not_updated_only: bool = False) -> list[dict]:
        sql = "SELECT * FROM plan_rows WHERE migration_id = ?"
        if not_updated_only:
            sql += " AND (outcome IS NULL OR outcome != 'updated')"
        rows = [dict(r) for r in self._query(sql + " ORDER BY position", (migration_id,))]
        for r in rows:
            r["cancel_at_period_end"] = bool(r["cancel_at_period_end"])
        return rows

    def review_rows(self, migration_id: int) -> list[dict]:
        return [dict(r) for r in self._query(
            "SELECT * FROM review_rows WHERE migration_id = ? ORDER BY reason_code, subscription_id",
            (migration_id,))]

    def outcome_counts(self, migration_id: int) -> dict:
        rows = self._query("SELECT COALESCE(outcome, 'pending') AS o, COUNT(*) AS n FROM plan_rows"
                           " WHERE migration_id = ? GROUP BY o", (migration_id,))
        return {r["o"]: r["n"] for r in rows}

    # ------------------------------------------------------------------ audit log

    def append_event(self, migration_id: int, run_id: str | None, kind: str, subscription_id: str | None = None,
                     result: str | None = None, detail: dict | None = None) -> int:
        with self.tx() as db:
            return self._event(db, migration_id, run_id, kind, subscription_id, result, detail)

    @staticmethod
    def _event(db: sqlite3.Connection, migration_id: int, run_id: str | None, kind: str,
               subscription_id: str | None = None, result: str | None = None, detail: dict | None = None) -> int:
        cur = db.execute(
            "INSERT INTO events (migration_id, run_id, ts, subscription_id, kind, result, detail)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (migration_id, run_id, now_iso(), subscription_id, kind, result,
             json.dumps(detail) if detail is not None else None))
        return cur.lastrowid

    def record_row(self, migration_id: int, run_id: str, event: dict) -> None:
        """One executor event: the audit entry and the row's displayed outcome, in one commit."""
        sid = event["subscription_id"]
        detail = {k: v for k, v in event.items() if k not in ("subscription_id", "result")}
        with self.tx() as db:
            self._event(db, migration_id, run_id, "row", sid, event["result"], detail)
            db.execute("UPDATE plan_rows SET outcome = ?, outcome_detail = ?, updated_at = ?"
                       " WHERE migration_id = ? AND subscription_id = ?",
                       (event["result"], event.get("detail"), now_iso(), migration_id, sid))

    def events(self, migration_id: int, kind: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM events WHERE migration_id = ?", [migration_id]
        if kind:
            sql += " AND kind = ?"
            args.append(kind)
        rows = [dict(r) for r in self._query(sql + " ORDER BY id", tuple(args))]
        for r in rows:
            r["detail"] = _loads(r["detail"])
        return rows

    def runs(self, migration_id: int) -> list[dict]:
        """One entry per run: its start event's detail, plus its end (None if it never ended)."""
        out: dict[str, dict] = {}
        for e in self.events(migration_id):
            if e["kind"] == "run_start":
                out[e["run_id"]] = {"run_id": e["run_id"], "started_at": e["ts"], **(e["detail"] or {}), "end": None}
            elif e["kind"] == "run_end" and e["run_id"] in out:
                out[e["run_id"]]["end"] = dict(e["detail"] or {}, ts=e["ts"])
        return list(out.values())

    # ------------------------------------------------------------------ reports

    def save_report(self, migration_id: int, report: dict) -> None:
        details = {k: v for k, v in report.items() if k not in ("counts", "generated_at")}
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO reports (migration_id, generated_at, counts, details)"
                       " VALUES (?, ?, ?, ?)",
                       (migration_id, report["generated_at"], json.dumps(report["counts"]), json.dumps(details)))
            self._event(db, migration_id, None, "verify", detail=report["counts"])

    def report_counts(self, migration_id: int) -> dict | None:
        """Only the counts of the last check (the home page lists them for every migration)."""
        rows = self._query("SELECT counts FROM reports WHERE migration_id = ?", (migration_id,))
        return json.loads(rows[0]["counts"]) if rows else None

    def get_report(self, migration_id: int) -> dict | None:
        rows = self._query("SELECT * FROM reports WHERE migration_id = ?", (migration_id,))
        if not rows:
            return None
        r = rows[0]
        return {"generated_at": r["generated_at"], "counts": json.loads(r["counts"]), **json.loads(r["details"])}

    # ------------------------------------------------------------------ startup

    def recover(self) -> list[int]:
        """After a crash or power loss: a migration left `running` becomes `stopped` (with a run_end
        event for the interrupted run), and one left `previewing` goes back to where it was."""
        recovered = []
        with self.tx() as db:
            for m in db.execute("SELECT id, state, previewed_at FROM migrations"
                                " WHERE state IN ('running', 'previewing')").fetchall():
                recovered.append(m["id"])
                if m["state"] == "running":
                    to = "stopped"
                    open_runs = db.execute(
                        "SELECT s.run_id FROM events s WHERE s.migration_id = ? AND s.kind = 'run_start'"
                        " AND NOT EXISTS (SELECT 1 FROM events e WHERE e.migration_id = s.migration_id"
                        " AND e.run_id = s.run_id AND e.kind = 'run_end')", (m["id"],)).fetchall()
                    for r in open_runs:
                        self._event(db, m["id"], r["run_id"], "run_end", detail={"interrupted": True})
                else:
                    to = "previewed" if m["previewed_at"] else "draft"
                db.execute("UPDATE migrations SET state = ?, error = ?, updated_at = ? WHERE id = ?",
                           (to, "The app stopped unexpectedly while this was running. It is safe to resume.",
                            now_iso(), m["id"]))
        return recovered


def _sql(v: Any) -> Any:
    return int(v) if isinstance(v, bool) else v
