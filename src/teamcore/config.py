"""Settings read from the environment, so the same image runs against any provider."""

from __future__ import annotations

import os
from collections.abc import Mapping

from pydantic import BaseModel, Field, SecretStr

from .llm import LLM, OpenAICompatible
from .secrets import secret


class LLMSettings(BaseModel):
    """``LLM_MODEL``, ``LLM_BASE_URL``, ``LLM_API_KEY`` (or ``LLM_API_KEY_FILE``), ``LLM_TIMEOUT``,
    ``LLM_MAX_RETRIES``, ``LLM_MAX_CONCURRENCY``, ``LLM_STRUCTURED_OUTPUT``."""

    model: str = "gpt-5-mini"
    base_url: str = "https://api.openai.com/v1"
    api_key: SecretStr | None = None
    timeout: float = Field(60.0, gt=0)
    max_retries: int = Field(3, ge=0, le=10)
    max_concurrency: int = Field(8, ge=1, le=256)
    structured_output: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, prefix: str = "LLM_") -> LLMSettings:
        env = os.environ if env is None else env
        values: dict[str, object] = {}
        for name in cls.model_fields:
            raw = env.get(f"{prefix}{name.upper()}")
            if raw not in (None, ""):
                values[name] = raw
        key = secret(f"{prefix}API_KEY", env) or secret("OPENAI_API_KEY", env)
        if key:
            values["api_key"] = key
        return cls.model_validate(values)

    def build(self) -> LLM:
        return OpenAICompatible(
            self.model,
            base_url=self.base_url,
            api_key=self.api_key.get_secret_value() if self.api_key else None,
            timeout=self.timeout,
            max_retries=self.max_retries,
            max_concurrency=self.max_concurrency,
            structured_output=self.structured_output,
        )
