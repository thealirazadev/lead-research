"""Runtime settings and the integrations built from them, all read from the environment.

Every password and token can also come from a file: ``SMTP_PASSWORD_FILE`` beats
``SMTP_PASSWORD``, which suits Docker and Kubernetes secrets.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from sqlalchemy import Engine

from teamcore import MailNotConfigured, SMTPClient, env_int, local_database, make_engine, secret

from .hubspot import HubSpot
from .inbox import IMAPMailbox
from .outbox import OutboxDir, Transport


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def database(env: Mapping[str, str] | None = None) -> str:
    """``DATABASE_URL`` (Postgres in production), else a SQLite file at ``LEADS_DB``."""
    return local_database("LEADS_DB", "var/leads.db", env)


def engine(env: Mapping[str, str] | None = None) -> Engine:
    return make_engine(database(env))


def smtp(env: Mapping[str, str] | None = None) -> SMTPClient:
    try:
        return SMTPClient.from_env(env)
    except MailNotConfigured as exc:
        raise SystemExit(f"{exc} to send for real") from exc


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
        port=env_int("IMAP_PORT", 993 if security == "ssl" else 143, env),
        security=security,  # type: ignore[arg-type]
        folder=env.get("IMAP_FOLDER", "INBOX"),
    )


def hubspot(env: Mapping[str, str] | None = None) -> HubSpot:
    token = secret("HUBSPOT_TOKEN", _env(env))
    if not token:
        raise SystemExit("set HUBSPOT_TOKEN to a HubSpot private app token")
    return HubSpot(token)
