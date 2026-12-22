"""The CRM on SQLite and Postgres, real SMTP (aiosmtpd, with TLS), IMAP reply handling,
HubSpot sync against its documented API shapes, and Brave retries."""

import json
import os
import smtplib
import socket
import ssl
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

import httpx
import pytest
import respx
import trustme
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult, Envelope, Session
from sqlalchemy import Engine

from lead_research.crm import CRM
from lead_research.discovery import BraveSearch
from lead_research.evaluation import SENDER
from lead_research.hubspot import HubSpot, sync
from lead_research.inbox import KEYWORD, IMAPMailbox, Kind, classify, process_inbox
from lead_research.models import CompanyProfile, Email, LeadStatus, Scored
from lead_research.outbox import SMTPTransport, build_message, send_due
from teamcore import ApprovalStore, IntegrationError

# ---------------------------------------------------------------- helpers


def scored(domain: str = "northwind.test", email: str | None = "hello@northwind.test") -> Scored:
    profile = CompanyProfile(name="Northwind", domain=domain, summary="s", contact_email=email)
    return Scored(profile=profile, score=80, breakdown=[], explanation="fits", qualified=True)


def outreach(step: int = 0, to: str = "hello@northwind.test") -> Email:
    return Email(
        to=to, subject="Hello", body="Body", lead_domain="northwind.test", sequence_step=step
    )


def sent_lead(crm: CRM, message_id: str = "<first@example.dev>") -> None:
    crm.save_scored(scored())
    crm.record_sent("appr1", outreach(), message_id)


# ---------------------------------------------------------------- CRM


def test_crm_records_and_locks_status(engine: Engine) -> None:
    crm = CRM(engine)
    crm.save_scored(scored())
    assert crm.status("northwind.test") is LeadStatus.QUALIFIED
    sent_lead(crm)
    assert crm.status("northwind.test") is LeadStatus.CONTACTED
    crm.save_scored(scored())  # a re-run must not move a contacted lead back to qualified
    assert crm.status("northwind.test") is LeadStatus.CONTACTED
    assert crm.message_by_id(" <first@example.dev> ")["domain"] == "northwind.test"  # type: ignore[index]
    assert crm.message_by_id("<other@x>") is None
    assert crm.domain_for_contact("HELLO@northwind.test") == "northwind.test"
    assert crm.domain_for_contact("nobody@x.test") is None
    assert crm.sent_since(datetime.now(UTC) - timedelta(hours=1)) == 1
    assert crm.first_message("northwind.test")["approval_id"] == "appr1"  # type: ignore[index]
    assert crm.first_message("other.test") is None
    assert crm.lead("northwind.test")["score"] == 80  # type: ignore[index]
    assert crm.lead("other.test") is None
    crm.suppress("Hello@Northwind.test", "asked")
    crm.suppress("hello@northwind.test", "again")  # idempotent
    assert crm.suppressed("hello@northwind.test")
    assert crm.status("northwind.test") is LeadStatus.UNSUBSCRIBED
    crm.close()


def test_crm_owns_its_engine_only_when_it_made_it(tmp_path: Any) -> None:
    crm = CRM(tmp_path / "x.db")
    crm.save_scored(scored())
    crm.close()
    reopened = CRM(tmp_path / "x.db")
    assert reopened.known("northwind.test")
    reopened.close()


# ---------------------------------------------------------------- SMTP


class Recorder:
    def __init__(self, refuse: str | None = None) -> None:
        self.envelopes: list[Envelope] = []
        self.refuse = refuse

    async def handle_RCPT(
        self, server: Any, session: Session, envelope: Envelope, address: str, options: Any
    ) -> str:
        if address == self.refuse:
            return "550 5.1.1 no such user"
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server: Any, session: Session, envelope: Envelope) -> str:
        self.envelopes.append(envelope)
        return "250 Message accepted"


@pytest.fixture(scope="module")
def ca() -> trustme.CA:
    return trustme.CA()


