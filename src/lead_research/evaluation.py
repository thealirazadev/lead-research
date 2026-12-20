"""Offline evals: fixed pages and scripted model replies, scored on what the code lets through.

They check that invented evidence is dropped, that personal or off-domain addresses never become
the contact, that required criteria disqualify, and that a bad draft never reaches the approval
queue. ``expected`` per case: ``qualified``, ``evidence``, ``contact``, ``drafts``.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from teamcore import ApprovalStore, EvalCase, EvalReport, ScriptedLLM, load_cases, run_eval

from .crm import CRM
from .models import ICP, Candidate, Sender
from .pipeline import LeadResearch, RunReport
from .web import StaticFetcher

CASES = Path(__file__).resolve().parents[2] / "evals" / "cases.jsonl"
THRESHOLDS = {"qualification": 1.0, "evidence_kept": 1.0, "contact": 1.0, "drafts": 1.0}

ICP_ = ICP.model_validate(
    {
        "offer": "Faster Shopify stores.",
        "criteria": [
            {
                "name": "uses_shopify",
                "description": "Runs on Shopify",
                "weight": 5,
                "required": True,
            },
            {"name": "north_america", "description": "Based in US or Canada", "weight": 2},
        ],
        "min_score": 60,
    }
)
SENDER = Sender(
    name="Jordan Lee",
    company="Example Studio",
    email="jordan@example.dev",
    postal_address="123 Example Street, Austin, TX",
)


def _scored(report: RunReport) -> Any:
    return report.scored[0] if report.scored else None


def _qualification(expected: Mapping[str, Any], report: RunReport) -> float:
    scored = _scored(report)
    return float(scored is not None and scored.qualified == expected["qualified"])


def _evidence(expected: Mapping[str, Any], report: RunReport) -> float:
    scored = _scored(report)
    return float(scored is not None and len(scored.profile.evidence) == expected["evidence"])


def _contact(expected: Mapping[str, Any], report: RunReport) -> float:
    scored = _scored(report)
    return float(scored is not None and scored.profile.contact_email == expected["contact"])


def _drafts(expected: Mapping[str, Any], report: RunReport) -> float:
    return float(len(report.approvals) == expected["drafts"])


SCORERS = {
    "qualification": _qualification,
    "evidence_kept": _evidence,
    "contact": _contact,
    "drafts": _drafts,
}


async def evaluate(cases_path: Path = CASES) -> EvalReport:
    async def target(case: EvalCase) -> RunReport:
        llm = ScriptedLLM({k: list(v) for k, v in case.input["mock"].items()})
        crm, approvals = CRM(), ApprovalStore()
        try:
            research = LeadResearch(llm, StaticFetcher(case.input["pages"]), crm, approvals)
            seed = Candidate.model_validate(case.input["candidate"])
            return await research.run(ICP_, SENDER, [seed])
        finally:
            crm.close()
            approvals.close()

    return await run_eval(load_cases(cases_path), target, SCORERS)
