"""Shared core: typed agents, approval gates, budgets, tracing and evals.

This package is vendored: the same copy ships in every team repository so each one installs and
runs on its own. ``tests/core/test_vendored.py`` fails if this copy drifts from the recorded
checksums; change the core in one repository, then copy it to the others with
``scripts/sync_core.py``.
"""

__version__ = "0.3.0"

from .agent import Agent, AgentOutputError, RunContext, as_prompt, extract_json
from .approvals import (
    AlreadyDecided,
    ApprovalError,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalStore,
    NotApproved,
    payload_hash,
)
from .config import LLMSettings
from .db import (
    coerce_engine,
    create_tables,
    database_url,
    env_int,
    is_postgres,
    local_database,
    make_engine,
    ping,
)
from .evals import CaseResult, EvalCase, EvalReport, load_cases, run_eval
from .http import IntegrationError
from .lifecycle import close
from .limits import Budget, BudgetExceeded, IterationLimit, attempts
from .llm import (
    LLM,
    Completion,
    FixedLLM,
    LLMError,
    Message,
    OpenAICompatible,
    ScriptedLLM,
    Usage,
)
from .mail import MailNotConfigured, SMTPClient
from .ratelimit import Decision, MemoryRateLimiter, RateLimiter, SQLRateLimiter
from .schema import SchemaNotReady
from .secrets import SecretError, require, secret
from .telemetry import Metrics, configure, metrics_
from .tracing import JSONLExporter, MemoryExporter, Span, Tracer, current_span, redact

__all__ = [
    "LLM",
    "Agent",
    "AgentOutputError",
    "AlreadyDecided",
    "ApprovalError",
    "ApprovalRequest",
    "ApprovalStatus",
    "ApprovalStore",
    "Budget",
    "BudgetExceeded",
    "CaseResult",
    "Completion",
    "Decision",
    "EvalCase",
    "EvalReport",
    "FixedLLM",
    "IntegrationError",
    "IterationLimit",
    "JSONLExporter",
    "LLMError",
    "LLMSettings",
    "MailNotConfigured",
    "MemoryExporter",
    "MemoryRateLimiter",
    "Message",
    "Metrics",
    "NotApproved",
    "OpenAICompatible",
    "RateLimiter",
    "RunContext",
    "SMTPClient",
    "SQLRateLimiter",
    "SchemaNotReady",
    "ScriptedLLM",
    "SecretError",
    "Span",
    "Tracer",
    "Usage",
    "as_prompt",
    "attempts",
    "close",
    "coerce_engine",
    "configure",
    "create_tables",
    "current_span",
    "database_url",
    "env_int",
    "extract_json",
    "is_postgres",
    "load_cases",
    "local_database",
    "make_engine",
    "metrics_",
    "payload_hash",
    "ping",
    "redact",
    "require",
    "run_eval",
    "secret",
]