def server_context(ca: trustme.CA) -> ssl.SSLContext:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert("localhost").configure_cert(context)
    return context


def client_context(ca: trustme.CA) -> ssl.SSLContext:
    context = ssl.create_default_context()
    ca.configure_trust(context)
    return context


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def accept(server: Any, session: Session, envelope: Envelope, mechanism: str, data: Any) -> Any:
    ok = data.login in (b"ar", "ar") and data.password in (b"secret", "secret")
    return AuthResult(success=ok, handled=False)


@pytest.fixture
def smtp_server() -> Iterator[tuple[Controller, Recorder]]:
    recorder = Recorder(refuse="bad@northwind.test")
    controller = Controller(
        recorder,
        hostname="127.0.0.1",
        port=free_port(),
        authenticator=accept,
        auth_require_tls=False,
    )
    controller.start()
    yield controller, recorder
    controller.stop()


def message(to: str = "hello@northwind.test", cc: str | None = None) -> EmailMessage:
    built = build_message(outreach(to=to), SENDER)
    if cc:
        built["Cc"] = cc
    return built


def test_smtp_plain_with_login(smtp_server: tuple[Controller, Recorder]) -> None:
    controller, recorder = smtp_server
    port = controller.port
    SMTPTransport("127.0.0.1", port, "ar", "secret", security="none").send(message())
    (envelope,) = recorder.envelopes
    assert envelope.rcpt_tos == ["hello@northwind.test"]
    assert b"Message-ID: <" in envelope.original_content  # type: ignore[operator]
    with pytest.raises(smtplib.SMTPAuthenticationError):
        SMTPTransport("127.0.0.1", port, "ar", "wrong", security="none").send(message())


def test_smtp_partial_refusal_raises(smtp_server: tuple[Controller, Recorder]) -> None:
    controller, _ = smtp_server
    port = controller.port
    transport = SMTPTransport("127.0.0.1", port, security="none")
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        transport.send(message(cc="bad@northwind.test"))


def test_smtp_starttls_verifies_certificate(ca: trustme.CA) -> None:
    recorder = Recorder()
    controller = Controller(
        recorder,
        hostname="127.0.0.1",
        port=free_port(),
        tls_context=server_context(ca),
        require_starttls=True,
    )
    controller.start()
    try:
        port = controller.port
        good = SMTPTransport("localhost", port, security="starttls", context=client_context(ca))
        good.send(message())
        assert len(recorder.envelopes) == 1
        with pytest.raises(ssl.SSLCertVerificationError):
            SMTPTransport("localhost", port, security="starttls").send(message())
    finally:
        controller.stop()


def test_smtp_implicit_tls(ca: trustme.CA) -> None:
    recorder = Recorder()
    controller = Controller(
        recorder, hostname="127.0.0.1", port=free_port(), ssl_context=server_context(ca)
    )
    controller.start()
    try:
        port = controller.port
        SMTPTransport("localhost", port, security="ssl", context=client_context(ca)).send(message())
        assert len(recorder.envelopes) == 1
    finally:
        controller.stop()


def test_smtp_rejects_unknown_security() -> None:
    with pytest.raises(ValueError, match="security"):
        SMTPTransport("h", security="tls")  # type: ignore[arg-type]


def test_send_due_over_smtp_records_message_id(smtp_server: tuple[Controller, Recorder]) -> None:
    controller, recorder = smtp_server
    port = controller.port
    crm, approvals = CRM(), ApprovalStore()
    crm.save_scored(scored())
    request = approvals.request("outreach_email", "step 0", outreach())
    approvals.decide(request.id, approved=True, by="ar")
    report = send_due(approvals, crm, SMTPTransport("127.0.0.1", port, security="none"), SENDER)
    assert report.sent == [request.id]
    raw = recorder.envelopes[0].original_content
    message_id = next(
        line.split(b":", 1)[1].strip().decode()
        for line in raw.splitlines()  # type: ignore[union-attr]
        if line.lower().startswith(b"message-id:")
    )
    assert crm.message_by_id(message_id)["approval_id"] == request.id  # type: ignore[index]
    assert message_id.endswith("@example.dev>")
    crm.close()
    approvals.close()


