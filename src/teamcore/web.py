"""HTTP building blocks shared by the team services: auth, rate limits, health checks, security
headers, and the approvals screen.

The approvals screen lists pending requests, shows exactly what will be sent or shipped, and
records a named person's decision. Reviewers are configured in ``APPROVERS`` (or
``APPROVERS_FILE``) as ``name:token`` pairs separated by commas. The browser screen uses HTTP Basic
(name and token); the JSON API uses ``Authorization: Bearer <token>``. Forms carry a token derived
from the reviewer's secret and the request id, and cross-origin posts are refused, so another site
cannot make a logged-in reviewer's browser approve something.

Failed sign-ins are counted per client address (``AuthThrottle``): past the limit, that address
gets 429 even with a correct token, so tokens can't be guessed at speed. Rate limits are per client
address too. Behind a reverse proxy, start uvicorn with ``--forwarded-allow-ips`` set to the
proxy's address so the real client address is used.

Store and limiter calls are synchronous (SQLAlchemy), so every route and dependency that makes
them runs in the worker thread pool, never on the event loop.

(No ``from __future__ import annotations`` here: FastAPI resolves the dependencies declared on
the nested route functions at runtime.)
"""

import hashlib
import hmac
import html
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .approvals import AlreadyDecided, ApprovalRequest, ApprovalStatus, ApprovalStore, NotApproved
from .lifecycle import close
from .ratelimit import MemoryRateLimiter, RateLimiter
from .secrets import secret
from .telemetry import metrics_

MAX_PAGE = 500


class Reviewers:
    def __init__(self, tokens: Mapping[str, str]) -> None:
        for name, token in tokens.items():
            if not name.strip() or len(token) < 16:
                raise ValueError(f"reviewer {name!r} needs a name and a token of 16+ characters")
        self._tokens = dict(tokens)

    @classmethod
    def from_env(cls, name: str = "APPROVERS", env: Mapping[str, str] | None = None) -> "Reviewers":
        raw = secret(name, env) or ""
        pairs = {}
        for item in raw.split(","):
            if item.strip():
                reviewer, _, token = item.strip().partition(":")
                pairs[reviewer.strip()] = token.strip()
        return cls(pairs)

    def __bool__(self) -> bool:
        return bool(self._tokens)

    def check(self, name: str, token: str) -> bool:
        expected = self._tokens.get(name)
        # Compare even for unknown names so timing does not reveal which names exist.
        return hmac.compare_digest((expected or "\0" * 32).encode(), token.encode()) and bool(
            expected
        )

    def by_token(self, token: str) -> str | None:
        found = None
        for name, expected in self._tokens.items():
            if hmac.compare_digest(expected.encode(), token.encode()):
                found = name
        return found

    def form_token(self, name: str, request_id: str) -> str:
        key = self._tokens[name].encode()
        return hmac.new(key, f"{request_id}:{name}".encode(), hashlib.sha256).hexdigest()


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def client_key(request: Request) -> str:
    """Rate-limit key: the client's address. Never derived from the credential, or each wrong
    guess would get a fresh bucket."""
    return "ip:" + client_address(request)


class AuthThrottle:
    """Counts failed sign-ins per client address and refuses that address once it has failed
    ``limiter``'s limit, whatever it sends next. Share one across routes so every failure counts."""

    def __init__(self, limiter: RateLimiter | None = None) -> None:
        self.limiter = limiter or MemoryRateLimiter(rate=10, per=300)

    def check(self, request: Request) -> None:
        decision = self.limiter.peek("authfail:" + client_address(request))
        if not decision.allowed:
            metrics_.event("auth_throttled", route=request.url.path)
            raise HTTPException(
                429, "too many failed sign-ins", headers={"Retry-After": str(decision.retry_after)}
            )

    def failed(self, request: Request) -> None:
        self.limiter.hit("authfail:" + client_address(request))
        metrics_.event("auth_failed", route=request.url.path)


def bearer_auth(
    tokens: Callable[[str], str | None], throttle: AuthThrottle | None = None
) -> Callable[..., str]:
    """Dependency that returns the caller's name for a valid bearer token, else 401."""
    guard = throttle or AuthThrottle()

    def dependency(request: Request, authorization: Annotated[str | None, Header()] = None) -> str:
        guard.check(request)
        scheme, _, token = (authorization or "").partition(" ")
        name = tokens(token.strip()) if scheme.lower() == "bearer" and token.strip() else None
        if name is None:
            guard.failed(request)
            raise HTTPException(
                401, "missing or invalid bearer token", headers={"WWW-Authenticate": "Bearer"}
            )
        return name

    return dependency


