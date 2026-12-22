"""Sending: the only place an email leaves, and only through the approval gate.

``send_due`` sends approved, unused outreach whose time has come. For each message it checks the
suppression list and the lead's status, keeps under the daily cap, then consumes the approval
(atomically, bound to the exact message) before handing it to the transport. Consuming first
means a crash mid-send can lose a message but can never send one twice; a lost message just
needs a fresh approval. A message the mail server refuses is reported and the rest still go.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid
from pathlib import Path
from typing import Protocol

from teamcore import ApprovalStatus, ApprovalStore, NotApproved, SMTPClient, Tracer, metrics_

from .crm import CRM
from .models import Email, LeadStatus, Sender


class Transport(Protocol):
    def send(self, message: EmailMessage) -> None: ...


def build_message(
    email: Email,
    sender: Sender,
    *,
    now: datetime | None = None,
    in_reply_to: str | None = None,
) -> EmailMessage:
    """The message as it goes out. Its Message-ID is how replies and bounces find the lead.
    A follow-up names the first email in ``In-Reply-To`` and ``References``, so mail clients
    show it in the same conversation instead of as a new, unrelated "Re:"."""
    message = EmailMessage()
    message["From"] = formataddr((sender.name, sender.email))
    message["To"] = email.to
    message["Subject"] = email.subject
    message["Date"] = format_datetime(now or datetime.now(UTC))
    message["Message-ID"] = make_msgid(domain=sender.email.rpartition("@")[2] or None)
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        message["References"] = in_reply_to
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


# The SMTP client is shared with the other team services (``teamcore.mail``).
SMTPTransport = SMTPClient


@dataclass
class SendReport:
    sent: list[str] = field(default_factory=list)
    held: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)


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
    ready = approvals.list_requests("outreach_email", ApprovalStatus.APPROVED, unused=True)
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
        thread = None
        if email.sequence_step > 0:
            first = crm.first_message(email.lead_domain)
            sent_at = datetime.fromisoformat(first["sent_at"]) if first else None
            if sent_at is None or now < sent_at + timedelta(days=email.send_after_days):
                report.held[request.id] = "follow-up not due yet"
                continue
            thread = str(first["message_id"]) if first else None
        if sent_today >= daily_cap:
            report.held[request.id] = f"daily cap of {daily_cap} reached"
            continue
        with tracer.span("send_email", approval_id=request.id, step=email.sequence_step):
            try:  # before consuming, so a message that can't be built keeps its approval
                message = build_message(email, sender, now=now, in_reply_to=thread)
            except ValueError as exc:
                report.held[request.id] = f"message cannot be built: {exc}"
                continue
            try:
                approvals.consume(request.id, email)
            except NotApproved as exc:
                report.held[request.id] = str(exc)
                continue
            try:
                transport.send(message)
            except Exception as exc:  # one refused or failed message never stops the batch
                report.failed[request.id] = (
                    f"{type(exc).__name__}: {exc}. The approval was used; approve a fresh copy "
                    "to retry."
                )
                metrics_.event("email_failed", step=str(email.sequence_step))
                continue
            crm.record_sent(request.id, email, str(message["Message-ID"]))
            metrics_.event("email_sent", step=str(email.sequence_step))
        sent_today += 1
        report.sent.append(request.id)
    return report
