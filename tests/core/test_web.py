import base64
import re
from collections.abc import Iterator

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from teamcore import ApprovalStore, MemoryRateLimiter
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

ALICE = "alice-token-1234567890"
BOB = "bob-token-1234567890xx"


def basic(name: str, token: str) -> dict[str, str]:
    raw = base64.b64encode(f"{name}:{token}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


@pytest.fixture
def app() -> Iterator[tuple[TestClient, ApprovalStore]]:
    store = ApprovalStore()
    reviewers = Reviewers({"alice": ALICE, "bob": BOB})
    application = FastAPI()
    harden(application)
    application.include_router(health_router({"db": lambda: True, "queue": lambda: False}))
    application.include_router(
        approvals_router(
            store,
            reviewers,
            kinds=["email"],
            renderers={"email": lambda p: [("To", p["to"]), ("Body", p["body"])]},
        )
    )
    yield TestClient(application), store
    store.close()


def test_reviewers_parse_and_validate() -> None:
    reviewers = Reviewers.from_env(env={"APPROVERS": f"alice:{ALICE}, bob:{BOB},"})
    assert reviewers and reviewers.check("alice", ALICE) and not reviewers.check("alice", BOB)
    assert not reviewers.check("mallory", ALICE)
    assert reviewers.by_token(BOB) == "bob" and reviewers.by_token("nope") is None
    assert not Reviewers.from_env(env={})
    with pytest.raises(ValueError):
        Reviewers({"x": "short"})


def test_ui_flow(app: tuple[TestClient, ApprovalStore]) -> None:
    client, store = app
    request = store.request(
        "email", "Hello <Acme>", {"to": "a@b.test", "body": "<script>x</script>"}
    )
    other = store.request("deploy", "not shown here", {"v": 1})
    assert client.get("/approvals").status_code == 401
    assert client.get("/approvals", headers=basic("alice", BOB)).status_code == 401
    index = client.get("/approvals", headers=basic("alice", ALICE))
    assert "Hello &lt;Acme&gt;" in index.text and "not shown here" not in index.text
    assert index.headers["content-security-policy"].startswith("default-src 'none'")
    page = client.get(f"/approvals/{request.id}", headers=basic("alice", ALICE)).text
    assert "&lt;script&gt;" in page and "<script>" not in page
    csrf = re.search(r"name='csrf' value='([0-9a-f]+)'", page).group(1)  # type: ignore[union-attr]
    assert client.get(f"/approvals/{other.id}", headers=basic("alice", ALICE)).status_code == 404
    form = {"decision": "approve", "csrf": csrf, "note": "fine"}
    # Bob cannot reuse Alice's form token; cross-origin posts are refused.
    assert (
        client.post(
            f"/approvals/{request.id}/decision", data=form, headers=basic("bob", BOB)
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/approvals/{request.id}/decision",
            data=form,
            headers={**basic("alice", ALICE), "Origin": "https://evil.test"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/approvals/{request.id}/decision",
            data={**form, "decision": "maybe"},
            headers=basic("alice", ALICE),
        ).status_code
        == 422
    )
    done = client.post(
        f"/approvals/{request.id}/decision",
        data=form,
        headers=basic("alice", ALICE),
        follow_redirects=False,
    )
    assert done.status_code == 303
    decided = store.get(request.id)
    assert decided.decided_by == "alice" and decided.note == "fine"
    assert (
        client.post(
            f"/approvals/{request.id}/decision", data=form, headers=basic("alice", ALICE)
        ).status_code
        == 409
    )
    assert "Approved" in client.get(f"/approvals/{request.id}", headers=basic("alice", ALICE)).text
    assert "Nothing is waiting" in client.get("/approvals", headers=basic("bob", BOB)).text


def test_json_api(app: tuple[TestClient, ApprovalStore]) -> None:
    client, store = app
    request = store.request("email", "s", {"to": "a", "body": "b"})
    assert client.get("/api/approvals").status_code == 401
    listed = client.get("/api/approvals", headers={"Authorization": f"Bearer {BOB}"}).json()
    assert listed[0]["id"] == request.id
    decided = client.post(
        f"/api/approvals/{request.id}/decision",
        json={"approved": False, "note": "tone"},
        headers={"Authorization": f"Bearer {BOB}"},
    ).json()
    assert decided == {"id": request.id, "status": "rejected", "decided_by": "bob"}
    assert (
        client.post(
            "/api/approvals/missing/decision",
            json={"approved": True},
            headers={"Authorization": f"Bearer {BOB}"},
        ).status_code
        == 404
    )


def test_health(app: tuple[TestClient, ApprovalStore]) -> None:
    client, _ = app
    assert client.get("/healthz").json() == {"status": "ok"}
    ready = client.get("/readyz")
    assert ready.status_code == 503 and ready.json()["checks"] == {"db": True, "queue": False}


def test_bearer_and_rate_limit() -> None:
    application = FastAPI()
    auth = bearer_auth(single_token("secret-token", "svc"))
    limited = rate_limit(MemoryRateLimiter(rate=2, per=60), client_key)

    @application.get("/x", dependencies=[Depends(limited)])
    async def x(name: str = Depends(auth)) -> dict[str, str]:
        return {"name": name}

    client = TestClient(application)
    headers = {"Authorization": "Bearer secret-token"}
    assert client.get("/x", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/x", headers=headers).json() == {"name": "svc"}
    assert client.get("/x", headers=headers).status_code == 200
    blocked = client.get("/x", headers=headers)
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) >= 1
    assert single_token(None)("anything") is None
