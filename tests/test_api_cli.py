"""The approvals screen, the read API, settings from the environment and the new commands."""

import base64
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from lead_research import api, cli, settings
from lead_research.crm import CRM
from lead_research.hubspot import HubSpot
from lead_research.inbox import IMAPMailbox
from lead_research.models import CompanyProfile, Email, LeadStatus, Scored
from lead_research.outbox import OutboxDir, SMTPTransport
from teamcore import ApprovalStatus, ApprovalStore, MemoryRateLimiter
from teamcore.web import Reviewers

TOKEN = "ar-review-token-123456"
API = "api-token-abcdefghijklmnop"


@pytest.fixture
def stores() -> Iterator[tuple[CRM, ApprovalStore]]:
    crm, approvals = CRM(), ApprovalStore()
    profile = CompanyProfile(
        name="Northwind", domain="northwind.test", summary="s", contact_email="hello@northwind.test"
    )
    crm.save_scored(
        Scored(profile=profile, score=81, breakdown=[], explanation="fits", qualified=True)
    )
    yield crm, approvals
    crm.close()
    approvals.close()


def client(stores: tuple[CRM, ApprovalStore], api_token: str | None = API) -> TestClient:
    crm, approvals = stores
    app = api.create_app(
        crm, approvals, Reviewers({"ar": TOKEN}), api_token, MemoryRateLimiter(100, 60)
    )
    return TestClient(app)