def single_token(expected: str | None, name: str = "client") -> Callable[[str], str | None]:
    def lookup(token: str) -> str | None:
        if expected and hmac.compare_digest(expected.encode(), token.encode()):
            return name
        return None

    return lookup


def _local() -> str:
    return "local"


def api_caller(token: str | None, throttle: AuthThrottle | None = None) -> Callable[..., str]:
    """Bearer auth with ``token``; with no token (local testing only) every caller is "local"."""
    return bearer_auth(single_token(token), throttle) if token else _local


def rate_limit(
    limiter: RateLimiter, key: Callable[[Request], str] = client_key
) -> Callable[..., Awaitable[None]]:
    async def dependency(request: Request, response: Response) -> None:
        decision = await run_in_threadpool(limiter.hit, key(request))
        if not decision.allowed:
            metrics_.event("rate_limited", route=request.url.path)
            raise HTTPException(
                429, "rate limit exceeded", headers={"Retry-After": str(decision.retry_after)}
            )
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)

    return dependency


def service_app(title: str, version: str, *, closing: Iterable[Any] = ()) -> FastAPI:
    """A hardened FastAPI app that closes ``closing`` (HTTP clients, stores, engines) on
    shutdown, in order."""
    resources = list(closing)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await close(*resources)

    app = FastAPI(title=title, version=version, lifespan=lifespan)
    harden(app)
    return app


def harden(app: FastAPI) -> None:
    """Security headers on every response."""

    @app.middleware("http")
    async def headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'",
        )
        if request.url.scheme == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        return response


def health_router(checks: Mapping[str, Callable[[], bool]]) -> APIRouter:
    router = APIRouter()

    @router.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/readyz", include_in_schema=False)
    def readyz() -> JSONResponse:  # checks touch the database: run in the thread pool
        results = {name: bool(check()) for name, check in checks.items()}
        return JSONResponse(
            {"ready": all(results.values()), "checks": results},
            status_code=200 if all(results.values()) else 503,
        )

    return router


Renderer = Callable[[Mapping[str, Any]], Iterable[tuple[str, str]]]


def _default_render(payload: Mapping[str, Any]) -> Iterable[tuple[str, str]]:
    yield "Payload", json.dumps(payload, indent=2, sort_keys=True)


_STYLE = """body{font:15px/1.5 system-ui,sans-serif;max-width:900px;margin:2rem auto;
padding:0 1rem;color:#1d1d1f}table{border-collapse:collapse;width:100%}
td,th{text-align:left;padding:.4rem;border-bottom:1px solid #ddd}
pre{white-space:pre-wrap;background:#f6f6f6;padding:.8rem;border-radius:6px}
.btn{padding:.45rem 1rem;border-radius:6px;border:1px solid #888;background:#fff;cursor:pointer}
.ok{background:#0a7d32;color:#fff;border-color:#0a7d32}.no{background:#b42318;color:#fff;border-color:#b42318}
textarea{width:100%;min-height:4rem}.muted{color:#666}"""


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title>"
        f"<style>{_STYLE}</style></head><body>{body}</body></html>"
    )


class Decision(BaseModel):
    approved: bool
    note: str | None = None


