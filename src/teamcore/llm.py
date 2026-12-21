"""The model interface every agent uses, a client for OpenAI-compatible endpoints, and a scripted
model for tests and offline evals."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from pydantic import BaseModel

from . import http

Message = dict[str, str]


class LLMError(Exception):
    """The model call failed after every retry, or the server sent something unusable."""


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class Completion:
    text: str
    usage: Usage = field(default_factory=Usage)
    model: str = ""


class LLM(Protocol):
    """One chat completion. ``schema`` is a JSON schema the reply should match, when the server
    supports structured output; agents validate the reply either way."""

    async def complete(
        self, messages: Sequence[Message], *, agent: str, schema: Mapping[str, Any] | None = None
    ) -> Completion: ...


def _count(value: Any) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


class OpenAICompatible:
    """Chat completions over HTTP: OpenAI, llm-gateway, vLLM, Ollama, or anything that speaks it.

    Retries follow ``teamcore.http``: rate limits, server errors and timeouts are retried with
    backoff and jitter, honouring ``Retry-After``; client errors (bad key, bad request) fail
    at once.
    """

    RETRY_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})

    def __init__(
        self,
        model: str,
        *,
        base_url: str = "https://api.openai.com/v1",
        api_key: str | None = None,
        timeout: float = 60.0,
        max_retries: int = 3,
        backoff: float = 0.5,
        temperature: float | None = 0.0,
        structured_output: bool = True,
        max_concurrency: int = 8,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        self._slots = asyncio.Semaphore(max_concurrency)
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.backoff = backoff
        self.temperature = temperature
        self.structured_output = structured_output
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client or httpx.AsyncClient(timeout=timeout, headers=headers)

    async def aclose(self) -> None:
        await self._client.aclose()

    def _body(
        self, messages: Sequence[Message], schema: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"model": self.model, "messages": list(messages)}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if schema is not None and self.structured_output:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "reply", "schema": dict(schema)},
            }
        return body

    async def complete(
        self, messages: Sequence[Message], *, agent: str, schema: Mapping[str, Any] | None = None
    ) -> Completion:
        try:
            response = await http.request(
                self._client,
                "POST",
                f"{self.base_url}/chat/completions",
                service=agent,
                max_retries=self.max_retries,
                backoff=self.backoff,
                idempotent=True,  # a repeated completion costs tokens but changes nothing
                retry_statuses=self.RETRY_STATUSES,
                slot=self._slots,  # cap in-flight calls per process
                json=self._body(messages, schema),
            )
        except http.IntegrationError as exc:
            raise LLMError(str(exc)) from exc
        return self._parse(response)

    def _parse(self, response: httpx.Response) -> Completion:
        try:
            data = response.json()
            message = data["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected response shape: {response.text[:300]}") from exc
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            content = "".join(
                p.get("text", "") for p in content if isinstance(p, dict) and "text" in p
            )
        if not isinstance(content, str) or not content.strip():
            refusal = message.get("refusal") if isinstance(message, dict) else None
            raise LLMError(f"empty reply{f' (refusal: {refusal})' if refusal else ''}")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return Completion(
            text=content,
            usage=Usage(_count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens"))),
            model=str(data.get("model", self.model)),
        )


ScriptItem = str | BaseModel | Mapping[str, Any] | Callable[[Sequence[Message]], Any] | Exception


@dataclass
class ScriptedLLM:
    """A model that replays scripted replies per agent, in order. Used by tests and offline evals.

    A reply can be text, a pydantic model or a dict (sent as JSON), a callable that gets the
    messages, or an exception to raise. Running past the end of an agent's script is an error, so
    a test notices when the pipeline calls an agent more often than it expected.
    """

    script: dict[str, list[ScriptItem]]
    calls: list[tuple[str, list[Message]]] = field(default_factory=list)
    tokens_per_call: int = 10

    async def complete(
        self, messages: Sequence[Message], *, agent: str, schema: Mapping[str, Any] | None = None
    ) -> Completion:
        self.calls.append((agent, list(messages)))
        queue = self.script.get(agent)
        if not queue:
            raise LLMError(f"ScriptedLLM: no reply left for agent {agent!r}")
        item = queue.pop(0)
        if callable(item) and not isinstance(item, BaseModel):
            item = item(messages)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, BaseModel):
            text = item.model_dump_json()
        elif isinstance(item, Mapping):
            text = json.dumps(item)
        else:
            text = str(item)
        half = self.tokens_per_call // 2
        return Completion(text=text, usage=Usage(half, half), model="scripted")

    def calls_for(self, agent: str) -> list[list[Message]]:
        return [messages for name, messages in self.calls if name == agent]


@dataclass
class FixedLLM:
    """Always gives the same reply per agent. For load tests and demos, never for evals."""

    replies: dict[str, ScriptItem]
    delay: float = 0.0

    async def complete(
        self, messages: Sequence[Message], *, agent: str, schema: Mapping[str, Any] | None = None
    ) -> Completion:
        if self.delay:
            await asyncio.sleep(self.delay)
        if agent not in self.replies:
            raise LLMError(f"FixedLLM: no reply for agent {agent!r}")
        return await ScriptedLLM({agent: [self.replies[agent]]}).complete(messages, agent=agent)