# ---------------------------------------------------------------- inbound mail


def inbound(
    subject: str = "Re: Hello",
    body: str = "Sounds good, let's talk Tuesday.",
    sender: str = "Pat <hello@northwind.test>",
    in_reply_to: str | None = "<first@example.dev>",
    **headers: str,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "jordan@example.dev"
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid()
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    for name, value in headers.items():
        msg[name.replace("_", "-")] = value
    msg.set_content(body)
    return bytes(msg)


def dsn(
    recipient: str, action: str, status: str, original_id: str = "<first@example.dev>"
) -> bytes:
    report = (
        f'Content-Type: multipart/report; report-type=delivery-status; boundary="B"\n'
        f"From: MAILER-DAEMON@mx.example.dev\nTo: jordan@example.dev\n"
        f"Subject: Undelivered Mail\nAuto-Submitted: auto-replied\nMIME-Version: 1.0\n\n"
        f"--B\nContent-Type: text/plain\n\nDelivery failed.\n"
        f"--B\nContent-Type: message/delivery-status\n\n"
        f"Reporting-MTA: dns; mx.example.dev\n\n"
        f"Final-Recipient: rfc822; {recipient}\nAction: {action}\nStatus: {status}\n\n"
        f"--B\nContent-Type: text/rfc822-headers\n\n"
        f"From: jordan@example.dev\nTo: {recipient}\nMessage-ID: {original_id}\n\n--B--\n"
    )
    return report.encode()


@pytest.fixture
def crm() -> Iterator[CRM]:
    store = CRM()
    sent_lead(store)
    yield store
    store.close()


def test_reply_matched_by_thread(crm: CRM) -> None:
    result = classify(inbound(sender="pat@other.test"), crm)
    assert (result.kind, result.domain) == (Kind.REPLY, "northwind.test")


def test_reply_matched_by_sender(crm: CRM) -> None:
    assert classify(inbound(in_reply_to=None), crm).kind is Kind.REPLY


def test_out_of_office_is_not_a_reply(crm: CRM) -> None:
    assert classify(inbound(subject="Out of Office: Pat"), crm).kind is Kind.AUTO_REPLY
    assert classify(inbound(Auto_Submitted="auto-replied"), crm).kind is Kind.AUTO_REPLY
    assert classify(inbound(X_Autoreply="yes"), crm).kind is Kind.AUTO_REPLY
    assert classify(inbound(Precedence="bulk"), crm).kind is Kind.AUTO_REPLY
    assert classify(inbound(X_Auto_Response_Suppress="OOF"), crm).kind is Kind.AUTO_REPLY
    assert classify(inbound(Auto_Submitted="no"), crm).kind is Kind.REPLY


def test_unsubscribe_ignores_quoted_text(crm: CRM) -> None:
    assert classify(inbound(subject="unsubscribe"), crm).kind is Kind.UNSUBSCRIBE
    assert classify(inbound(body="Please remove me from your list."), crm).kind is Kind.UNSUBSCRIBE
    quoted = "Thanks, interested!\n\nOn Mon, Jordan wrote:\n> Reply 'unsubscribe' to stop."
    assert classify(inbound(body=quoted), crm).kind is Kind.REPLY
    stranger = inbound(sender="x@stranger.test", in_reply_to=None, body="stop emailing me")
    result = classify(stranger, crm)
    assert (result.kind, result.domain) == (Kind.UNSUBSCRIBE, None)


def test_html_only_reply(crm: CRM) -> None:
    msg = EmailMessage()
    msg["From"] = "hello@northwind.test"
    msg["Subject"] = "Re: Hello"
    msg.set_content("<p>Please <b>unsubscribe</b> me</p>", subtype="html")
    assert classify(bytes(msg), crm).kind is Kind.UNSUBSCRIBE


@pytest.mark.parametrize(
    "quoted",
    [
        "<blockquote>Hi Pat<br>Reply 'unsubscribe' and I won't write again.</blockquote>",
        "<div class='gmail_quote'>Reply &#39;unsubscribe&#39; to stop.</div>",
        "<p>On Mon, Jordan wrote:</p><p>Reply 'unsubscribe' to stop.</p>",
        "<hr><b>From:</b> Jordan<br>Reply 'unsubscribe' to stop.",
    ],
)
def test_html_reply_ignores_the_quoted_footer(crm: CRM, quoted: str) -> None:
    msg = EmailMessage()
    msg["From"] = "hello@northwind.test"
    msg["Subject"] = "Re: Hello"
    msg.set_content(f"<div>Sounds good, let&#39;s talk Tuesday.</div>{quoted}", subtype="html")
    assert classify(bytes(msg), crm).kind is Kind.REPLY


def test_bounces(crm: CRM) -> None:
    hard = classify(dsn("hello@northwind.test", "failed", "5.1.1"), crm)
    assert (hard.kind, hard.address, hard.domain) == (
        Kind.BOUNCE,
        "hello@northwind.test",
        "northwind.test",
    )
    soft = classify(dsn("hello@northwind.test", "delayed", "4.4.1"), crm)
    assert soft.kind is Kind.SOFT_BOUNCE
    unknown = classify(dsn("gone@else.test", "failed", "5.0.0", "<x@y>"), crm)
    assert (unknown.kind, unknown.domain) == (Kind.BOUNCE, None)
    bare = inbound(sender="MAILER-DAEMON@mx.test", subject="failure", in_reply_to=None)
    assert classify(bare, crm).kind is Kind.UNMATCHED


def test_unmatched_reply(crm: CRM) -> None:
    result = classify(inbound(sender="who@else.test", in_reply_to="<nope@x>"), crm)
    assert result.kind is Kind.UNMATCHED


class FakeIMAP:
    """Just enough of imaplib.IMAP4 to drive IMAPMailbox; real servers run in CI (GreenMail)."""

    def __init__(self, messages: list[bytes], keywords: bool = True) -> None:
        self.messages = {str(i + 1).encode(): m for i, m in enumerate(messages)}
        self.flags: dict[bytes, set[str]] = {uid: set() for uid in self.messages}
        self.keywords = keywords
        self.calls: list[tuple[Any, ...]] = []
        self.closed = False

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        self.calls.append(("login", user))
        return "OK", [b"logged in"]

    def select(self, folder: str) -> tuple[str, list[bytes]]:
        self.calls.append(("select", folder))
        return ("OK", [b"1"]) if folder != "Missing" else ("NO", [b"no such folder"])

    def response(self, code: str) -> tuple[str, list[bytes | None]]:
        flags = rb"(\Seen \Answered \*)" if self.keywords else rb"(\Seen \Answered)"
        return code, [flags]

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        self.calls.append((command, *args))
        if command == "SEARCH":
            flag = KEYWORD if args[1] == "UNKEYWORD" else "\\Seen"
            uids = [u for u in self.messages if flag not in self.flags[u]]
            return "OK", [b" ".join(uids)]
        if command == "FETCH":
            if args[0] == b"9":
                return "NO", [b"gone"]
            return "OK", [(b"1 (UID 1 BODY[] {10}", self.messages[args[0]]), b")"]
        if command == "STORE":
            uid = args[0].encode()
            if uid == b"8":
                return "NO", [b"read only"]
            self.flags[uid].add(args[2].strip("()"))
            return "OK", [b""]
        raise AssertionError(command)

    def close(self) -> None:
        self.closed = True

    def logout(self) -> None:
        self.calls.append(("logout",))


def test_process_inbox_updates_leads(crm: CRM) -> None:
    other = scored("acme.test", "sales@acme.test")
    crm.save_scored(other)
    crm.record_sent(
        "appr2",
        Email(to="sales@acme.test", subject="Hi", body="B", lead_domain="acme.test"),
        "<acme@example.dev>",
    )
    fake = FakeIMAP(
        [
            inbound(),
            dsn("sales@acme.test", "failed", "5.1.1", "<acme@example.dev>"),
            inbound(subject="Automatic reply: away"),
            inbound(sender="who@else.test", in_reply_to=None),
        ]
    )
    with IMAPMailbox(
        "imap.test", "jordan", "pw", folder="Sales Replies", connect=lambda: fake
    ) as box:
        report = process_inbox(box, crm)
    assert report.counts == {"reply": 1, "bounce": 1, "auto_reply": 1, "unmatched": 1}
    assert report.unmatched and "who@else.test" in report.unmatched[0]
    assert crm.status("northwind.test") is LeadStatus.REPLIED
    assert crm.status("acme.test") is LeadStatus.BOUNCED and crm.suppressed("sales@acme.test")
    assert ("select", '"Sales Replies"') in fake.calls and fake.closed
    assert all(KEYWORD in f for f in fake.flags.values())
    with IMAPMailbox("imap.test", "jordan", "pw", connect=lambda: fake) as box:
        assert process_inbox(box, crm).counts == {}  # already processed


def test_reply_never_reopens_an_unsubscribed_lead(crm: CRM) -> None:
    fake = FakeIMAP([inbound(subject="unsubscribe"), inbound()])
    with IMAPMailbox("imap.test", "j", "pw", connect=lambda: fake) as box:
        process_inbox(box, crm)
    assert crm.status("northwind.test") is LeadStatus.UNSUBSCRIBED


def test_mailbox_without_keywords_uses_seen(crm: CRM) -> None:
    fake = FakeIMAP([inbound()], keywords=False)
    with IMAPMailbox("imap.test", "j", "pw", connect=lambda: fake) as box:
        assert not box.keywords
        process_inbox(box, crm)
    assert fake.flags[b"1"] == {"\\Seen"}
    assert ("SEARCH", None, "UNSEEN") in fake.calls


def test_mailbox_errors(crm: CRM) -> None:
    import imaplib

    with pytest.raises(imaplib.IMAP4.error, match="folder"):
        IMAPMailbox("h", "u", "p", folder="Missing", connect=lambda: FakeIMAP([])).__enter__()
    fake = FakeIMAP([])
    fake.messages = {b"9": inbound(), b"8": inbound()}
    fake.flags = {b"9": set(), b"8": set()}
    with (
        IMAPMailbox("h", "u", "p", connect=lambda: fake) as box,
        pytest.raises(imaplib.IMAP4.error, match="could not mark"),
    ):
        process_inbox(box, crm)
    with pytest.raises(ValueError, match="security"):
        IMAPMailbox("h", "u", "p", security="tls")  # type: ignore[arg-type]
    assert IMAPMailbox("h", "u", "p", security="starttls").port == 143


@pytest.mark.skipif(not os.environ.get("GREENMAIL_HOST"), reason="GREENMAIL_HOST not set")
def test_greenmail_round_trip() -> None:
    """Send through a real SMTP server, then read the reply and a bounce back over IMAP."""
    host = os.environ["GREENMAIL_HOST"]
    deadline = time.monotonic() + 60
    while True:  # the service container may still be starting
        try:
            socket.create_connection((host, 3143), timeout=2).close()
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)
    smtp = SMTPTransport(host, int(os.environ.get("GREENMAIL_SMTP_PORT", "3025")), security="none")
    crm, approvals = CRM(), ApprovalStore()
    crm.save_scored(scored("greenmail-lead.test", "pat@greenmail-lead.test"))
    email = Email(
        to="pat@greenmail-lead.test",
        subject="Hello",
        body="Body",
        lead_domain="greenmail-lead.test",
    )
    request = approvals.request("outreach_email", "step 0", email)
    approvals.decide(request.id, approved=True, by="ar")
    assert send_due(approvals, crm, smtp, SENDER).sent == [request.id]
    sent = crm.history("greenmail-lead.test")[0]

    reply = EmailMessage()
    reply["From"] = "pat@greenmail-lead.test"
    reply["To"] = SENDER.email
    reply["Subject"] = "Re: Hello"
    reply["In-Reply-To"] = sent["message_id"]
    reply.set_content("Interested, call me.")
    smtp.send(reply)
    bounce = dsn("pat@greenmail-lead.test", "failed", "5.1.1", sent["message_id"])
    with smtplib.SMTP(host, int(os.environ.get("GREENMAIL_SMTP_PORT", "3025"))) as relay:
        relay.sendmail("mailer-daemon@greenmail.test", [SENDER.email], bounce)

    mailbox = IMAPMailbox(
        host,
        SENDER.email,
        "any",
        port=int(os.environ.get("GREENMAIL_IMAP_PORT", "3143")),
        security="none",
    )
    with mailbox as box:
        report = process_inbox(box, crm)
    assert report.counts.get("reply") == 1 and report.counts.get("bounce") == 1
    assert crm.status("greenmail-lead.test") is LeadStatus.BOUNCED
    with mailbox as box:
        assert process_inbox(box, crm).counts == {}
    crm.close()
    approvals.close()


