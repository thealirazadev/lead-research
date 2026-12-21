"""Sending email through an SMTP relay (your mail provider, SES, Postmark, Mailgun...).

``starttls`` (port 587) and ``ssl`` (port 465) verify the server's certificate. ``none`` is for a
relay on localhost or a test server only. A refused recipient raises, so callers never record a
message as sent when it wasn't.

``SMTPSettings.from_env()`` reads ``SMTP_HOST``, ``SMTP_PORT``, ``SMTP_USERNAME``,
``SMTP_PASSWORD`` (or ``SMTP_PASSWORD_FILE``) and ``SMTP_SECURITY``.
"""

from __future__ import annotations

import os
import smtplib
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Literal

from .secrets import secret

Security = Literal["starttls", "ssl", "none"]
SECURITY: tuple[Security, ...] = ("starttls", "ssl", "none")
DEFAULT_PORTS: dict[Security, int] = {"starttls": 587, "ssl": 465, "none": 25}


class MailNotConfigured(Exception):
    """SMTP_HOST is not set, so nothing can be sent."""


@dataclass
class SMTPClient:
    host: str
    port: int = 587
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    security: Security = "starttls"
    timeout: float = 30
    context: ssl.SSLContext = field(default_factory=ssl.create_default_context, repr=False)

    def __post_init__(self) -> None:
        if self.security not in SECURITY:
            raise ValueError(f"unknown SMTP security {self.security!r}")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, prefix: str = "SMTP_") -> SMTPClient:
        env = os.environ if env is None else env
        host = env.get(f"{prefix}HOST", "").strip()
        if not host:
            raise MailNotConfigured(f"set {prefix}HOST (and {prefix}USERNAME / {prefix}PASSWORD)")
        security = env.get(f"{prefix}SECURITY", "starttls").strip() or "starttls"
        if security not in SECURITY:
            raise ValueError(f"{prefix}SECURITY must be one of {', '.join(SECURITY)}")
        chosen: Security = security
        port = env.get(f"{prefix}PORT", "").strip()
        return cls(
            host,
            int(port) if port else DEFAULT_PORTS[chosen],
            env.get(f"{prefix}USERNAME") or None,
            secret(f"{prefix}PASSWORD", env),
            security=chosen,
        )

    def _connect(self) -> smtplib.SMTP:
        if self.security == "ssl":
            return smtplib.SMTP_SSL(
                self.host, self.port, timeout=self.timeout, context=self.context
            )
        smtp = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        if self.security == "starttls":
            smtp.starttls(context=self.context)
        return smtp

    def send(self, message: EmailMessage) -> None:
        with self._connect() as smtp:
            if self.username:
                smtp.login(self.username, self.password or "")
            refused = smtp.send_message(message)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
