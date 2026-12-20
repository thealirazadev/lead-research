"""Secrets from the environment or from files (Docker and Kubernetes secrets).

``secret("LLM_API_KEY")`` returns the contents of the file named by ``LLM_API_KEY_FILE`` when
that is set, otherwise ``LLM_API_KEY``. Files win so that a mounted secret is never shadowed by a
stale variable baked into an image.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


class SecretError(Exception):
    """A secret file was named but could not be read."""


def secret(name: str, env: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    path = env.get(f"{name}_FILE", "").strip()
    if path:
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SecretError(f"{name}_FILE points to {path}, which cannot be read") from exc
        return value or None
    value = env.get(name, "").strip()
    return value or None


def require(name: str, env: Mapping[str, str] | None = None) -> str:
    value = secret(name, env)
    if value is None:
        raise SecretError(f"{name} (or {name}_FILE) is not set")
    return value
