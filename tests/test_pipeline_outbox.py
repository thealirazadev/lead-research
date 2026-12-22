import json
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from pathlib import Path

import pytest
from sqlalchemy import text

from lead_research import cli
from lead_research.crm import CRM
from lead_research.discovery import SearchResult, StaticSearch
from lead_research.evaluation import ICP_, SENDER, THRESHOLDS, evaluate
from lead_research.models import CompanyProfile, Email, Judgement, LeadStatus, OutreachDraft
from lead_research.outbox import OutboxDir, build_message, send_due
from lead_research.pipeline import LeadResearch, draft_problems, emails_for, score
from lead_research.web import StaticFetcher
from teamcore import ApprovalStatus, ApprovalStore, BudgetExceeded, NotApproved, ScriptedLLM

CASES = Path(__file__).resolve().parents[1] / "evals" / "cases.jsonl"


def case(case_id: str) -> dict:  # type: ignore[type-arg]
    for line in CASES.read_text().splitlines():
        data = json.loads(line)
        if data["id"] == case_id:
            return data  # type: ignore[no-any-return]
    raise KeyError(case_id)


@pytest.fixture
def stores():  # type: ignore[no-untyped-def]
    crm, approvals = CRM(), ApprovalStore()
    yield crm, approvals
    crm.close()
    approvals.close()


async def test_offline_evals_pass() -> None:
    report = await evaluate()
    assert report.failures(THRESHOLDS) == [], report.render()


async def test_discover_keeps_only_real_results(stores) -> None:  # type: ignore[no-untyped-def]
    crm, approvals = stores
    data = case("qualified-with-draft")["input"]
    search = StaticSearch(
        {"shopify ceramics": [SearchResult("Northwind", "https://northwind.test/", "ceramics")]}
    )
    llm = ScriptedLLM(
        {
            "query_plan": [{"queries": ["shopify ceramics"]}],
            "prospect": [
                {
                    "companies": [
                        {"name": "Northwind", "url": "https://northwind.test/"},
                        {"name": "Invented", "url": "https://invented.test/"},
                    ]
                }
            ],
            **{k: list(v) for k, v in data["mock"].items()},
        }
    )
    research = LeadResearch(llm, StaticFetcher(data["pages"]), crm, approvals, search=search)
    report = await research.run(ICP_, SENDER)
    assert report.candidates == 1 and report.profiled == ["northwind.test"]
    assert len(approvals.list_requests("outreach_email", ApprovalStatus.PENDING)) == 2
    # A second run skips leads already in the CRM.
    again = await LeadResearch(ScriptedLLM({}), StaticFetcher({}), crm, approvals).run(
        ICP_, SENDER, research_seeds(data)
    )
    assert again.skipped == {"northwind.test": "already in CRM"}


def research_seeds(data: dict):  # type: ignore[no-untyped-def,type-arg]
    from lead_research.models import Candidate

    return [Candidate.model_validate(data["candidate"])]


async def test_a_search_outage_still_researches_the_seeds(stores) -> None:  # type: ignore[no-untyped-def]
    from teamcore import IntegrationError

    class Down:
        async def search(self, query: str, count: int = 10) -> list[SearchResult]:
            raise IntegrationError("brave", "HTTP 503")

    crm, approvals = stores
    data = case("qualified-with-draft")["input"]
    script = {"query_plan": [{"queries": ["x"]}], **{k: list(v) for k, v in data["mock"].items()}}
    research = LeadResearch(
        ScriptedLLM(script), StaticFetcher(data["pages"]), crm, approvals, search=Down()
    )
    report = await research.run(ICP_, SENDER, research_seeds(data))
    assert report.search_error and "503" in report.search_error
    assert report.profiled == ["northwind.test"]


async def test_empty_search_and_exclusions(stores) -> None:  # type: ignore[no-untyped-def]
    crm, approvals = stores
    llm = ScriptedLLM({"query_plan": [{"queries": ["x"]}]})
    research = LeadResearch(llm, StaticFetcher({}), crm, approvals, search=StaticSearch({}))
    icp = ICP_.model_copy(update={"exclude_domains": ["northwind.test"]})
    data = case("qualified-with-draft")["input"]
    report = await research.run(icp, SENDER, research_seeds(data))
    assert report.candidates == 0


@pytest.mark.parametrize(
    "written", ["www.northwind.test", "https://Northwind.test/", "  NORTHWIND.TEST "]
)
async def test_exclusions_match_however_the_domain_is_written(stores, written: str) -> None:  # type: ignore[no-untyped-def]
    crm, approvals = stores
    research = LeadResearch(ScriptedLLM({}), StaticFetcher({}), crm, approvals)
    icp = ICP_.model_copy(update={"exclude_domains": [written]})
    report = await research.run(icp, SENDER, research_seeds(case("qualified-with-draft")["input"]))
    assert report.candidates == 0 and report.skipped == {}