# ---------------------------------------------------------------- HubSpot

HS = "https://api.hubapi.com"


@respx.mock
async def test_hubspot_sync_is_idempotent(engine: Engine) -> None:
    crm = CRM(engine)
    sent_lead(crm)
    crm.save_scored(scored("nocontact.test", None))
    search_company = respx.post(f"{HS}/crm/v3/objects/companies/search").mock(
        side_effect=[
            httpx.Response(200, json={"total": 0, "results": []}),
            httpx.Response(200, json={"total": 1, "results": [{"id": "77"}]}),
        ]
    )
    create_company = respx.post(f"{HS}/crm/v3/objects/companies").mock(
        return_value=httpx.Response(201, json={"id": "11"})
    )
    respx.post(f"{HS}/crm/v3/objects/contacts/search").mock(
        return_value=httpx.Response(200, json={"total": 1, "results": [{"id": "22"}]})
    )
    associate = respx.put(url__regex=rf"{HS}/crm/v4/objects/.*/associations/default/.*").mock(
        return_value=httpx.Response(200, json={"status": "COMPLETE"})
    )
    notes = respx.post(f"{HS}/crm/v3/objects/notes").mock(
        side_effect=[httpx.Response(201, json={"id": f"n{i}"}) for i in range(10)]
    )
    status = respx.patch(f"{HS}/crm/v3/objects/contacts/22").mock(
        return_value=httpx.Response(200, json={"id": "22"})
    )
    hubspot = HubSpot("pat-token")
    report = await sync(hubspot, crm)
    assert (report.companies, report.statuses, report.notes, report.errors) == (2, 1, 1, [])
    assert create_company.call_count == 1 and search_company.call_count == 2
    body = json.loads(create_company.calls[0].request.content)
    assert body == {"properties": {"name": "Northwind", "domain": "nocontact.test"}}
    assert json.loads(status.calls[0].request.content) == {
        "properties": {"hs_lead_status": "ATTEMPTED_TO_CONTACT"}
    }
    paths = {c.request.url.path for c in associate.calls}
    assert "/crm/v4/objects/contact/22/associations/default/company/77" in paths
    email_note = json.loads(notes.calls[-1].request.content)["properties"]
    assert email_note["hs_note_body"].startswith(
        "Outreach first email sent to hello@northwind.test"
    )
    assert notes.calls[0].request.headers["authorization"] == "Bearer pat-token"

    calls = len(respx.calls)
    again = await sync(hubspot, crm)
    assert (again.companies, again.statuses, again.notes) == (0, 0, 0)
    assert len(respx.calls) == calls

    crm.set_status("northwind.test", LeadStatus.REPLIED)
    assert (await sync(hubspot, crm)).statuses == 1
    assert (
        json.loads(status.calls[-1].request.content)["properties"]["hs_lead_status"] == "CONNECTED"
    )
    await hubspot.aclose()
    crm.close()


