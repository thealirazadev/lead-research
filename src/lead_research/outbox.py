"""Sending: the only place an email leaves, and only through the approval gate.

``send_due`` sends approved, unused outreach whose time has come. For each message it checks the
suppression list and the lead's status, keeps under the daily cap, then consumes the approval
(atomically, bound to the exact message) before handing it to the transport. Consuming first
means a crash mid-send can lose a message but can never send one twice; a lost message just
needs a fresh approval.
"""

from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid
from pathlib import Path
from typing import Literal, Protocol

from teamcore import ApprovalStatus, ApprovalStore, NotApproved, Tracer, metrics_

from .crm import CRM
from .models import Email, LeadStatus, Sender


class Transport(Protocol):
    def send(self, message: EmailMessage) -> None: ...


def build_message(email: Email, sender: Sender, *, now: datetime | None = None) -> EmailMessage:
    """The message as it goes out. Its Message-ID is how replies and bounces find the lead."""
    message = EmailMessage()
    message["From"] = formataddr((sender.name, sender.email))
    message["To"] = email.to
    message["Subject"] = email.subject
    message["Date"] = format_datetime(now or datetime.now(UTC))
    message["Message-ID"] = make_msgid(domain=sender.email.rpartition("@")[2] or None)
    message["List-Unsubscribe"] = f"<mailto:{sender.email}?subject=unsubscribe>"
    message.set_content(email.body)
    return message


class OutboxDir:
    """Writes .eml files instead of sending. The default, so nothing goes out by accident."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)

    def send(self, message: EmailMessage) -> None:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
        (self.path / f"{stamp}.eml").write_bytes(bytes(message))


Security = Literal["starttls", "ssl", "none"]


class SMTPTransport:
    """Sends through an SMTP relay (your mail provider, SES, Postmark, Mailgun...).

    ``starttls`` (port 587) and ``ssl`` (port 465) verify the server certificate. ``none`` is for
    a relay on localhost or a test server only. A refused recipient raises, so the message is
    not recorded as sent.
    """

    def __init__(
        self,
        host: str,
        port: int = 587,
        username: str | None = None,
        password: str | None = None,
        *,
        security: Security = "starttls",
        timeout: float = 30,
        context: ssl.SSLContext | None = None,
    ) -> None:
        if security not in ("starttls", "ssl", "none"):
            raise ValueError(f"unknown SMTP security {security!r}")
        self.host, self.port, self.username, self.password = host, port, username, password
        self.security, self.timeout = security, timeout
        self.context = context or ssl.create_default_context()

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


@dataclass
class SendReport:
    sent: list[str] = field(default_factory=list)
    held: dict[str, str] = field(default_factory=dict)


def send_due(
    approvals: ApprovalStore,
    crm: CRM,
    transport: Transport,
    sender: Sender,
    *,
    daily_cap: int = 30,
    now: datetime | None = None,
    tracer: Tracer | None = None,
) -> SendReport:
    now = now or datetime.now(UTC)
    tracer = tracer or Tracer(service="lead-research")
    report = SendReport()
    sent_today = crm.sent_since(now - timedelta(days=1))
    ready = [
        r
        for r in approvals.list_requests("outreach_email", ApprovalStatus.APPROVED)
        if r.consumed_at is None
    ]
    ready.sort(key=lambda r: (r.payload.get("sequence_step", 0), r.created_at))
    for request in ready:
        email = Email.model_validate(request.payload)
        status = crm.status(email.lead_domain)
        if crm.suppressed(email.to):
            report.held[request.id] = "recipient is suppressed"
            continue
        if status in (LeadStatus.REPLIED, LeadStatus.UNSUBSCRIBED, LeadStatus.BOUNCED):
            report.held[request.id] = f"lead is {status}"
            continue
        if email.sequence_step > 0:
            first = crm.first_sent_at(email.lead_domain)
            if first is None or now < first + timedelta(days=email.send_after_days):
                report.held[request.id] = "follow-up not due yet"
                continue
        if sent_today >= daily_cap:
            report.held[request.id] = f"daily cap of {daily_cap} reached"
            continue
        with tracer.span("send_email", approval_id=request.id, step=email.sequence_step):
            try:
                approvals.consume(request.id, email)
            except NotApproved as exc:
                report.held[request.id] = str(exc)
                continue
            message = build_message(email, sender, now=now)
            transport.send(message)
            crm.record_sent(request.id, email, str(message["Message-ID"]))
            metrics_.event("email_sent", step=str(email.sequence_step))
        sent_today += 1
        report.sent.append(request.id)
    return report