async def test_fetch_failure_and_budget_are_reported(stores) -> None:  # type: ignore[no-untyped-def]
    crm, approvals = stores
    data = case("qualified-with-draft")["input"]
    report = await LeadResearch(ScriptedLLM({}), StaticFetcher({}), crm, approvals).run(
        ICP_, SENDER, research_seeds(data)
    )
    assert "404" in report.skipped["northwind.test"]
    fresh = CRM()
    tight = LeadResearch(
        ScriptedLLM(data["mock"]), StaticFetcher(data["pages"]), fresh, approvals, max_model_calls=1
    )
    report = await tight.run(ICP_, SENDER, research_seeds(data))
    fresh.close()
    assert "limit" in report.skipped["northwind.test"]


async def test_suppressed_contact_gets_no_draft(stores) -> None:  # type: ignore[no-untyped-def]
    crm, approvals = stores
    crm.suppress("hello@northwind.test", "asked")
    data = case("qualified-with-draft")["input"]
    research = LeadResearch(
        ScriptedLLM({k: list(v) for k, v in data["mock"].items()}),
        StaticFetcher(data["pages"]),
        crm,
        approvals,
    )
    report = await research.run(ICP_, SENDER, research_seeds(data))
    assert report.skipped["northwind.test"] == "contact is on the suppression list"


def test_a_contact_written_on_the_page_counts_as_published() -> None:
    from lead_research.pipeline import verify_profile
    from lead_research.web import Page

    page = Page("https://northwind.test/contact", "<p>Write to hello@northwind.test.</p>")
    profile = CompanyProfile(
        name="N", domain="x", summary="s", contact_email="Hello@northwind.test"
    )
    assert verify_profile(profile, [page], "northwind.test").contact_email == "hello@northwind.test"
    other = profile.model_copy(update={"contact_email": "sales@northwind.test"})
    assert verify_profile(other, [page], "northwind.test").contact_email is None  # not on a page


def test_score_weights_and_required() -> None:
    profile = CompanyProfile(name="n", domain="n.test", summary="s")
    judgement = Judgement(results=[], explanation="e")
    scored = score(ICP_, profile, judgement)
    assert scored.score == 0 and scored.disqualified_by == "uses_shopify" and not scored.qualified


def test_draft_problems() -> None:
    good = OutreachDraft(subject="s", body="short body", follow_ups=[])
    assert draft_problems(good) == []
    bad = OutreachDraft.model_validate(
        {
            "subject": "Hi {{first_name}}",
            "body": " ".join(["word"] * 170),
            "follow_ups": [
                {"days_after": 5, "body": "x"},
                {"days_after": 3, "body": "see http://x.test"},
            ],
        }
    )
    problems = draft_problems(bad)
    assert any("placeholder" in p for p in problems) and any("link" in p for p in problems)
    assert draft_problems(OutreachDraft(subject="Hi\nBcc: x@y.test", body="b")) == [
        "subject has a line break"
    ]
    assert any("160" in p for p in problems) and any("increasing" in p for p in problems)


def _queue(approvals: ApprovalStore, crm: CRM) -> list[str]:
    draft = OutreachDraft.model_validate(
        {"subject": "Hello", "body": "Body", "follow_ups": [{"days_after": 3, "body": "Nudge"}]}
    )
    emails = emails_for(draft, SENDER, "hello@northwind.test", "northwind.test")
    assert "123 Example Street" in emails[0].body and "unsubscribe" in emails[0].body
    return [approvals.request("outreach_email", f"step {e.sequence_step}", e).id for e in emails]


