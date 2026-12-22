"""Reading the outreach mailbox: replies, unsubscribes, bounces and out-of-office mail.

Every message the outbox sends carries a ``Message-ID`` recorded in the CRM. Inbound mail is
matched back to a lead by ``In-Reply-To`` / ``References`` first and by the sender's address
second, then sorted into one of five kinds:

* **bounce**: a delivery status notification (RFC 3464). A permanent failure (5.x.x) suppresses
  the address and marks the lead bounced; a temporary one (4.x.x) changes nothing.
* **auto-reply**: out-of-office and other automatic mail (RFC 3834 ``Auto-Submitted`` and the
  usual vendor headers). Ignored, so a holiday notice never counts as a reply.
* **unsubscribe**: the person asked to stop. Suppressed even when no lead matches, because
  honouring an opt-out matters more than tidy records.
* **reply**: a person answered. The lead is marked replied, which stops its follow-ups.
* **unmatched**: anything else, left for a person to read.

Processed mail gets the IMAP keyword ``$LeadResearch`` rather than the ``\\Seen`` flag, so the
team still sees every reply as unread in their own mail client. Servers that don't allow custom
keywords fall back to ``\\Seen`` (and then only unread mail is read).
"""

from __future__ import annotations

import html
import imaplib
import re
import ssl
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage, Message
from email.utils import parseaddr
from enum import StrEnum
from typing import Any, Literal, Protocol

from teamcore import Tracer, metrics_

from .crm import CRM
from .models import LeadStatus

KEYWORD = "$LeadResearch"
_AUTO_SUBJECT = re.compile(
    r"^\s*(out of (the )?office|automatic reply|auto(matic)?[- ]?reply|autoreply|auto:|"
    r"away from (my|the) (desk|office)|on (vacation|holiday|leave))",
    re.IGNORECASE,
)
_UNSUBSCRIBE = re.compile(
    r"\b(unsubscribe|opt[- ]?out|remove me|take me off|stop (emailing|e-mailing|contacting|"
    r"sending)|do not (contact|email)|don't (contact|email))\b",
    re.IGNORECASE,
)
_QUOTE_START = re.compile(r"^(on .+ wrote:|-+ ?original message ?-+|from: )", re.IGNORECASE)
_BOUNCE_SENDERS = ("mailer-daemon@", "postmaster@")
# Where an HTML reply starts quoting the original (which carries our unsubscribe footer).
_QUOTED_HTML = re.compile(r"<blockquote|<div[^>]*\bclass=[\"']?gmail_quote", re.IGNORECASE)
_HTML_BREAK = re.compile(r"<br\s*/?>|<hr[^>]*>|</(?:p|div|li|tr|h[1-6])\s*>", re.IGNORECASE)


class Kind(StrEnum):
    REPLY = "reply"
    UNSUBSCRIBE = "unsubscribe"
    BOUNCE = "bounce"
    SOFT_BOUNCE = "soft_bounce"
    AUTO_REPLY = "auto_reply"
    UNMATCHED = "unmatched"


@dataclass(frozen=True)
class Classified:
    kind: Kind
    address: str | None = None
    domain: str | None = None
    detail: str = ""


def _parse(raw: bytes) -> EmailMessage:
    message = message_from_bytes(raw, policy=policy.default)
    assert isinstance(message, EmailMessage)
    return message


def _address(value: str | None) -> str | None:
    address = parseaddr(value or "")[1].strip().lower()
    return address or None


def _referenced_ids(message: Message) -> list[str]:
    ids: list[str] = []
    for header in ("In-Reply-To", "References"):
        ids += re.findall(r"<[^<>\s]+>", str(message.get(header) or ""))
    return ids


def _new_text(message: EmailMessage) -> str:
    """The part of a reply the person wrote, without the quoted original underneath."""
    body = message.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body is not None else ""
    if body is not None and body.get_content_type() == "text/html":
        text = _QUOTED_HTML.split(text, maxsplit=1)[0]
        text = html.unescape(re.sub(r"<[^>]+>", " ", _HTML_BREAK.sub("\n", text)))
    lines = []
    for line in str(text).splitlines():
        if line.lstrip().startswith(">") or _QUOTE_START.match(line.strip()):
            break
        lines.append(line)
    return "\n".join(lines)