def approvals_router(
    store: ApprovalStore,
    reviewers: Reviewers,
    *,
    kinds: Iterable[str],
    renderers: Mapping[str, Renderer] | None = None,
    title: str = "Approvals",
    throttle: AuthThrottle | None = None,
    page_size: int = 200,
) -> APIRouter:
    """The review screen and JSON API. Routes are plain functions on purpose: FastAPI runs them
    in its thread pool, so store calls never block the event loop."""
    kinds = tuple(kinds)
    renderers = dict(renderers or {})
    basic = HTTPBasic(realm=title)
    router = APIRouter()
    guard = throttle or AuthThrottle()

    def reviewer(
        request: Request, credentials: Annotated[HTTPBasicCredentials, Depends(basic)]
    ) -> str:
        guard.check(request)
        if not reviewers.check(credentials.username, credentials.password):
            guard.failed(request)
            raise HTTPException(401, "unknown reviewer", headers={"WWW-Authenticate": "Basic"})
        return credentials.username

    api_reviewer = bearer_auth(reviewers.by_token, guard)

    def pending(limit: int, offset: int = 0) -> list[ApprovalRequest]:
        found: list[ApprovalRequest] = []
        for kind in kinds:
            found += store.list_requests(kind, ApprovalStatus.PENDING, limit=limit + offset)
        found.sort(key=lambda r: (r.created_at, r.id))
        return found[offset : offset + limit]

    def load(request_id: str) -> ApprovalRequest:
        try:
            found = store.get(request_id)
        except NotApproved as exc:
            raise HTTPException(404, "no such request") from exc
        if found.kind not in kinds:
            raise HTTPException(404, "no such request")
        return found

    def record(
        found: ApprovalRequest, approved: bool, name: str, note: str | None
    ) -> ApprovalRequest:
        try:
            decided = store.decide(found.id, approved=approved, by=name, note=note or None)
        except AlreadyDecided as exc:
            raise HTTPException(409, str(exc)) from exc
        metrics_.event(
            "approval_decided", kind=found.kind, decision="approved" if approved else "rejected"
        )
        return decided

    @router.get("/approvals", response_class=HTMLResponse)
    def index(name: Annotated[str, Depends(reviewer)]) -> HTMLResponse:
        waiting = pending(page_size + 1)
        rows = [
            f"<tr><td><a href='/approvals/{r.id}'>{html.escape(r.subject)}</a></td>"
            f"<td>{html.escape(r.kind)}</td>"
            f"<td class='muted'>{html.escape(r.created_at[:16])}</td></tr>"
            for r in waiting[:page_size]
        ]
        more = (
            f"<p class='muted'>Showing the oldest {page_size}; decide these to see the rest.</p>"
            if len(waiting) > page_size
            else ""
        )
        table = (
            (
                "<table><tr><th>Request</th><th>Kind</th><th>Created</th></tr>"
                + "".join(rows)
                + "</table>"
            )
            if rows
            else "<p>Nothing is waiting for approval.</p>"
        )
        return _page(
            title,
            f"<h1>{html.escape(title)}</h1><p class='muted'>Signed in as "
            f"{html.escape(name)}</p>{table}{more}",
        )

    @router.get("/approvals/{request_id}", response_class=HTMLResponse)
    def detail(request_id: str, name: Annotated[str, Depends(reviewer)]) -> HTMLResponse:
        found = load(request_id)
        render = renderers.get(found.kind, _default_render)
        sections = "".join(
            f"<h3>{html.escape(label)}</h3><pre>{html.escape(text)}</pre>"
            for label, text in render(found.payload)
        )
        if found.status is ApprovalStatus.PENDING:
            token = reviewers.form_token(name, found.id)
            actions = (
                f"<form method='post' action='/approvals/{found.id}/decision'>"
                f"<input type='hidden' name='csrf' value='{token}'>"
                "<p><label>Note (optional)<br><textarea name='note'></textarea></label></p>"
                "<button class='btn ok' name='decision' value='approve'>Approve</button> "
                "<button class='btn no' name='decision' value='reject'>Reject</button></form>"
            )
        else:
            actions = (
                f"<p><b>{html.escape(found.status.value.title())}</b> by "
                f"{html.escape(found.decided_by or '')}"
                f"{' (used)' if found.consumed_at else ''}</p>"
            )
        body = (
            f"<p><a href='/approvals'>All approvals</a></p><h1>{html.escape(found.subject)}</h1>"
            f"<p class='muted'>{html.escape(found.kind)} · {html.escape(found.id)}</p>"
            f"{sections}{actions}"
        )
        return _page(found.subject, body)

    @router.post("/approvals/{request_id}/decision")
    def decide_form(
        request: Request,
        request_id: str,
        name: Annotated[str, Depends(reviewer)],
        decision: Annotated[str, Form()],
        csrf: Annotated[str, Form()],
        note: Annotated[str, Form()] = "",
    ) -> RedirectResponse:
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "cross-origin form post refused")
        if not hmac.compare_digest(csrf, reviewers.form_token(name, request_id)):
            raise HTTPException(403, "invalid form token")
        if decision not in ("approve", "reject"):
            raise HTTPException(422, "decision must be approve or reject")
        record(load(request_id), decision == "approve", name, note)
        return RedirectResponse("/approvals", status_code=303)

    @router.get("/api/approvals")
    def api_list(
        name: Annotated[str, Depends(api_reviewer)],
        status: ApprovalStatus = ApprovalStatus.PENDING,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict[str, Any]]:
        found: list[ApprovalRequest] = []
        for kind in kinds:
            found += store.list_requests(kind, status, limit=limit + offset)
        found.sort(key=lambda r: (r.created_at, r.id))
        return [
            {
                "id": r.id,
                "kind": r.kind,
                "subject": r.subject,
                "payload": r.payload,
                "status": r.status.value,
                "created_at": r.created_at,
            }
            for r in found[offset : offset + limit]
        ]

    @router.post("/api/approvals/{request_id}/decision")
    def api_decide(
        request_id: str, body: Decision, name: Annotated[str, Depends(api_reviewer)]
    ) -> dict[str, Any]:
        decided = record(load(request_id), body.approved, name, body.note)
        return {"id": decided.id, "status": decided.status.value, "decided_by": decided.decided_by}

    return router
