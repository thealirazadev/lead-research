"""The ``lead-research`` command line: run, review, approve, send, inbox, hubspot-sync, serve...

Environment (see .env.example): ``LLM_*`` for the model; ``DATABASE_URL`` (Postgres) or
``LEADS_DB`` (SQLite file, default var/leads.db); ``LEADS_USER_AGENT`` (must include a contact URL
or email); ``BRAVE_API_KEY`` to search; ``SMTP_*`` to send with ``send --smtp``; ``IMAP_*`` for
``inbox``; ``HUBSPOT_TOKEN`` for ``hubspot-sync``; ``APPROVERS`` and ``LEADS_API_TOKEN`` for
``serve``.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from teamcore import (
    ApprovalStatus,
    ApprovalStore,
    JSONLExporter,
    LLMSettings,
    Tracer,
    close,
    configure,
    schema,
    secret,
)

from . import settings
from .campaign import Campaign
from .crm import CRM
from .discovery import BraveSearch, load_seeds
from .hubspot import sync
from .inbox import process_inbox
from .models import Email, LeadStatus
from .outbox import send_due
from .pipeline import LeadResearch, RunReport
from .schema import HISTORIES
from .web import PoliteFetcher

VAR = Path(os.environ.get("LEADS_VAR_DIR", "var"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lead-research")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="prospect, enrich, qualify and draft (sends nothing)")
    run.add_argument("campaign", type=Path)
    run.add_argument("--seeds", type=Path, help="JSON or text list of company domains")
    run.add_argument("--search", action="store_true", help="also search with BRAVE_API_KEY")
    sub.add_parser("review", help="show drafts waiting for approval")
    for name in ("approve", "reject"):
        p = sub.add_parser(name)
        p.add_argument("request_id")
        p.add_argument("--by", required=True, help="your name, recorded with the decision")
        p.add_argument("--note")
    send = sub.add_parser("send", help="send approved emails that are due")
    send.add_argument("campaign", type=Path)
    send.add_argument("--smtp", action="store_true", help="send for real (default: write .eml)")
    send.add_argument("--daily-cap", type=int, default=30)
    for name in ("suppress", "replied"):
        p = sub.add_parser(name)
        p.add_argument("target", help="email for suppress, domain for replied")
    sub.add_parser("inbox", help="read replies, unsubscribes and bounces over IMAP")
    sub.add_parser("hubspot-sync", help="push leads, statuses and sent emails to HubSpot")
    serve = sub.add_parser("serve", help="approvals screen and read API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--workers", type=int, default=1)
    sub.add_parser("export", help="leads as CSV")
    sub.add_parser("eval", help="run the offline eval set")
    schema.add_cli(sub)
    args = parser.parse_args(argv)

    if args.command == "eval":
        from .evaluation import THRESHOLDS, evaluate

        report = asyncio.run(evaluate())
        print(report.render())
        failures = report.failures(THRESHOLDS)
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        return 1 if failures else 0

    if args.command == "serve":
        import uvicorn

        uvicorn.run(
            "lead_research.api:app_from_env",
            factory=True,
            host=args.host,
            port=args.port,
            workers=args.workers,
            proxy_headers=True,
        )
        return 0

    if args.command == "db":
        engine = settings.engine()
        try:
            return schema.run_cli(args, engine, HISTORIES)
        finally:
            engine.dispose()

    configure("lead-research")
    engine = settings.engine()
    crm, approvals = CRM(engine), ApprovalStore(engine)
    VAR.mkdir(parents=True, exist_ok=True)
    tracer = Tracer(JSONLExporter(VAR / "traces.jsonl"), service="lead-research")
    try:
        if args.command == "run":
            return _run(args, crm, approvals, tracer)
        if args.command == "review":
            for r in approvals.list_requests("outreach_email", ApprovalStatus.PENDING):
                email = Email.model_validate(r.payload)
                print(f"== {r.id}  {r.subject}\nTo: {email.to}\nSubject: {email.subject}")
                print(
                    f"(sent {email.send_after_days} days after the first)\n"
                    if email.sequence_step
                    else ""
                )
                print(email.body + "\n")
            return 0
        if args.command in ("approve", "reject"):
            approvals.decide(
                args.request_id, approved=args.command == "approve", by=args.by, note=args.note
            )
            print(f"{args.command}d {args.request_id}")
            return 0
        if args.command == "send":
            campaign = Campaign.load(args.campaign)
            transport = settings.transport(args.smtp, VAR / "outbox")
            sent = send_due(
                approvals, crm, transport, campaign.sender, daily_cap=args.daily_cap, tracer=tracer
            )
            print(f"sent {len(sent.sent)}")
            for request_id, reason in sent.held.items():
                print(f"held {request_id}: {reason}")
            for request_id, reason in sent.failed.items():
                print(f"failed {request_id}: {reason}", file=sys.stderr)
            return 1 if sent.failed else 0
        if args.command == "inbox":
            with settings.imap() as mailbox:
                inbox = process_inbox(mailbox, crm, tracer)
            print(" ".join(f"{k}={v}" for k, v in sorted(inbox.counts.items())) or "no new mail")
            for line in inbox.unmatched:
                print(f"needs a person: {line}")
            for uid, error in inbox.errors.items():
                print(f"could not process message {uid}: {error}", file=sys.stderr)
            return 1 if inbox.errors else 0
        if args.command == "hubspot-sync":
            return asyncio.run(_hubspot(crm, tracer))
        if args.command == "suppress":
            crm.suppress(args.target, "requested")
        elif args.command == "replied":
            crm.set_status(args.target, LeadStatus.REPLIED)
        elif args.command == "export":
            sys.stdout.write(crm.export_csv())
        return 0
    finally:
        crm.close()
        approvals.close()
        engine.dispose()


async def _hubspot(crm: CRM, tracer: Tracer) -> int:
    client = settings.hubspot()
    try:
        report = await sync(client, crm, tracer)
    finally:
        await client.aclose()
    print(f"companies {report.companies}, statuses {report.statuses}, notes {report.notes}")
    for error in report.errors:
        print(f"error {error}", file=sys.stderr)
    return 1 if report.errors else 0


def _run(args: argparse.Namespace, crm: CRM, approvals: ApprovalStore, tracer: Tracer) -> int:
    campaign = Campaign.load(args.campaign)
    user_agent = os.environ.get("LEADS_USER_AGENT", "")
    if not user_agent:
        raise SystemExit("set LEADS_USER_AGENT, e.g. 'AcmeLeadBot/1.0 (+https://acme.dev/bot)'")
    search = None
    if args.search:
        key = secret("BRAVE_API_KEY")
        if not key:
            raise SystemExit("set BRAVE_API_KEY to search, or pass --seeds")
        search = BraveSearch(key)
    fetcher = PoliteFetcher(user_agent)
    llm = LLMSettings.from_env().build()
    research = LeadResearch(llm, fetcher, crm, approvals, search=search, tracer=tracer)
    seeds = load_seeds(args.seeds) if args.seeds else []

    async def go() -> RunReport:
        try:
            return await research.run(campaign.icp, campaign.sender, seeds)
        finally:
            await close(fetcher, llm, search)

    report = asyncio.run(go())
    if report.search_error:
        print(report.search_error, file=sys.stderr)
    for scored in sorted(report.scored, key=lambda s: -s.score):
        mark = "QUALIFIED" if scored.qualified else "no"
        print(f"{scored.score:>3}  {mark:<9} {scored.profile.domain}  {scored.explanation}")
    for domain, reason in report.skipped.items():
        print(f"  skipped {domain}: {reason}")
    print(f"{len(report.approvals)} drafts waiting for approval: run `lead-research review`")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
