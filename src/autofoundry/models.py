"""Strict Pydantic v2 domain models for AUTOFOUNDRY tasks, events, and agent results."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class WorkflowState(StrEnum):
    """Finite workflow states managed by the deterministic orchestrator."""

    PENDING = "PENDING"
    PLANNING = "PLANNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    IMPLEMENTING = "IMPLEMENTING"
    REVIEWING = "REVIEWING"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class AgentRole(StrEnum):
    """Logical roles participating in an AUTOFOUNDRY task lifecycle."""

    ORCHESTRATOR = "orchestrator"
    ARCHITECT = "architect"
    DEVELOPER = "developer"
    REVIEWER = "reviewer"
    VERIFIER = "verifier"
    HUMAN = "human"


class EventType(StrEnum):
    """Event types recorded in the append-only task event ledger."""

    TASK_CREATED = "task.created"
    STATE_TRANSITIONED = "task.state_transitioned"
    PROVIDER_REQUESTED = "provider.requested"
    PROVIDER_FAILED = "provider.failed"
    AGENT_RESULT_RECORDED = "agent.result_recorded"
    AGENT_RESULT_REJECTED = "agent.result_rejected"
    APPROVAL_GRANTED = "human.approval_granted"
    APPROVAL_REJECTED = "human.approval_rejected"
    TASK_FAILED = "task.failed"


class ResultStatus(StrEnum):
    """Normalized outcomes returned by an agent step."""

    SUCCESS = "success"
    CHANGES_REQUESTED = "changes_requested"
    BLOCKED = "blocked"
    FAILED = "failed"


class ReviewFinding(BaseModel):
    """Structured review or verification finding produced by an inspector."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    severity: Literal["low", "medium", "high", "critical"]
    location: str = Field(min_length=1)
    message: str = Field(min_length=1)
    evidence: str | None = None


class TokenUsage(BaseModel):
    """Token accounting metadata reported by a provider adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)

    @property
    def total_tokens(self) -> int:
        """Return total input + output tokens."""
        return self.input_tokens + self.output_tokens


class ProviderFailureMetadata(BaseModel):
    """Structured failure details recorded when a provider invocation fails."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    error_type: str = Field(min_length=1)
    message: str = Field(min_length=1)
    retryable: bool = False
    error_code: str = Field(default="provider_error", min_length=1)
    status_code: int | None = None
    attempts: int = Field(default=1, ge=1)


class ProviderConnectivityReport(BaseModel):
    """Diagnostic report separating config validation from live API connectivity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_name: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    config_valid: bool
    live_checked: bool
    live_connected: bool | None = None
    status: Literal[
        "ok",
        "config_only",
        "config_invalid",
        "auth_failed",
        "connection_failed",
        "timeout",
        "cancelled",
    ]
    message: str = Field(min_length=1)
    latency_ms: float | None = Field(default=None, ge=0.0)


class AgentResult(BaseModel):
    """Untrusted structured output from an agent step, validated at the boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: AgentRole
    status: ResultStatus
    summary: str = Field(min_length=1, max_length=4000)
    artifacts: list[str] = Field(default_factory=list)
    findings: list[ReviewFinding] = Field(default_factory=list)
    recommended_next_state: WorkflowState | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ProviderRequest(BaseModel):
    """Normalized vendor-neutral request sent to a ProviderAdapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    role: AgentRole
    prompt: str = Field(min_length=1)
    system_instruction: str | None = None
    context_artifacts: list[str] = Field(default_factory=list)
    max_output_tokens: int = Field(default=2048, ge=1)
    timeout_seconds: float | None = Field(default=None, gt=0.0, le=3600.0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ProviderResponse(BaseModel):
    """Normalized vendor-neutral response emitted by a ProviderAdapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str = Field(min_length=1)
    provider_name: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    agent_result: AgentResult
    usage: TokenUsage | None = None
    raw_response_id: str | None = None
    latency_ms: float = Field(default=0.0, ge=0.0)
    failure: ProviderFailureMetadata | None = None


class TaskRecord(BaseModel):
    """Current materialized state projection of an AUTOFOUNDRY task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1)
    state: WorkflowState = WorkflowState.PENDING
    retry_count: int = Field(default=0, ge=0)
    max_retries: int = Field(default=3, ge=0, le=20)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TaskEvent(BaseModel):
    """Immutable append-only event record in the task audit log."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sequence_id: int | None = Field(default=None, ge=1)
    event_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    event_type: EventType
    from_state: WorkflowState | None = None
    to_state: WorkflowState | None = None
    actor: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
