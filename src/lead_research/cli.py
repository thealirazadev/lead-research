"""``lead-research run|review|approve|reject|send|suppress|replied|export|eval``.

Environment: ``LLM_*`` for the model, ``LEADS_DB`` (default var/leads.db), ``LEADS_USER_AGENT``
(must include a contact URL or email), ``BRAVE_API_KEY`` to search, ``SMTP_HOST``, ``SMTP_PORT``,
``SMTP_USERNAME``, ``SMTP_PASSWORD`` to send for real with ``send --smtp``.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from teamcore import ApprovalStatus, ApprovalStore, JSONLExporter, LLMSettings, Tracer

from .campaign import Campaign
from .crm import CRM
from .discovery import BraveSearch, load_seeds
from .models import Email, LeadStatus
from .outbox import OutboxDir, SMTPTransport, Transport, send_due
from .pipeline import LeadResearch, RunReport
from .web import PoliteFetcher


def _paths() -> tuple[Path, Path]:
    db = Path(os.environ.get("LEADS_DB", "var/leads.db"))
    return db, db.with_name("approvals.db")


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
    sub.add_parser("export", help="leads as CSV")
    sub.add_parser("eval", help="run the offline eval set")
    args = parser.parse_args(argv)

    if args.command == "eval":
        from .evaluation import THRESHOLDS, evaluate

        report = asyncio.run(evaluate())
        print(report.render())
        failures = report.failures(THRESHOLDS)
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        return 1 if failures else 0

    db, approvals_db = _paths()
    crm, approvals = CRM(db), ApprovalStore(approvals_db)
    tracer = Tracer(JSONLExporter(db.with_name("traces.jsonl")), service="lead-research")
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
            transport: Transport = OutboxDir(db.with_name("outbox"))
            if args.smtp:
                transport = SMTPTransport(
                    os.environ["SMTP_HOST"],
                    int(os.environ.get("SMTP_PORT", "587")),
                    os.environ["SMTP_USERNAME"],
                    os.environ["SMTP_PASSWORD"],
                )
            sent = send_due(
                approvals, crm, transport, campaign.sender, daily_cap=args.daily_cap, tracer=tracer
            )
            print(f"sent {len(sent.sent)}")
            for request_id, reason in sent.held.items():
                print(f"held {request_id}: {reason}")
            return 0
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


def _run(args: argparse.Namespace, crm: CRM, approvals: ApprovalStore, tracer: Tracer) -> int:
    campaign = Campaign.load(args.campaign)
    user_agent = os.environ.get("LEADS_USER_AGENT", "")
    if not user_agent:
        raise SystemExit("set LEADS_USER_AGENT, e.g. 'AcmeLeadBot/1.0 (+https://acme.dev/bot)'")
    search = None
    if args.search:
        search = BraveSearch(os.environ["BRAVE_API_KEY"])
    fetcher = PoliteFetcher(user_agent)
    research = LeadResearch(
        LLMSettings.from_env().build(), fetcher, crm, approvals, search=search, tracer=tracer
    )
    seeds = load_seeds(args.seeds) if args.seeds else []

    async def go() -> RunReport:
        try:
            return await research.run(campaign.icp, campaign.sender, seeds)
        finally:
            await fetcher.aclose()

    report = asyncio.run(go())
    for scored in sorted(report.scored, key=lambda s: -s.score):
        mark = "QUALIFIED" if scored.qualified else "no"
        print(f"{scored.score:>3}  {mark:<9} {scored.profile.domain}  {scored.explanation}")
    for domain, reason in report.skipped.items():
        print(f"  skipped {domain}: {reason}")
    print(f"{len(report.approvals)} drafts waiting for approval: run `lead-research review`")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
