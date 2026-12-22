"""Human approval as a gate in code, not a convention.

A side effect (sending an email, submitting an application, deploying) goes through
``ApprovalStore.consume(request_id, payload)``. It succeeds only when a person approved that exact
payload and nobody has used the approval yet. Editing the payload after approval changes its hash
and voids the approval; consuming is a single conditional UPDATE, so two workers cannot both act.

Works on SQLite and Postgres (see ``teamcore.db``).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from sqlalchemy import Column, Engine, Index, MetaData, String, Table, Text, select, update
from sqlalchemy.engine import RowMapping

from .db import coerce_engine
from .schema import CORE, ensure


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


metadata = MetaData()
approvals = Table(
    "approvals",
    metadata,
    Column("id", String(32), primary_key=True),
    Column("kind", String(64), nullable=False),
    Column("subject", Text, nullable=False),
    Column("payload", Text, nullable=False),
    Column("payload_hash", String(64), nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at", String(40), nullable=False),
    Column("decided_at", String(40)),
    Column("decided_by", String(200)),
    Column("note", Text),
    Column("consumed_at", String(40)),
    Index("approvals_kind_status", "kind", "status", "created_at"),
)


class ApprovalStore:
    def __init__(self, database: Engine | str | Path | None = None) -> None:
        self.engine, self._owned = coerce_engine(database)
        ensure(self.engine, CORE)

    def close(self) -> None:
        if self._owned:
            self.engine.dispose()

    def __enter__(self) -> ApprovalStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def request(
        self, kind: str, subject: str, payload: BaseModel | dict[str, Any]
    ) -> ApprovalRequest:
        data = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
        request_id = uuid.uuid4().hex
        with self.engine.begin() as conn:
            conn.execute(
                approvals.insert().values(
                    id=request_id,
                    kind=kind,
                    subject=subject,
                    payload=json.dumps(data, sort_keys=True, default=str),
                    payload_hash=payload_hash(data),
                    status=ApprovalStatus.PENDING.value,
                    created_at=_now(),
                )
            )
        return self.get(request_id)

    def get(self, request_id: str) -> ApprovalRequest:
        with self.engine.connect() as conn:
            row = conn.execute(select(approvals).where(approvals.c.id == request_id)).mappings()
            found = row.first()
        if found is None:
            raise NotApproved(f"no approval request {request_id}")
        return _row(found)

    def list_requests(
        self,
        kind: str | None = None,
        status: ApprovalStatus | None = None,
        *,
        unused: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[ApprovalRequest]:
        """Oldest first. ``limit``/``offset`` page through long queues."""
        query = select(approvals).order_by(approvals.c.created_at, approvals.c.id)
        if kind is not None:
            query = query.where(approvals.c.kind == kind)
        if status is not None:
            query = query.where(approvals.c.status == status.value)
        if unused:
            query = query.where(approvals.c.consumed_at.is_(None))
        if limit is not None:
            query = query.limit(limit)
        if offset:
            query = query.offset(offset)
        with self.engine.connect() as conn:
            return [_row(r) for r in conn.execute(query).mappings()]

    def decide(
        self, request_id: str, *, approved: bool, by: str, note: str | None = None
    ) -> ApprovalRequest:
        if not by.strip():
            raise ValueError("a decision needs the reviewer's name")
        status = ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED
        with self.engine.begin() as conn:
            updated = conn.execute(
                update(approvals)
                .where(approvals.c.id == request_id)
                .where(approvals.c.status == ApprovalStatus.PENDING.value)
                .values(status=status.value, decided_at=_now(), decided_by=by.strip(), note=note)
            ).rowcount
        if updated == 0:
            current = self.get(request_id)  # raises NotApproved when missing
            raise AlreadyDecided(f"{request_id} is already {current.status}")
        return self.get(request_id)

    def consume(self, request_id: str, payload: BaseModel | dict[str, Any]) -> ApprovalRequest:
        """Use an approval once, for exactly the payload that was approved."""
        expected = payload_hash(payload)
        with self.engine.begin() as conn:
            updated = conn.execute(
                update(approvals)
                .where(approvals.c.id == request_id)
                .where(approvals.c.status == ApprovalStatus.APPROVED.value)
                .where(approvals.c.payload_hash == expected)
                .where(approvals.c.consumed_at.is_(None))
                .values(consumed_at=_now())
            ).rowcount
        if updated == 1:
            return self.get(request_id)
        current = self.get(request_id)
        if current.status is not ApprovalStatus.APPROVED:
            raise NotApproved(f"{request_id} is {current.status}, not approved")
        if current.consumed_at is not None:
            raise NotApproved(f"{request_id} was already used at {current.consumed_at}")
        raise NotApproved(f"{request_id} was approved for a different payload")


def _row(row: RowMapping) -> ApprovalRequest:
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