def _is_auto(message: Message) -> bool:
    auto = str(message.get("Auto-Submitted") or "").strip().lower()
    if auto and auto != "no":
        return True
    if message.get("X-Autoreply") or message.get("X-Autorespond"):
        return True
    precedence = str(message.get("Precedence") or "").strip().lower()
    if precedence in ("auto_reply", "bulk", "junk", "list"):
        return True
    if str(message.get("X-Auto-Response-Suppress") or "").strip().lower() in ("all", "oof"):
        return True
    return bool(_AUTO_SUBJECT.match(str(message.get("Subject") or "")))


def _delivery_status(message: EmailMessage) -> tuple[list[tuple[str, str, str]], list[str]]:
    """(recipient, action, status) for each failed recipient, plus the original Message-IDs."""
    recipients: list[tuple[str, str, str]] = []
    originals: list[str] = []
    for part in message.walk():
        content_type = part.get_content_type()
        if content_type == "message/delivery-status":
            for block in part.get_payload():
                if not isinstance(block, Message):
                    continue
                address = str(block.get("Final-Recipient") or block.get("Original-Recipient") or "")
                recipient = address.partition(";")[2].strip().lower() or address.strip().lower()
                action = str(block.get("Action") or "").strip().lower()
                status = str(block.get("Status") or "").strip()
                if recipient:
                    recipients.append((recipient, action, status))
        elif content_type in ("message/rfc822", "text/rfc822-headers"):
            payload = part.get_payload()
            inner = payload[0] if isinstance(payload, list) and payload else None
            if isinstance(inner, Message):
                originals += re.findall(r"<[^<>\s]+>", str(inner.get("Message-ID") or ""))
            elif isinstance(payload, str):
                originals += re.findall(r"(?im)^message-id:\s*(<[^<>\s]+>)", payload)
    return recipients, originals


def classify(raw: bytes, crm: CRM) -> Classified:
    message = _parse(raw)
    sender = _address(str(message.get("From") or ""))

    report_type = str(message.get_param("report-type", header="content-type") or "").lower()
    recipients, originals = _delivery_status(message)
    looks_like_bounce = report_type == "delivery-status" or (
        sender is not None and sender.startswith(_BOUNCE_SENDERS)
    )
    if looks_like_bounce and recipients:
        domain = None
        for message_id in originals:
            sent = crm.message_by_id(message_id)
            if sent:
                domain = sent["domain"]
                break
        failed = [r for r in recipients if r[1] == "failed" or r[2].startswith("5")]
        if failed:
            address, _, status = failed[0]
            domain = domain or crm.domain_for_contact(address)
            return Classified(Kind.BOUNCE, address, domain, f"permanent failure {status}".strip())
        address, _, status = recipients[0]
        return Classified(Kind.SOFT_BOUNCE, address, domain, f"delayed {status}".strip())
    if looks_like_bounce:
        return Classified(Kind.UNMATCHED, sender, None, "bounce without a delivery report")

    domain = None
    for message_id in _referenced_ids(message):
        sent = crm.message_by_id(message_id)
        if sent:
            domain = sent["domain"]
            break
    if domain is None and sender:
        domain = crm.domain_for_contact(sender)

    if _is_auto(message):
        return Classified(Kind.AUTO_REPLY, sender, domain, str(message.get("Subject") or ""))
    subject = str(message.get("Subject") or "")
    if _UNSUBSCRIBE.search(subject) or _UNSUBSCRIBE.search(_new_text(message)):
        return Classified(Kind.UNSUBSCRIBE, sender, domain, "asked to stop")
    if domain is None:
        return Classified(Kind.UNMATCHED, sender, None, subject)
    return Classified(Kind.REPLY, sender, domain, subject)


def apply(result: Classified, crm: CRM) -> None:
    """Record what the message means. Never moves a lead out of unsubscribed or bounced."""
    if result.kind is Kind.BOUNCE and result.address:
        crm.suppress(result.address, f"bounced: {result.detail}")
        if result.domain:
            crm.set_status(result.domain, LeadStatus.BOUNCED)
    elif result.kind is Kind.UNSUBSCRIBE and result.address:
        crm.suppress(result.address, "asked to unsubscribe")
        if result.domain:
            crm.set_status(result.domain, LeadStatus.UNSUBSCRIBED)
    elif (
        result.kind is Kind.REPLY
        and result.domain
        and crm.status(result.domain) not in (LeadStatus.UNSUBSCRIBED, LeadStatus.BOUNCED)
    ):
        crm.set_status(result.domain, LeadStatus.REPLIED)


class Mailbox(Protocol):
    def unprocessed(self) -> Iterator[tuple[str, bytes]]: ...

    def mark_processed(self, uid: str) -> None: ...