def test_send_due_only_sends_approved_once(stores, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    crm, approvals = stores
    first, follow = _queue(approvals, crm)
    outbox = OutboxDir(tmp_path / "out")
    now = datetime.now(UTC)
    assert send_due(approvals, crm, outbox, SENDER, now=now).sent == []  # nothing approved
    approvals.decide(first, approved=True, by="ar")
    approvals.decide(follow, approved=True, by="ar")
    report = send_due(approvals, crm, outbox, SENDER, now=now)
    assert report.sent == [first] and report.held[follow] == "follow-up not due yet"
    assert crm.history("northwind.test")[0]["approval_id"] == first
    assert len(list((tmp_path / "out").glob("*.eml"))) == 1
    later = send_due(approvals, crm, outbox, SENDER, now=now + timedelta(days=4))
    assert later.sent == [follow]
    first_id, follow_id = (m["message_id"] for m in crm.history("northwind.test"))
    sent = [message_from_bytes(f.read_bytes()) for f in sorted((tmp_path / "out").glob("*.eml"))]
    follow_up = next(m for m in sent if m["Message-ID"] == follow_id)
    assert follow_up["In-Reply-To"] == first_id and follow_up["References"] == first_id
    assert next(m for m in sent if m["Message-ID"] == first_id)["In-Reply-To"] is None
    assert send_due(approvals, crm, outbox, SENDER, now=now + timedelta(days=5)).sent == []


def test_send_due_holds(stores, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    crm, approvals = stores
    first, _ = _queue(approvals, crm)
    approvals.decide(first, approved=True, by="ar")
    outbox = OutboxDir(tmp_path)
    assert "cap" in send_due(approvals, crm, outbox, SENDER, daily_cap=0).held[first]
    crm.suppress("HELLO@northwind.test", "asked")
    assert send_due(approvals, crm, outbox, SENDER).held[first] == "recipient is suppressed"


def test_replied_lead_gets_no_follow_up(stores, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    crm, approvals = stores
    from lead_research.models import Scored

    crm.save_scored(
        Scored(
            profile=CompanyProfile(name="N", domain="northwind.test", summary="s"),
            score=80,
            breakdown=[],
            explanation="e",
            qualified=True,
        )
    )
    crm.set_status("northwind.test", LeadStatus.REPLIED)
    first, _ = _queue(approvals, crm)
    approvals.decide(first, approved=True, by="ar")
    assert send_due(approvals, crm, OutboxDir(tmp_path), SENDER).held[first] == "lead is replied"


def test_tampered_payload_is_not_sent(stores, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    crm, approvals = stores
    first, _ = _queue(approvals, crm)
    approvals.decide(first, approved=True, by="ar")
    payload = {**approvals.get(first).payload, "body": "changed"}
    with approvals.engine.begin() as conn:  # someone edits the stored draft after approval
        conn.execute(
            text("UPDATE approvals SET payload = :p WHERE id = :id"),
            {"p": json.dumps(payload), "id": first},
        )
    report = send_due(approvals, crm, OutboxDir(tmp_path), SENDER)
    assert "different payload" in report.held[first]
    with pytest.raises(NotApproved):
        approvals.consume(first, Email.model_validate(approvals.get(first).payload))


def test_message_headers() -> None:
    email = Email(to="a@b.test", subject="s", body="b", lead_domain="b.test")
    message = build_message(email, SENDER)
    assert message["List-Unsubscribe"] == "<mailto:jordan@example.dev?subject=unsubscribe>"


def test_crm_export_escapes_formulas(stores) -> None:  # type: ignore[no-untyped-def]
    crm, _ = stores
    from lead_research.models import Scored

    crm.save_scored(
        Scored(
            profile=CompanyProfile(name="=HYPERLINK(1)", domain="x.test", summary="s"),
            score=10,
            breakdown=[],
            explanation="-bad",
            qualified=False,
        )
    )
    csv = crm.export_csv()
    assert "'=HYPERLINK(1)" in csv and "'-bad" in csv
    assert crm.leads()[0]["status"] == "disqualified"


def test_cli_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LEADS_DB", str(tmp_path / "leads.db"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(cli, "VAR", tmp_path)
    campaign = Path(__file__).resolve().parents[1] / "examples" / "campaign.toml"
    with ApprovalStore(tmp_path / "leads.db") as approvals:
        draft = OutreachDraft(subject="Hello", body="Body", follow_ups=[])
        (email,) = emails_for(draft, SENDER, "hello@northwind.test", "northwind.test")
        request = approvals.request("outreach_email", "step 0", email)
    assert cli.main(["review"]) == 0
    assert "hello@northwind.test" in capsys.readouterr().out
    assert cli.main(["send", str(campaign)]) == 0
    assert "sent 0" in capsys.readouterr().out
    assert cli.main(["approve", request.id, "--by", "ar"]) == 0
    assert cli.main(["send", str(campaign)]) == 0
    assert "sent 1" in capsys.readouterr().out
    assert len(list((tmp_path / "outbox").glob("*.eml"))) == 1
    assert cli.main(["suppress", "x@y.test"]) == 0
    assert cli.main(["replied", "northwind.test"]) == 0
    assert cli.main(["export"]) == 0
    assert "domain,name" in capsys.readouterr().out
    with ApprovalStore(tmp_path / "leads.db") as approvals:
        other = approvals.request("outreach_email", "x", email).id
    assert cli.main(["reject", other, "--by", "ar", "--note", "tone"]) == 0
    monkeypatch.delenv("LEADS_USER_AGENT", raising=False)
    with pytest.raises(SystemExit):
        cli.main(["run", str(campaign)])
    assert cli.main(["eval"]) == 0


def test_budget_error_type() -> None:
    assert issubclass(BudgetExceeded, Exception)


def test_cli_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from lead_research.models import Scored
    from lead_research.pipeline import RunReport

    monkeypatch.setenv("LEADS_DB", str(tmp_path / "leads.db"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(cli, "VAR", tmp_path)
    monkeypatch.setenv("LEADS_USER_AGENT", "TestBot/1.0 (+https://example.dev/bot)")
    monkeypatch.setenv("BRAVE_API_KEY", "k")
    seen: dict[str, object] = {}

    class FakeResearch:
        def __init__(self, *args: object, search: object = None, **kwargs: object) -> None:
            seen["search"] = search

        async def run(self, icp: object, sender: object, seeds: list[object]) -> RunReport:
            seen["seeds"] = seeds
            profile = CompanyProfile(name="N", domain="n.test", summary="s")
            return RunReport(
                candidates=1,
                scored=[
                    Scored(
                        profile=profile, score=90, breakdown=[], explanation="fit", qualified=True
                    )
                ],
                approvals=["a1"],
                skipped={"m.test": "404"},
            )

    monkeypatch.setattr(cli, "LeadResearch", FakeResearch)
    seeds = tmp_path / "seeds.txt"
    seeds.write_text("n.test\n")
    campaign = Path(__file__).resolve().parents[1] / "examples" / "campaign.toml"
    assert cli.main(["run", str(campaign), "--seeds", str(seeds), "--search"]) == 0
    out = capsys.readouterr().out
    assert "QUALIFIED" in out and "skipped m.test" in out and "1 drafts" in out
    assert seen["search"] is not None and len(seen["seeds"]) == 1  # type: ignore[arg-type]


def test_a_failed_send_is_reported_and_the_batch_goes_on(stores, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    import smtplib

    crm, approvals = stores
    first, _ = _queue(approvals, crm)
    other = approvals.request(
        "outreach_email",
        "other",
        Email(to="hi@other.test", subject="s", body="b", lead_domain="other.test"),
    ).id
    for request_id in (first, other):
        approvals.decide(request_id, approved=True, by="ar")

    class Flaky:
        sent: list[str] = []

        def send(self, message) -> None:  # type: ignore[no-untyped-def]
            if message["To"] == "hello@northwind.test":
                raise smtplib.SMTPRecipientsRefused({"hello@northwind.test": (550, b"no")})
            self.sent.append(str(message["To"]))

    report = send_due(approvals, crm, Flaky(), SENDER, now=datetime.now(UTC))
    assert report.sent == [other] and Flaky.sent == ["hi@other.test"]
    assert "approve a fresh copy" in report.failed[first]
    assert approvals.get(first).consumed_at is not None  # never sent twice


def test_a_message_that_cannot_be_built_keeps_its_approval(stores, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    crm, approvals = stores
    broken = approvals.request(
        "outreach_email",
        "broken",
        Email(to="hi@a.test", subject="Hi\nBcc: x@y.test", body="b", lead_domain="a.test"),
    ).id
    first, _ = _queue(approvals, crm)
    for request_id in (broken, first):
        approvals.decide(request_id, approved=True, by="ar")
    report = send_due(approvals, crm, OutboxDir(tmp_path), SENDER)
    assert report.sent == [first] and "cannot be built" in report.held[broken]
    assert approvals.get(broken).consumed_at is None


async def test_one_unreachable_site_does_not_stop_the_run(stores) -> None:  # type: ignore[no-untyped-def]
    import httpx

    from lead_research.models import Candidate

    crm, approvals = stores
    data = case("qualified-with-draft")["input"]

    class Mixed(StaticFetcher):
        async def fetch(self, url: str):  # type: ignore[no-untyped-def]
            if "down.test" in url:
                raise httpx.ConnectError("connection refused")
            return await super().fetch(url)

    research = LeadResearch(
        ScriptedLLM({k: list(v) for k, v in data["mock"].items()}),
        Mixed(data["pages"]),
        crm,
        approvals,
        concurrency=2,
    )
    seeds = [Candidate(name="Down", domain="down.test", found_at="seed"), *research_seeds(data)]
    report = await research.run(ICP_, SENDER, seeds)
    assert report.skipped["down.test"].startswith("site unavailable: ConnectError")
    assert report.profiled == ["northwind.test"] and report.approvals
    again = await research.run(ICP_, SENDER, research_seeds(data))
    assert again.skipped["northwind.test"] == "already in CRM"
    with pytest.raises(ValueError):
        LeadResearch(ScriptedLLM({}), StaticFetcher({}), crm, approvals, concurrency=0)
    assert crm.known_domains([]) == set()