@respx.mock
async def test_hubspot_errors_are_reported_and_rate_limits_retried() -> None:
    crm = CRM()
    sent_lead(crm)
    respx.post(f"{HS}/crm/v3/objects/companies/search").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}, json={"category": "RATE_LIMITS"}),
            httpx.Response(200, json={"results": []}),
        ]
    )
    respx.post(f"{HS}/crm/v3/objects/companies").mock(
        return_value=httpx.Response(400, json={"message": "Property values were not valid"})
    )
    async with httpx.AsyncClient() as client:
        report = await sync(HubSpot("t", client=client), crm)
    assert report.companies == 0 and "HTTP 400" in report.errors[0]
    crm.close()


@respx.mock
async def test_hubspot_status_and_note_failures_do_not_stop_the_sync() -> None:
    crm = CRM()
    sent_lead(crm)
    crm.set_hubspot_ids("northwind.test", "11", "22")
    respx.patch(f"{HS}/crm/v3/objects/contacts/22").mock(return_value=httpx.Response(404))
    respx.post(f"{HS}/crm/v3/objects/notes").mock(return_value=httpx.Response(403))
    report = await sync(HubSpot("t", max_retries=0), crm)
    assert len(report.errors) == 2 and report.statuses == report.notes == 0
    crm.close()