Security = Literal["ssl", "starttls", "none"]


class IMAPMailbox:
    """An IMAP folder. ``ssl`` (port 993) and ``starttls`` (143) verify the certificate;
    ``none`` is for a local test server only. Messages are read with ``BODY.PEEK`` so reading
    them does not mark them as read."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        *,
        port: int | None = None,
        security: Security = "ssl",
        folder: str = "INBOX",
        timeout: float = 30,
        context: ssl.SSLContext | None = None,
        connect: Callable[[], Any] | None = None,
    ) -> None:
        if security not in ("ssl", "starttls", "none"):
            raise ValueError(f"unknown IMAP security {security!r}")
        self.host, self.username, self.password = host, username, password
        self.port = port or (993 if security == "ssl" else 143)
        self.security, self.folder, self.timeout = security, folder, timeout
        self.context = context or ssl.create_default_context()
        self._connect = connect or self._default_connect
        self._imap: Any = None
        self.keywords = True

    def _default_connect(self) -> imaplib.IMAP4:
        if self.security == "ssl":
            return imaplib.IMAP4_SSL(
                self.host, self.port, ssl_context=self.context, timeout=self.timeout
            )
        imap = imaplib.IMAP4(self.host, self.port, timeout=self.timeout)
        if self.security == "starttls":
            imap.starttls(ssl_context=self.context)
        return imap

    def __enter__(self) -> IMAPMailbox:
        self._imap = self._connect()
        self._imap.login(self.username, self.password)
        status, _ = self._imap.select(_quote(self.folder))
        if status != "OK":
            raise imaplib.IMAP4.error(f"cannot open folder {self.folder!r}")
        # Servers that allow custom keywords list \* in PERMANENTFLAGS. The rest get \Seen.
        _, flags = self._imap.response("PERMANENTFLAGS")
        self.keywords = any(b"\\*" in f for f in flags if isinstance(f, bytes))
        return self

    def __exit__(self, *_: object) -> None:
        try:
            self._imap.close()
        finally:
            self._imap.logout()
            self._imap = None

    def unprocessed(self) -> Iterator[tuple[str, bytes]]:
        criteria = ("UNKEYWORD", KEYWORD) if self.keywords else ("UNSEEN",)
        status, data = self._imap.uid("SEARCH", None, *criteria)
        if status != "OK":
            raise imaplib.IMAP4.error(f"search failed: {data!r}")
        for uid in (data[0] or b"").split():
            status, parts = self._imap.uid("FETCH", uid, "(BODY.PEEK[])")
            if status != "OK":
                continue
            for part in parts:
                if isinstance(part, tuple) and len(part) == 2:
                    yield uid.decode(), bytes(part[1])
                    break

    def mark_processed(self, uid: str) -> None:
        flag = KEYWORD if self.keywords else "\\Seen"
        status, data = self._imap.uid("STORE", uid, "+FLAGS", f"({flag})")
        if status != "OK":
            raise imaplib.IMAP4.error(f"could not mark message {uid}: {data!r}")


def _quote(folder: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_./-]+", folder):
        return folder
    escaped = folder.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


@dataclass
class InboxReport:
    counts: dict[str, int] = field(default_factory=dict)
    unmatched: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)

    def add(self, result: Classified) -> None:
        self.counts[result.kind.value] = self.counts.get(result.kind.value, 0) + 1
        if result.kind is Kind.UNMATCHED:
            self.unmatched.append(f"{result.address or 'unknown sender'}: {result.detail}")


def process_inbox(mailbox: Mailbox, crm: CRM, tracer: Tracer | None = None) -> InboxReport:
    """Classify and apply every unprocessed message. A message that can't be handled is left
    unprocessed (so it is retried next run) and reported, and the rest of the inbox still goes.
    Mailbox errors (the server refusing a command) still stop the run."""
    tracer = tracer or Tracer(service="lead-research")
    report = InboxReport()
    for uid, raw in mailbox.unprocessed():
        with tracer.span("inbound_email", uid=uid) as span:
            try:
                result = classify(raw, crm)
                apply(result, crm)
            except Exception as exc:  # one malformed message must not block the inbox
                report.errors[uid] = f"{type(exc).__name__}: {exc}"
                span.set(kind="error")
                metrics_.event("inbound_email", kind="error")
                continue
            span.set(kind=result.kind.value, domain=result.domain)
            mailbox.mark_processed(uid)
        metrics_.event("inbound_email", kind=result.kind.value)
        report.add(result)
    return report