def basic(name: str = "ar", token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{name}:{token}".encode()).decode()}


def test_review_screen_shows_the_exact_email(stores: tuple[CRM, ApprovalStore]) -> None:
    _, approvals = stores
    email = Email(
        to="hello@northwind.test",
        subject="Quick idea",
        body="Hi <Pat>",
        lead_domain="northwind.test",
        sequence_step=1,
        send_after_days=4,
    )
    request = approvals.request("outreach_email", "Northwind follow-up", email)
    approvals.request("other_kind", "not shown here", {"x": 1})
    http = client(stores)
    assert http.get("/approvals").status_code == 401
    page = http.get(f"/approvals/{request.id}", headers=basic())
    assert page.status_code == 200
    assert "hello@northwind.test" in page.text and "Hi &lt;Pat&gt;" in page.text
    assert "follow-up 1, 4 days after the first" in page.text
    listing = http.get("/approvals", headers=basic()).text
    assert "Northwind follow-up" in listing and "not shown here" not in listing
    form = re.search(r"name='csrf' value='([0-9a-f]+)'", page.text)
    assert form is not None
    decided = http.post(
        f"/approvals/{request.id}/decision",
        headers={**basic(), "Origin": "http://testserver"},
        data={"decision": "approve", "csrf": form.group(1)},
        follow_redirects=False,
    )
    assert decided.status_code == 303
    assert approvals.get(request.id).status is ApprovalStatus.APPROVED


def test_json_decisions_and_leads(stores: tuple[CRM, ApprovalStore]) -> None:
    _, approvals = stores
    email = Email(to="a@b.test", subject="s", body="b", lead_domain="b.test")
    request = approvals.request("outreach_email", "s", email)
    http = client(stores)
    bearer = {"Authorization": f"Bearer {TOKEN}"}
    pending = http.get("/api/approvals", headers=bearer).json()
    assert [r["id"] for r in pending] == [request.id]
    rejected = http.post(
        f"/api/approvals/{request.id}/decision", headers=bearer, json={"approved": False}
    )
    assert rejected.status_code == 200
    assert approvals.get(request.id).status is ApprovalStatus.REJECTED
    assert http.get("/leads").status_code == 401
    leads = http.get("/leads", headers={"Authorization": f"Bearer {API}"}).json()
    assert leads[0]["domain"] == "northwind.test" and leads[0]["explanation"] == "fits"
    assert http.get("/readyz").json()["ready"] is True
    assert client(stores, api_token=None).get("/leads").status_code == 200
    paged = http.get("/leads?limit=1&offset=1", headers={"Authorization": f"Bearer {API}"})
    assert paged.status_code == 200 and paged.json() == []
    assert http.get("/leads?limit=0", headers={"Authorization": f"Bearer {API}"}).status_code == 422


def test_app_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("LEADS_DB", str(tmp_path / "leads.db"))
    monkeypatch.delenv("APPROVERS", raising=False)
    with pytest.raises(RuntimeError, match="APPROVERS"):
        api.app_from_env()
    monkeypatch.setenv("APPROVERS", f"ar:{TOKEN}")
    monkeypatch.delenv("LEADS_API_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="LEADS_API_TOKEN"):
        api.app_from_env()
    monkeypatch.setenv("LEADS_API_TOKEN", API)
    with TestClient(api.app_from_env()) as http:
        assert http.get("/healthz").status_code == 200
        assert http.get("/leads", headers={"Authorization": f"Bearer {API}"}).json() == []


def test_settings_from_environment(tmp_path: Path) -> None:
    secret_file = tmp_path / "pw"
    secret_file.write_text("from-file\n")
    env = {
        "SMTP_HOST": "smtp.test",
        "SMTP_SECURITY": "ssl",
        "SMTP_USERNAME": "u",
        "SMTP_PASSWORD_FILE": str(secret_file),
        "IMAP_HOST": "imap.test",
        "IMAP_USERNAME": "u",
        "IMAP_PASSWORD": "p",
        "IMAP_SECURITY": "starttls",
        "IMAP_FOLDER": "Replies",
        "HUBSPOT_TOKEN": "t",
    }
    smtp = settings.smtp(env)
    assert (smtp.port, smtp.security, smtp.password) == (465, "ssl", "from-file")
    assert isinstance(settings.transport(True, tmp_path, env), SMTPTransport)
    assert isinstance(settings.transport(False, tmp_path / "out", env), OutboxDir)
    box = settings.imap(env)
    assert (box.port, box.folder, box.security) == (143, "Replies", "starttls")
    assert isinstance(settings.hubspot(env), HubSpot)
    for build in (settings.smtp, settings.imap, settings.hubspot):
        with pytest.raises(SystemExit):
            build({})
    assert settings.database({"DATABASE_URL": "postgresql://x/y"}) == "postgresql://x/y"
    assert settings.database({"LEADS_DB": str(tmp_path / "a" / "b.db")}).endswith("b.db")
    assert (tmp_path / "a").is_dir()
    settings.engine({"LEADS_DB": str(tmp_path / "c.db")}).dispose()


class FakeMailbox:
    def __init__(self, messages: list[bytes]) -> None:
        self.messages = messages
        self.done: list[str] = []

    def __enter__(self) -> "FakeMailbox":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def unprocessed(self) -> Iterator[tuple[str, bytes]]:
        yield from ((str(i), m) for i, m in enumerate(self.messages))

    def mark_processed(self, uid: str) -> None:
        self.done.append(uid)


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("LEADS_DB", str(tmp_path / "leads.db"))
    monkeypatch.setattr(cli, "VAR", tmp_path)
    return tmp_path


def test_cli_inbox(cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    raw = (
        b"From: someone@else.test\r\nTo: jordan@example.dev\r\n"
        b"Subject: hello?\r\n\r\nwho are you\r\n"
    )
    box = FakeMailbox([raw])
    monkeypatch.setattr(settings, "imap", lambda: box)
    assert cli.main(["inbox"]) == 0
    out = capsys.readouterr().out
    assert "unmatched=1" in out and "needs a person: someone@else.test" in out
    assert box.done == ["0"]
    box.messages = []
    assert cli.main(["inbox"]) == 0
    assert "no new mail" in capsys.readouterr().out


@respx.mock
def test_cli_hubspot_sync(cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    crm = CRM(cli_env / "leads.db")
    profile = CompanyProfile(name="N", domain="n.test", summary="s")
    crm.save_scored(
        Scored(profile=profile, score=70, breakdown=[], explanation="e", qualified=True)
    )
    crm.close()
    monkeypatch.setattr(settings, "hubspot", lambda: HubSpot("t", max_retries=0))
    respx.post("https://api.hubapi.com/crm/v3/objects/companies/search").mock(
        return_value=httpx.Response(401, json={"message": "expired token"})
    )
    assert cli.main(["hubspot-sync"]) == 1
    captured = capsys.readouterr()
    assert "companies 0" in captured.out and "401" in captured.err


def test_cli_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    seen: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    assert cli.main(["serve", "--workers", "3"]) == 0
    assert seen["app"] == "lead_research.api:app_from_env" and seen["workers"] == 3
    assert seen["factory"] is True


def test_cli_search_needs_a_key(cli_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEADS_USER_AGENT", "TestBot/1.0 (+https://example.dev/bot)")
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    campaign = Path(__file__).resolve().parents[1] / "examples" / "campaign.toml"
    with pytest.raises(SystemExit, match="BRAVE_API_KEY"):
        cli.main(["run", str(campaign), "--search"])


def test_imap_status_is_a_lead_status() -> None:
    assert LeadStatus("bounced") is LeadStatus.BOUNCED
    assert IMAPMailbox("h", "u", "p").port == 993
