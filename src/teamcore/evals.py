"""A small eval harness: cases in, per-metric scores out, thresholds enforced.

Each team ships a JSONL dataset and scorers. In CI the cases run against a scripted model, which
checks the harness, the scorers and every deterministic guardrail. Pointed at a real model
(``LLM_BASE_URL`` and friends), the same command measures the prompts.
"""

from __future__ import annotations

import json
import statistics
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

Scorer = Callable[[Mapping[str, Any], Any], float]


@dataclass(frozen=True)
class EvalCase:
    id: str
    input: dict[str, Any]
    expected: dict[str, Any] = field(default_factory=dict)


@dataclass
class CaseResult:
    id: str
    scores: dict[str, float]
    error: str | None = None
    seconds: float = 0.0


@dataclass
class EvalReport:
    results: list[CaseResult]

    def mean(self, metric: str) -> float:
        values = [r.scores.get(metric, 0.0) for r in self.results]
        return statistics.fmean(values) if values else 0.0

    @property
    def metrics(self) -> list[str]:
        names: dict[str, None] = {}
        for result in self.results:
            names.update(dict.fromkeys(result.scores))
        return list(names)

    def summary(self) -> dict[str, float]:
        return {metric: round(self.mean(metric), 4) for metric in self.metrics}

    def failures(self, thresholds: Mapping[str, float]) -> list[str]:
        problems = [
            f"{metric}: {self.mean(metric):.3f} < {minimum}"
            for metric, minimum in thresholds.items()
            if self.mean(metric) < minimum
        ]
        problems += [f"case {r.id} raised {r.error}" for r in self.results if r.error]
        return problems

    def render(self) -> str:
        lines = [f"{len(self.results)} cases"]
        lines += [f"  {metric:<28} {value:.3f}" for metric, value in self.summary().items()]
        lines += [f"  ! {r.id}: {r.error}" for r in self.results if r.error]
        return "\n".join(lines)


def load_cases(path: str | Path) -> list[EvalCase]:
    cases = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("//"):
            continue
        raw = json.loads(line)
        if "id" not in raw or "input" not in raw:
            raise ValueError(f"{path}:{number}: a case needs 'id' and 'input'")
        cases.append(EvalCase(raw["id"], raw["input"], raw.get("expected", {})))
    ids = [c.id for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{path}: duplicate case ids")
    return cases


async def run_eval(
    cases: Iterable[EvalCase],
    target: Callable[[EvalCase], Awaitable[Any]],
    scorers: Mapping[str, Scorer],
) -> EvalReport:
    """Run cases one at a time (deterministic order, gentle on rate limits)."""
    results = []
    for case in cases:
        started = time.perf_counter()
        try:
            actual = await target(case)
        except Exception as exc:  # a crash scores zero on every metric and is reported
            results.append(
                CaseResult(case.id, dict.fromkeys(scorers, 0.0), f"{type(exc).__name__}: {exc}")
            )
            continue
        scores = {name: float(scorer(case.expected, actual)) for name, scorer in scorers.items()}
        results.append(CaseResult(case.id, scores, seconds=time.perf_counter() - started))
    return EvalReport(results)