@respx.mock
async def test_hubspot_never_creates_twice_after_a_timeout() -> None:
    """A create that timed out may already exist in HubSpot, so it is not sent again."""
    crm = CRM()
    sent_lead(crm)
    respx.post(f"{HS}/crm/v3/objects/companies/search").mock(
        side_effect=[httpx.ReadTimeout("slow"), httpx.Response(200, json={"results": []})]
    )
    create = respx.post(f"{HS}/crm/v3/objects/companies").mock(
        side_effect=httpx.ReadTimeout("slow")
    )
    async with httpx.AsyncClient() as client:
        report = await sync(HubSpot("t", client=client), crm)
    assert create.call_count == 1 and "may have been applied" in report.errors[0]
    crm.close()


def test_hubspot_needs_a_token() -> None:
    with pytest.raises(ValueError):
        HubSpot("")


# ---------------------------------------------------------------- Brave


@respx.mock
async def test_brave_retries_rate_limits_then_fails_fast_on_bad_key() -> None:
    route = respx.get(BraveSearch.URL).mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(200, json={"web": {"results": [{"url": "https://a.test"}]}}),
            httpx.Response(401, json={"error": "bad key"}),
        ]
    )
    search = BraveSearch("k")
    assert [r.url for r in await search.search("q")] == ["https://a.test"]
    with pytest.raises(IntegrationError, match="401"):
        await search.search("q")
    assert route.call_count == 3


async def test_one_bad_message_does_not_block_the_inbox() -> None:
    from lead_research.crm import CRM
    from lead_research.inbox import process_inbox

    class Box:
        marked: list[str] = []

        def unprocessed(self):  # type: ignore[no-untyped-def]
            yield "1", b"not an email at all \xff\xfe"
            yield "2", b"From: someone@x.test\r\nSubject: hello\r\n\r\nhi"

        def mark_processed(self, uid: str) -> None:
            self.marked.append(uid)

    crm = CRM()

    def broken(raw: bytes, crm: CRM) -> object:
        if b"not an email" in raw:
            raise ValueError("cannot parse")
        return original(raw, crm)

    import lead_research.inbox as inbox

    original = inbox.classify
    inbox.classify = broken  # type: ignore[assignment]
    try:
        report = process_inbox(Box(), crm)
    finally:
        inbox.classify = original
        crm.close()
    assert report.errors == {"1": "ValueError: cannot parse"}
    assert Box.marked == ["2"] and report.counts == {"unmatched": 1}
