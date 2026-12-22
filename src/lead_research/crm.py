"""Lead history: leads, scores, every message sent, and the suppression list.

The CRM is the record a sales person trusts, so it stores what was actually sent (after the
approval gate), not drafts, with each message's ``Message-ID`` so replies and bounces can be
matched back to the lead. SQLAlchemy Core, so it runs on SQLite (one host) or Postgres. HubSpot
ids are kept alongside, so syncing to HubSpot is idempotent.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Column,
    Engine,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    case,
    func,
    select,
    update,
)
from sqlalchemy.dialects import postgresql, sqlite

from teamcore import coerce_engine
from teamcore.schema import ensure

from .models import Email, LeadStatus, Scored
from .schema import LEADS

metadata = MetaData()
leads = Table(
    "leads",
    metadata,
    Column("domain", String(253), primary_key=True),
    Column("name", Text, nullable=False),
    Column("status", String(16), nullable=False),
    Column("score", Integer),
    Column("contact_email", String(320)),
    Column("profile", Text, nullable=False),
    Column("updated_at", String(40), nullable=False),
    Column("hubspot_company_id", String(32)),
    Column("hubspot_contact_id", String(32)),
    Column("hubspot_status", String(16)),
)
messages = Table(
    "messages",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("domain", String(253), nullable=False, index=True),
    Column("approval_id", String(32), nullable=False, unique=True),
    Column("message_id", String(255), nullable=False, unique=True),
    Column("recipient", String(320), nullable=False),
    Column("subject", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("step", Integer, nullable=False),
    Column("sent_at", String(40), nullable=False),
    Column("hubspot_note_id", String(32)),
)
suppressions = Table(
    "suppressions",
    metadata,
    Column("email", String(320), primary_key=True),
    Column("reason", Text, nullable=False),
    Column("created_at", String(40), nullable=False),
)

_LOCKED = (LeadStatus.CONTACTED, LeadStatus.REPLIED, LeadStatus.UNSUBSCRIBED, LeadStatus.BOUNCED)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class CRM:
    def __init__(self, database: Engine | str | Path | None = None) -> None:
        self.engine, self._owned = coerce_engine(database)
        ensure(self.engine, LEADS)

    def close(self) -> None:
        if self._owned:
            self.engine.dispose()

    def _insert(self, table: Table) -> Any:
        return (postgresql if self.engine.dialect.name == "postgresql" else sqlite).insert(table)

    def known(self, domain: str) -> bool:
        with self.engine.connect() as conn:
            return (
                conn.execute(select(leads.c.domain).where(leads.c.domain == domain)).first()
                is not None
            )

    def known_domains(self, domains: list[str]) -> set[str]:
        """Which of ``domains`` are already in the CRM, in one query."""
        if not domains:
            return set()
        with self.engine.connect() as conn:
            rows = conn.execute(select(leads.c.domain).where(leads.c.domain.in_(domains)))
            return {row[0] for row in rows}

    def save_scored(self, scored: Scored) -> None:
        status = LeadStatus.QUALIFIED if scored.qualified else LeadStatus.DISQUALIFIED
        row = {
            "domain": scored.profile.domain,
            "name": scored.profile.name,
            "status": status.value,
            "score": scored.score,
            "contact_email": scored.profile.contact_email,
            "profile": scored.model_dump_json(),
            "updated_at": _now(),
        }
        statement = self._insert(leads).values(**row)
        with self.engine.begin() as conn:
            conn.execute(
                statement.on_conflict_do_update(
                    index_elements=[leads.c.domain],
                    set_={
                        "score": statement.excluded.score,
                        "profile": statement.excluded.profile,
                        "contact_email": statement.excluded.contact_email,
                        "updated_at": statement.excluded.updated_at,
                        # Never move a lead backwards once someone has been contacted.
                        "status": _keep_locked(statement),
                    },
                )
            )

    def status(self, domain: str) -> LeadStatus | None:
        with self.engine.connect() as conn:
            value = conn.execute(select(leads.c.status).where(leads.c.domain == domain)).scalar()
        return LeadStatus(value) if value else None

    def set_status(self, domain: str, status: LeadStatus) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                update(leads)
                .where(leads.c.domain == domain)
                .values(status=status.value, updated_at=_now())
            )

    def record_sent(self, approval_id: str, email: Email, message_id: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                messages.insert().values(
                    domain=email.lead_domain,
                    approval_id=approval_id,
                    message_id=message_id,
                    recipient=email.to,
                    subject=email.subject,
                    body=email.body,
                    step=email.sequence_step,
                    sent_at=_now(),
                )
            )
        if email.sequence_step == 0:
            self.set_status(email.lead_domain, LeadStatus.CONTACTED)

    def first_message(self, domain: str) -> dict[str, Any] | None:
        query = select(messages).where(messages.c.domain == domain, messages.c.step == 0)
        with self.engine.connect() as conn:
            row = conn.execute(query).mappings().first()
        return dict(row) if row else None

    def first_sent_at(self, domain: str) -> datetime | None:
        first = self.first_message(domain)
        return datetime.fromisoformat(first["sent_at"]) if first else None

    def sent_since(self, since: datetime) -> int:
        query = (
            select(func.count())
            .select_from(messages)
            .where(messages.c.sent_at >= since.isoformat(timespec="seconds"))
        )
        with self.engine.connect() as conn:
            return int(conn.execute(query).scalar_one())

    def message_by_id(self, message_id: str) -> dict[str, Any] | None:
        query = select(messages).where(messages.c.message_id == message_id.strip())
        with self.engine.connect() as conn:
            row = conn.execute(query).mappings().first()
        return dict(row) if row else None

    def domain_for_contact(self, email: str) -> str | None:
        address = email.strip().lower()
        with self.engine.connect() as conn:
            found = conn.execute(
                select(messages.c.domain).where(func.lower(messages.c.recipient) == address)
            ).first()
        return found[0] if found else None

    def suppress(self, email: str, reason: str) -> None:
        address = email.strip().lower()
        with self.engine.begin() as conn:
            conn.execute(
                self._insert(suppressions)
                .values(email=address, reason=reason, created_at=_now())
                .on_conflict_do_nothing(index_elements=[suppressions.c.email])
            )
            conn.execute(
                update(leads)
                .where(func.lower(leads.c.contact_email) == address)
                .values(status=LeadStatus.UNSUBSCRIBED.value, updated_at=_now())
            )

    def suppressed(self, email: str) -> bool:
        query = select(suppressions.c.email).where(suppressions.c.email == email.strip().lower())
        with self.engine.connect() as conn:
            return conn.execute(query).first() is not None

    def leads(self, limit: int | None = None, offset: int = 0) -> list[dict[str, Any]]:
        """Best score first; ``limit``/``offset`` page through a large CRM."""
        query = (
            select(leads).order_by(leads.c.score.desc(), leads.c.domain).limit(limit).offset(offset)
        )
        with self.engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [{**dict(r), "profile": json.loads(r["profile"])} for r in rows]

    def history(self, domain: str) -> list[dict[str, Any]]:
        query = select(messages).where(messages.c.domain == domain).order_by(messages.c.id)
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(query).mappings()]

    def hubspot_new(self) -> list[dict[str, Any]]:
        """Leads HubSpot does not have yet."""
        wanted = [s.value for s in (LeadStatus.QUALIFIED, *_LOCKED)]
        query = (
            select(leads)
            .where(leads.c.status.in_(wanted), leads.c.hubspot_company_id.is_(None))
            .order_by(leads.c.domain)
        )
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(query).mappings()]

    def hubspot_changed(self) -> list[dict[str, Any]]:
        """Leads whose status changed since HubSpot last heard."""
        query = (
            select(leads)
            .where(
                leads.c.hubspot_contact_id.is_not(None),
                (leads.c.hubspot_status.is_(None)) | (leads.c.hubspot_status != leads.c.status),
            )
            .order_by(leads.c.domain)
        )
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(query).mappings()]

    def hubspot_emails(self) -> list[dict[str, Any]]:
        """Sent emails not logged in HubSpot yet, for leads HubSpot has."""
        query = (
            select(messages, leads.c.hubspot_company_id, leads.c.hubspot_contact_id)
            .join(leads, leads.c.domain == messages.c.domain)
            .where(messages.c.hubspot_note_id.is_(None), leads.c.hubspot_company_id.is_not(None))
            .order_by(messages.c.id)
        )
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(query).mappings()]

    def lead(self, domain: str) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = conn.execute(select(leads).where(leads.c.domain == domain)).mappings().first()
        return dict(row) if row else None

    def set_hubspot_ids(self, domain: str, company_id: str, contact_id: str | None) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                update(leads)
                .where(leads.c.domain == domain)
                .values(hubspot_company_id=company_id, hubspot_contact_id=contact_id)
            )

    def set_hubspot_status(self, domain: str, status: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                update(leads).where(leads.c.domain == domain).values(hubspot_status=status)
            )

    def set_hubspot_note(self, message_row_id: int, note_id: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                update(messages)
                .where(messages.c.id == message_row_id)
                .values(hubspot_note_id=note_id)
            )

    def export_csv(self) -> str:
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["domain", "name", "status", "score", "contact_email", "explanation"])
        for lead in self.leads():
            row = [
                lead["domain"],
                lead["name"],
                lead["status"],
                lead["score"],
                lead["contact_email"] or "",
                lead["profile"]["explanation"],
            ]
            # A cell starting with = + - @ runs as a formula in spreadsheet apps.
            writer.writerow(
                ["'" + c if isinstance(c, str) and c[:1] in "=+-@\t\r" else c for c in row]
            )
        return out.getvalue()


def _keep_locked(statement: Any) -> Any:
    return case(
        (leads.c.status.in_([s.value for s in _LOCKED]), leads.c.status),
        else_=statement.excluded.status,
    )
