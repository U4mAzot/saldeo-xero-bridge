"""Persistent sync state in SQLite: what was synced, what failed and how often.

This is what makes runs resumable and idempotent:
- every document is committed on its own, so a crash loses at most the one in flight;
- failed documents are kept (dead-letter) and retried by later runs up to max_attempts;
- a document edited in Saldeo after it reached Xero is flagged instead of silently duplicated.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    doc_key          TEXT PRIMARY KEY,
    company_id       TEXT NOT NULL,
    number           TEXT NOT NULL,
    xero_type        TEXT NOT NULL,
    fingerprint      TEXT NOT NULL,
    status           TEXT NOT NULL,
    xero_id          TEXT,
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    attachment_done  INTEGER NOT NULL DEFAULT 0,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);
"""


class Status(StrEnum):
    SYNCED = "synced"  # created in Xero
    FAILED = "failed"  # will be retried by the next run
    NEEDS_ATTENTION = "needs_attention"  # validation problem or retries exhausted - a human must look
    CHANGED_AFTER_SYNC = "changed_after_sync"  # edited in Saldeo after it was created in Xero


@dataclass(frozen=True)
class Record:
    doc_key: str
    company_id: str
    number: str
    xero_type: str
    fingerprint: str
    status: Status
    xero_id: str | None
    attempts: int
    last_error: str | None
    attachment_done: bool
    updated_at: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class StateStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        # WAL keeps the database consistent if the process is killed mid-write.
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._conn:
            yield self._conn

    def get(self, doc_key: str) -> Record | None:
        row = self._conn.execute("SELECT * FROM documents WHERE doc_key = ?", (doc_key,)).fetchone()
        return _to_record(row) if row else None

    def mark_synced(
        self, doc_key: str, company_id: str, number: str, xero_type: str, fingerprint: str, xero_id: str
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO documents (doc_key, company_id, number, xero_type, fingerprint, status, xero_id,
                                       attempts, last_error, attachment_done, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, 0, ?)
                ON CONFLICT(doc_key) DO UPDATE SET
                    fingerprint = excluded.fingerprint, status = excluded.status, xero_id = excluded.xero_id,
                    xero_type = excluded.xero_type, last_error = NULL, updated_at = excluded.updated_at
                """,
                (doc_key, company_id, number, xero_type, fingerprint, Status.SYNCED, xero_id, _now()),
            )

    def mark_attachment_done(self, doc_key: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE documents SET attachment_done = 1, updated_at = ? WHERE doc_key = ?",
                (_now(), doc_key),
            )

    def mark_failed(
        self,
        doc_key: str,
        company_id: str,
        number: str,
        xero_type: str,
        fingerprint: str,
        error: str,
        max_attempts: int,
        permanent: bool = False,
    ) -> Status:
        """Record a failure. Returns the resulting status (FAILED or NEEDS_ATTENTION)."""
        existing = self.get(doc_key)
        attempts = (existing.attempts if existing else 0) + 1
        status = Status.NEEDS_ATTENTION if permanent or attempts >= max_attempts else Status.FAILED
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO documents (doc_key, company_id, number, xero_type, fingerprint, status, xero_id,
                                       attempts, last_error, attachment_done, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, 0, ?)
                ON CONFLICT(doc_key) DO UPDATE SET
                    fingerprint = excluded.fingerprint, status = excluded.status, attempts = excluded.attempts,
                    last_error = excluded.last_error, updated_at = excluded.updated_at
                """,
                (doc_key, company_id, number, xero_type, fingerprint, status, attempts, error[:2000], _now()),
            )
        return status

    def mark_changed_after_sync(self, doc_key: str, new_fingerprint: str) -> None:
        with self._tx() as conn:
            conn.execute(
                """UPDATE documents SET status = ?, last_error = ?, updated_at = ? WHERE doc_key = ?""",
                (
                    Status.CHANGED_AFTER_SYNC,
                    f"Edited in Saldeo after sync (new fingerprint {new_fingerprint[:12]}). Review it in Xero.",
                    _now(),
                    doc_key,
                ),
            )

    def reset(self, doc_key: str) -> bool:
        """Let a parked document be retried (after fixing the config or the data)."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE documents SET status = ?, attempts = 0, updated_at = ? WHERE doc_key = ? AND status != ?",
                (Status.FAILED, _now(), doc_key, Status.SYNCED),
            )
        return cur.rowcount > 0

    def by_status(self, *statuses: Status) -> list[Record]:
        # A static query with the statuses passed as one JSON parameter: no SQL is built from strings.
        rows = self._conn.execute(
            "SELECT * FROM documents WHERE status IN (SELECT value FROM json_each(?)) ORDER BY updated_at",
            (json.dumps([s.value for s in statuses]),),
        ).fetchall()
        return [_to_record(r) for r in rows]

    def pending_attachments(self) -> list[Record]:
        rows = self._conn.execute(
            "SELECT * FROM documents WHERE status = ? AND attachment_done = 0", (Status.SYNCED,)
        ).fetchall()
        return [_to_record(r) for r in rows]

    def counts(self) -> dict[str, int]:
        rows = self._conn.execute("SELECT status, COUNT(*) AS n FROM documents GROUP BY status").fetchall()
        return {row["status"]: row["n"] for row in rows}


def _to_record(row: sqlite3.Row) -> Record:
    return Record(
        doc_key=row["doc_key"],
        company_id=row["company_id"],
        number=row["number"],
        xero_type=row["xero_type"],
        fingerprint=row["fingerprint"],
        status=Status(row["status"]),
        xero_id=row["xero_id"],
        attempts=row["attempts"],
        last_error=row["last_error"],
        attachment_done=bool(row["attachment_done"]),
        updated_at=row["updated_at"],
    )
