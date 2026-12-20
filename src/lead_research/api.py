"""Approvals screen and a small read API.

* ``/approvals`` is the review screen: reviewers sign in with HTTP Basic (``APPROVERS`` holds
  ``name:token`` pairs), see each draft exactly as it will be sent, and approve or reject it.
  The same decisions are available as JSON under ``/api/approvals`` with a bearer token.
* ``GET /leads`` lists scored leads; it needs ``Authorization: Bearer <LEADS_API_TOKEN>``.
* ``GET /healthz`` and ``GET /readyz`` need no token.

Approving here does not send anything. ``lead-research send`` (run on a schedule) sends what is
approved and due, through the same hash-bound, single-use check.

(No ``from __future__ import annotations``: FastAPI resolves the route dependencies at runtime.)
"""

import os
from collections.abc import Iterable, Mapping
from typing import Annotated, Any

from fastapi import Depends, FastAPI

from teamcore import ApprovalStore, RateLimiter, SQLRateLimiter, configure, ping, secret
from teamcore.web import (
    Reviewers,
    approvals_router,
    bearer_auth,
    client_key,
    harden,
    health_router,
    rate_limit,
    single_token,
)

from .crm import CRM
from .settings import engine


def render_email(payload: Mapping[str, Any]) -> Iterable[tuple[str, str]]:
    yield "To", str(payload.get("to", ""))
    yield "Subject", str(payload.get("subject", ""))
    step = int(payload.get("sequence_step", 0))
    if step:
        yield "When", f"follow-up {step}, {payload.get('send_after_days', 0)} days after the first"
    yield "Body", str(payload.get("body", ""))


async def _local() -> str:
    return "local"


def create_app(
    crm: CRM,
    approvals: ApprovalStore,
    reviewers: Reviewers,
    api_token: str | None,
    limiter: RateLimiter,
) -> FastAPI:
    app = FastAPI(title="lead-research", version="0.2.0")
    harden(app)
    app.include_router(health_router({"database": lambda: ping(crm.engine)}))
    guard = [Depends(rate_limit(limiter, client_key))]
    app.include_router(
        approvals_router(
            approvals,
            reviewers,
            kinds=["outreach_email"],
            renderers={"outreach_email": render_email},
            title="Outreach approvals",
        ),
        dependencies=guard,
    )
    caller = bearer_auth(single_token(api_token)) if api_token else _local

    @app.get("/leads", dependencies=guard)
    async def leads(_: Annotated[str, Depends(caller)]) -> list[dict[str, Any]]:
        return [
            {
                "domain": lead["domain"],
                "name": lead["name"],
                "status": lead["status"],
                "score": lead["score"],
                "contact_email": lead["contact_email"],
                "explanation": lead["profile"].get("explanation", ""),
            }
            for lead in crm.leads()
        ]

    return app


def app_from_env() -> FastAPI:
    """Uvicorn factory: each worker builds its own engine and telemetry."""
    configure("lead-research")
    reviewers = Reviewers.from_env()
    if not reviewers:
        raise RuntimeError("APPROVERS is not set (name:token pairs, tokens of 16+ characters)")
    token = secret("LEADS_API_TOKEN")
    if not token and os.environ.get("LEADS_INSECURE_NO_AUTH") != "1":
        raise RuntimeError("LEADS_API_TOKEN is not set")
    shared = engine()
    limit = int(os.environ.get("LEADS_RATE_LIMIT", "120"))
    return create_app(
        CRM(shared), ApprovalStore(shared), reviewers, token, SQLRateLimiter(shared, limit=limit)
    )
