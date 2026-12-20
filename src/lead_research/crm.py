"""Lead history in SQLite: leads, scores, every message sent, and the suppression list.

The CRM is the record a sales person trusts, so it stores what was actually sent (after the
approval gate), not drafts. ``export_csv`` produces a file any CRM can import.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .models import Email, LeadStatus, Scored

_SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    domain TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    score INTEGER,
    contact_email TEXT,
    profile TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    domain TEXT NOT NULL,
    approval_id TEXT NOT NULL UNIQUE,
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    step INTEGER NOT NULL,
    sent_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS suppressions (
    email TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class CRM:
    def __init__(self, path: str | Path = ":memory:") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    def known(self, domain: str) -> bool:
        return (
            self._conn.execute("SELECT 1 FROM leads WHERE domain = ?", (domain,)).fetchone()
            is not None
        )

    def save_scored(self, scored: Scored) -> None:
        status = LeadStatus.QUALIFIED if scored.qualified else LeadStatus.DISQUALIFIED
        self._conn.execute(
            "INSERT INTO leads (domain, name, status, score, contact_email, profile, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(domain) DO UPDATE SET score = excluded.score,"
            " profile = excluded.profile, updated_at = excluded.updated_at,"
            " status = CASE WHEN leads.status IN ('contacted', 'replied', 'unsubscribed')"
            " THEN leads.status ELSE excluded.status END",
            (
                scored.profile.domain,
                scored.profile.name,
                status,
                scored.score,
                scored.profile.contact_email,
                scored.model_dump_json(),
                _now(),
            ),
        )

    def status(self, domain: str) -> LeadStatus | None:
        row = self._conn.execute("SELECT status FROM leads WHERE domain = ?", (domain,)).fetchone()
        return LeadStatus(row["status"]) if row else None

    def set_status(self, domain: str, status: LeadStatus) -> None:
        self._conn.execute(
            "UPDATE leads SET status = ?, updated_at = ? WHERE domain = ?", (status, _now(), domain)
        )

    def record_sent(self, approval_id: str, email: Email) -> None:
        self._conn.execute(
            "INSERT INTO messages (domain, approval_id, recipient, subject, body, step, sent_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                email.lead_domain,
                approval_id,
                email.to,
                email.subject,
                email.body,
                email.sequence_step,
                _now(),
            ),
        )
        if email.sequence_step == 0:
            self.set_status(email.lead_domain, LeadStatus.CONTACTED)

    def first_sent_at(self, domain: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT sent_at FROM messages WHERE domain = ? AND step = 0", (domain,)
        ).fetchone()
        return datetime.fromisoformat(row["sent_at"]) if row else None

    def sent_since(self, since: datetime) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE sent_at >= ?",
            (since.isoformat(timespec="seconds"),),
        ).fetchone()
        return int(row["n"])

    def suppress(self, email: str, reason: str) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO suppressions (email, reason, created_at) VALUES (?, ?, ?)",
            (email.strip().lower(), reason, _now()),
        )
        self._conn.execute(
            "UPDATE leads SET status = ? WHERE lower(contact_email) = ?",
            (LeadStatus.UNSUBSCRIBED, email.strip().lower()),
        )

    def suppressed(self, email: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM suppressions WHERE email = ?", (email.strip().lower(),)
        ).fetchone()
        return row is not None

    def leads(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM leads ORDER BY score DESC, domain").fetchall()
        return [{**dict(r), "profile": json.loads(r["profile"])} for r in rows]

    def history(self, domain: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE domain = ? ORDER BY id", (domain,)
        ).fetchall()
        return [dict(r) for r in rows]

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
