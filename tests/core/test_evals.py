from pathlib import Path

import pytest

from teamcore import EvalCase, load_cases, run_eval


def test_load_cases(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    path.write_text(
        '// comment\n{"id": "a", "input": {"q": 1}, "expected": {"y": 2}}\n'
        '\n{"id": "b", "input": {}}\n'
    )
    cases = load_cases(path)
    assert [c.id for c in cases] == ["a", "b"] and cases[1].expected == {}


@pytest.mark.parametrize(
    "body", ['{"id": "a"}', '{"id": "a", "input": {}}\n{"id": "a", "input": {}}']
)
def test_load_cases_rejects_bad_files(tmp_path: Path, body: str) -> None:
    path = tmp_path / "c.jsonl"
    path.write_text(body)
    with pytest.raises(ValueError):
        load_cases(path)


async def test_run_eval_scores_and_reports_errors() -> None:
    async def target(case: EvalCase) -> int:
        if case.id == "boom":
            raise RuntimeError("model down")
        return int(case.input["v"])

    cases = [
        EvalCase("a", {"v": 2}, {"v": 2}),
        EvalCase("b", {"v": 3}, {"v": 4}),
        EvalCase("boom", {}),
    ]
    report = await run_eval(cases, target, {"exact": lambda exp, act: float(exp.get("v") == act)})
    assert report.summary() == {"exact": pytest.approx(1 / 3, abs=1e-3)}
    failures = report.failures({"exact": 0.9})
    assert any("exact" in f for f in failures) and any("boom" in f for f in failures)
    assert "model down" in report.render()


async def test_empty_report() -> None:
    report = await run_eval([], lambda c: None, {})
    assert report.mean("x") == 0.0 and report.failures({}) == []
