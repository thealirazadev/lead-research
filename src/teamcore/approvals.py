"""Human approval as a gate in code, not a convention.

A side effect (sending an email, submitting an application, deploying) goes through
``ApprovalStore.consume(request_id, payload)``. It succeeds only when a person approved that exact
payload and nobody has used the approval yet. Editing the payload after approval changes its hash
and voids the approval; consuming is a single conditional UPDATE, so two workers cannot both send.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalError(Exception):
    """Base class for approval failures."""


class NotApproved(ApprovalError):
    """The request is missing, pending, rejected, already used, or for a different payload."""


class AlreadyDecided(ApprovalError):
    """A decision was already recorded; decisions are final."""


def payload_hash(payload: Any) -> str:
    """A stable hash of a JSON-compatible payload or pydantic model."""
    if isinstance(payload, BaseModel):
        payload = payload.model_dump(mode="json")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class ApprovalRequest:
    id: str
    kind: str
    subject: str
    payload: dict[str, Any]
    payload_hash: str
    status: ApprovalStatus
    created_at: str
    decided_at: str | None
    decided_by: str | None
    note: str | None
    consumed_at: str | None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    payload TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    note TEXT,
    consumed_at TEXT
);
CREATE INDEX IF NOT EXISTS approvals_status ON approvals(kind, status);
"""


class ApprovalStore:
    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ApprovalStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:  # pragma: no cover - only on a failing UPDATE
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def request(
        self, kind: str, subject: str, payload: BaseModel | dict[str, Any]
    ) -> ApprovalRequest:
        data = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
        request_id = uuid.uuid4().hex
        self._conn.execute(
            "INSERT INTO approvals (id, kind, subject, payload, payload_hash, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                request_id,
                kind,
                subject,
                json.dumps(data, sort_keys=True, default=str),
                payload_hash(data),
                ApprovalStatus.PENDING,
                _now(),
            ),
        )
        return self.get(request_id)

    def get(self, request_id: str) -> ApprovalRequest:
        row = self._conn.execute("SELECT * FROM approvals WHERE id = ?", (request_id,)).fetchone()
        if row is None:
            raise NotApproved(f"no approval request {request_id}")
        return _row(row)

    def list_requests(
        self, kind: str | None = None, status: ApprovalStatus | None = None
    ) -> list[ApprovalRequest]:
        query = "SELECT * FROM approvals WHERE 1=1"
        params: list[str] = []
        if kind is not None:
            query += " AND kind = ?"
            params.append(kind)
        if status is not None:
            query += " AND status = ?"
            params.append(status)
        rows = self._conn.execute(query + " ORDER BY created_at", params).fetchall()
        return [_row(r) for r in rows]

    def decide(
        self, request_id: str, *, approved: bool, by: str, note: str | None = None
    ) -> ApprovalRequest:
        if not by.strip():
            raise ValueError("a decision needs the reviewer's name")
        status = ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED
        with self._tx() as conn:
            updated = conn.execute(
                "UPDATE approvals SET status = ?, decided_at = ?, decided_by = ?, note = ?"
                " WHERE id = ? AND status = ?",
                (status, _now(), by, note, request_id, ApprovalStatus.PENDING),
            ).rowcount
        if updated == 0:
            current = self.get(request_id)  # raises NotApproved when missing
            raise AlreadyDecided(f"{request_id} is already {current.status}")
        return self.get(request_id)

    def consume(self, request_id: str, payload: BaseModel | dict[str, Any]) -> ApprovalRequest:
        """Use an approval once, for exactly the payload that was approved."""
        expected = payload_hash(payload)
        with self._tx() as conn:
            updated = conn.execute(
                "UPDATE approvals SET consumed_at = ? WHERE id = ? AND status = ?"
                " AND payload_hash = ? AND consumed_at IS NULL",
                (_now(), request_id, ApprovalStatus.APPROVED, expected),
            ).rowcount
        if updated == 1:
            return self.get(request_id)
        current = self.get(request_id)
        if current.status is not ApprovalStatus.APPROVED:
            raise NotApproved(f"{request_id} is {current.status}, not approved")
        if current.consumed_at is not None:
            raise NotApproved(f"{request_id} was already used at {current.consumed_at}")
        raise NotApproved(f"{request_id} was approved for a different payload")


def _row(row: sqlite3.Row) -> ApprovalRequest:
    return ApprovalRequest(
        id=row["id"],
        kind=row["kind"],
        subject=row["subject"],
        payload=json.loads(row["payload"]),
        payload_hash=row["payload_hash"],
        status=ApprovalStatus(row["status"]),
        created_at=row["created_at"],
        decided_at=row["decided_at"],
        decided_by=row["decided_by"],
        note=row["note"],
        consumed_at=row["consumed_at"],
    )
