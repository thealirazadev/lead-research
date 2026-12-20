"""Settings read from the environment, so the same image runs against any provider."""

from __future__ import annotations

import os
from collections.abc import Mapping

from pydantic import BaseModel, Field, SecretStr

from .llm import LLM, OpenAICompatible


class LLMSettings(BaseModel):
    """``LLM_MODEL``, ``LLM_BASE_URL``, ``LLM_API_KEY``, ``LLM_TIMEOUT``, ``LLM_MAX_RETRIES``."""

    model: str = "gpt-5-mini"
    base_url: str = "https://api.openai.com/v1"
    api_key: SecretStr | None = None
    timeout: float = Field(60.0, gt=0)
    max_retries: int = Field(3, ge=0, le=10)
    structured_output: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, prefix: str = "LLM_") -> LLMSettings:
        env = os.environ if env is None else env
        values: dict[str, object] = {}
        for name in cls.model_fields:
            raw = env.get(f"{prefix}{name.upper()}")
            if raw not in (None, ""):
                values[name] = raw
        if "api_key" not in values and (fallback := env.get("OPENAI_API_KEY")):
            values["api_key"] = fallback
        return cls.model_validate(values)

    def build(self) -> LLM:
        return OpenAICompatible(
            self.model,
            base_url=self.base_url,
            api_key=self.api_key.get_secret_value() if self.api_key else None,
            timeout=self.timeout,
            max_retries=self.max_retries,
            structured_output=self.structured_output,
        )
