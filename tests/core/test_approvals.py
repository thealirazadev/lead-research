import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import BaseModel
from sqlalchemy import Engine

from teamcore import AlreadyDecided, ApprovalStatus, ApprovalStore, NotApproved, payload_hash


class Email(BaseModel):
    to: str
    body: str


def test_full_cycle(engine: Engine) -> None:
    store = ApprovalStore(engine)
    email = Email(to="a@b.co", body="hi")
    req = store.request("email", "Intro to Acme", email)
    assert req.status is ApprovalStatus.PENDING
    assert [r.id for r in store.list_requests("email", ApprovalStatus.PENDING)] == [req.id]
    with pytest.raises(NotApproved, match="pending"):
        store.consume(req.id, email)
    store.decide(req.id, approved=True, by="ar", note="fine")
    used = store.consume(req.id, email)
    assert used.consumed_at is not None and used.decided_by == "ar"
    with pytest.raises(NotApproved, match="already used"):
        store.consume(req.id, email)
    store.close()


@pytest.fixture
def store() -> Iterator[ApprovalStore]:
    with ApprovalStore() as s:
        yield s


def test_edit_after_approval_voids_it(store: ApprovalStore) -> None:
    req = store.request("email", "s", {"to": "a", "body": "hi"})
    store.decide(req.id, approved=True, by="ar")
    with pytest.raises(NotApproved, match="different payload"):
        store.consume(req.id, {"to": "a", "body": "hi, edited"})


def test_rejected_and_final(store: ApprovalStore) -> None:
    req = store.request("email", "s", {"x": 1})
    store.decide(req.id, approved=False, by="ar", note="tone")
    with pytest.raises(AlreadyDecided):
        store.decide(req.id, approved=True, by="ar")
    with pytest.raises(NotApproved, match="rejected"):
        store.consume(req.id, {"x": 1})
    with pytest.raises(NotApproved, match="no approval request"):
        store.decide("missing", approved=True, by="ar")
    with pytest.raises(ValueError):
        store.decide(req.id, approved=True, by=" ")


def test_consume_is_exactly_once_across_threads(engine: Engine) -> None:
    store = ApprovalStore(engine)
    req = store.request("deploy", "s", {"v": 1})
    store.decide(req.id, approved=True, by="ar")
    wins: list[str] = []

    def worker() -> None:
        with ApprovalStore(engine) as own:
            try:
                own.consume(req.id, {"v": 1})
                wins.append("ok")
            except NotApproved:
                pass

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins == ["ok"]
    store.close()


def test_hash_is_order_independent() -> None:
    assert payload_hash({"a": 1, "b": 2}) == payload_hash({"b": 2, "a": 1})
    assert payload_hash(Email(to="x", body="y")) == payload_hash({"to": "x", "body": "y"})


def test_list_unused_and_paths(tmp_path: Path) -> None:
    with ApprovalStore(tmp_path / "x" / "a.db") as store:
        req = store.request("email", "s", {"x": 1})
        store.decide(req.id, approved=True, by=" ar ")
        assert [
            r.id for r in store.list_requests("email", ApprovalStatus.APPROVED, unused=True)
        ] == [req.id]
        store.consume(req.id, {"x": 1})
        assert store.list_requests("email", unused=True) == []
        assert store.get(req.id).decided_by == "ar"
