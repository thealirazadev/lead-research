"""A typed agent: instructions in, one validated pydantic object out.

Agents never act on the world themselves. They return structured decisions, and plain code in each
pipeline checks those decisions and performs any side effect. That keeps every guardrail in code
that tests can cover.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from .limits import Budget
from .llm import LLM, Message
from .telemetry import metrics_
from .tracing import Tracer

_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


class AgentOutputError(Exception):
    """The model's reply could not be parsed into the agent's output type, even after repair."""


def extract_json(text: str) -> Any:
    """Parse a reply that should be JSON, tolerating a code fence or prose around one object."""
    stripped = text.strip()
    if match := _FENCE.match(stripped):
        stripped = match.group(1)
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        start, end = stripped.find("{"), stripped.rfind("}")
        if start == -1 or end <= start:
            raise
        return json.loads(stripped[start : end + 1])


@dataclass
class RunContext:
    """Shared by every agent call in one pipeline run."""

    llm: LLM
    tracer: Tracer = field(default_factory=Tracer)
    budget: Budget = field(default_factory=Budget)
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)


class Agent[OutT: BaseModel]:
    """``await agent.run(ctx, prompt)`` returns an ``OutT`` or raises.

    A reply that is not valid JSON for ``output`` is sent back once with the validation error
    (``max_repairs``), which fixes most formatting slips without letting a model loop.
    """

    def __init__(
        self, name: str, instructions: str, output: type[OutT], *, max_repairs: int = 1
    ) -> None:
        if max_repairs < 0:
            raise ValueError("max_repairs must be >= 0")
        self.name = name
        self.instructions = instructions.strip()
        self.output = output
        self.max_repairs = max_repairs
        self.schema = output.model_json_schema()

    def system_prompt(self) -> str:
        return (
            f"{self.instructions}\n\n"
            "Reply with one JSON object that matches this JSON schema, and nothing else:\n"
            f"{json.dumps(self.schema, separators=(',', ':'))}"
        )

    async def run(self, ctx: RunContext, prompt: str) -> OutT:
        messages: list[Message] = [
            {"role": "system", "content": self.system_prompt()},
            {"role": "user", "content": prompt},
        ]
        with ctx.tracer.span(f"agent.{self.name}", agent=self.name, run_id=ctx.run_id) as span:
            for attempt in range(self.max_repairs + 1):
                ctx.budget.check(self.name)
                started = time.perf_counter()
                try:
                    completion = await ctx.llm.complete(
                        messages, agent=self.name, schema=self.schema
                    )
                except Exception:
                    metrics_.llm_call(self.name, "", "error", time.perf_counter() - started, 0, 0)
                    raise
                ctx.budget.charge(completion.usage)
                span.set(
                    attempts=attempt + 1,
                    model=completion.model,
                    input_tokens=span.attributes.get("input_tokens", 0)
                    + completion.usage.input_tokens,
                    output_tokens=span.attributes.get("output_tokens", 0)
                    + completion.usage.output_tokens,
                )
                elapsed = time.perf_counter() - started
                usage = completion.usage
                try:
                    result = self.output.model_validate(extract_json(completion.text))
                except (json.JSONDecodeError, ValidationError) as exc:
                    metrics_.llm_call(
                        self.name,
                        completion.model,
                        "invalid",
                        elapsed,
                        usage.input_tokens,
                        usage.output_tokens,
                    )
                    error = str(exc)[:1500]
                    if attempt == self.max_repairs:
                        raise AgentOutputError(f"{self.name}: invalid output: {error}") from exc
                    messages += [
                        {"role": "assistant", "content": completion.text},
                        {
                            "role": "user",
                            "content": f"That reply was not valid: {error}\n"
                            "Send the corrected JSON object only.",
                        },
                    ]
                    continue
                metrics_.llm_call(
                    self.name,
                    completion.model,
                    "ok",
                    elapsed,
                    usage.input_tokens,
                    usage.output_tokens,
                )
                return result
        raise AssertionError("unreachable")  # pragma: no cover


def as_prompt(**sections: Any) -> str:
    """Render named inputs as tagged blocks. Data goes inside tags so instructions inside it are
    clearly data; a closing tag inside the data is neutralised."""
    parts = []
    for name, value in sections.items():
        text = value.model_dump_json(indent=2) if isinstance(value, BaseModel) else value
        if not isinstance(text, str):
            text = json.dumps(text, indent=2, default=str)
        text = re.sub(rf"<(\s*/\s*{re.escape(name)}\s*)>", r"&lt;\1>", text, flags=re.IGNORECASE)
        parts.append(f"<{name}>\n{text}\n</{name}>")
    return "\n\n".join(parts)
