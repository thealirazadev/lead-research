"""Runtime settings and the integrations built from them, all read from the environment.

Every password and token can also come from a file: ``SMTP_PASSWORD_FILE`` beats
``SMTP_PASSWORD``, which suits Docker and Kubernetes secrets.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from sqlalchemy import Engine

from teamcore import make_engine, secret

from .hubspot import HubSpot
from .inbox import IMAPMailbox
from .outbox import OutboxDir, SMTPTransport, Transport


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    return int(raw) if raw else default


def database(env: Mapping[str, str] | None = None) -> str:
    """``DATABASE_URL`` (Postgres in production), else a SQLite file at ``LEADS_DB``."""
    env = _env(env)
    url = secret("DATABASE_URL", env)
    if url:
        return url
    path = Path(env.get("LEADS_DB", "var/leads.db"))
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def engine(env: Mapping[str, str] | None = None) -> Engine:
    return make_engine(database(env))


def smtp(env: Mapping[str, str] | None = None) -> SMTPTransport:
    env = _env(env)
    host = env.get("SMTP_HOST")
    if not host:
        raise SystemExit("set SMTP_HOST (and SMTP_USERNAME / SMTP_PASSWORD) to send for real")
    security = env.get("SMTP_SECURITY", "starttls")
    default_port = {"ssl": 465, "none": 25}.get(security, 587)
    return SMTPTransport(
        host,
        _int(env, "SMTP_PORT", default_port),
        env.get("SMTP_USERNAME") or None,
        secret("SMTP_PASSWORD", env),
        security=security,  # type: ignore[arg-type]
    )


def transport(real: bool, outbox: Path, env: Mapping[str, str] | None = None) -> Transport:
    return smtp(env) if real else OutboxDir(outbox)


def imap(env: Mapping[str, str] | None = None) -> IMAPMailbox:
    env = _env(env)
    host, username = env.get("IMAP_HOST"), env.get("IMAP_USERNAME")
    password = secret("IMAP_PASSWORD", env)
    if not (host and username and password):
        raise SystemExit("set IMAP_HOST, IMAP_USERNAME and IMAP_PASSWORD to read replies")
    security = env.get("IMAP_SECURITY", "ssl")
    return IMAPMailbox(
        host,
        username,
        password,
        port=_int(env, "IMAP_PORT", 993 if security == "ssl" else 143),
        security=security,  # type: ignore[arg-type]
        folder=env.get("IMAP_FOLDER", "INBOX"),
    )


def hubspot(env: Mapping[str, str] | None = None) -> HubSpot:
    token = secret("HUBSPOT_TOKEN", _env(env))
    if not token:
        raise SystemExit("set HUBSPOT_TOKEN to a HubSpot private app token")
    return HubSpot(token)
