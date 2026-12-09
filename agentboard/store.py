"""SQLite persistence for the task board.

The task board is the only writer.  It uses one connection and serializes all
access with a process-wide lock in :class:`agentboard.board.TaskBoard`, so
``check_same_thread=False`` does not introduce concurrent writes here.

Transactions use ``BEGIN IMMEDIATE`` so that reading the task row, deciding
whether the request is allowed, and writing the new state happen in one write
transaction.  The transaction helper commits a deliberate ``BoardError`` so
that rejection audit events survive, but rolls back on ``INTERNAL`` errors and
unexpected exceptions.  This is safe because every board operation performs its
state writes only after all checks have passed; a rejected request leaves no
partial state to roll back.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .errors import BoardError, ErrorCode

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id        TEXT PRIMARY KEY,
    total          INTEGER NOT NULL CHECK (total > 0),
    state          TEXT NOT NULL CHECK (state IN ('PENDING', 'RUNNING', 'DONE')),
    epoch          INTEGER NOT NULL DEFAULT 0 CHECK (epoch >= 0),
    owner          TEXT,
    lease_until_ms INTEGER,
    lease_ttl_ms   INTEGER,
    last_done      INTEGER NOT NULL DEFAULT 0 CHECK (last_done >= 0),
    final_result   TEXT,
    created_at_ms  INTEGER NOT NULL,
    updated_at_ms  INTEGER NOT NULL,
    CHECK (last_done <= total)
);

CREATE TABLE IF NOT EXISTS checkpoints (
    task_id       TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL CHECK (seq > 0),
    payload       TEXT NOT NULL,
    checksum      TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    PRIMARY KEY (task_id, seq)
);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id  TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    type     TEXT NOT NULL,
    epoch    INTEGER,
    payload  TEXT NOT NULL,
    ts_ms    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, event_id);
"""


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self.path,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")

        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"database schema version {version} is newer than supported "
                f"version {SCHEMA_VERSION}"
            )
        self._conn.executescript(SCHEMA)
        self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        self._closed = False

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run one board operation in a write transaction."""

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BoardError as exc:
            if exc.code is ErrorCode.INTERNAL:
                self._conn.execute("ROLLBACK")
            else:
                # The request was rejected before any state change.  Committing
                # keeps the rejection event written for the audit log.
                self._conn.execute("COMMIT")
            raise
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._conn.close()
