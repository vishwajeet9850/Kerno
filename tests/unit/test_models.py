"""Unit tests for Pydantic v2 domain models and environment settings."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from autofoundry.config import Settings
from autofoundry.models import (
    AgentResult,
    AgentRole,
    ResultStatus,
    ReviewFinding,
    TaskRecord,
    TokenUsage,
    WorkflowState,
)

pytestmark = pytest.mark.unit


def test_task_record_defaults_and_immutability() -> None:
    task = TaskRecord(
        task_id="task_001",
        title="Build parser",
        description="Implement safe config parser",
    )
    assert task.state == WorkflowState.PENDING
    assert task.retry_count == 0
    assert task.max_retries == 3

    with pytest.raises(ValidationError):
        task.state = WorkflowState.COMPLETED  # type: ignore[misc]


def test_models_reject_extra_fields() -> None:
    with pytest.raises(ValidationError):
        AgentResult(
            role=AgentRole.ARCHITECT,
            status=ResultStatus.SUCCESS,
            summary="Done",
            unexpected_field="boom",  # type: ignore[call-arg]
        )


def test_agent_result_confidence_and_token_usage() -> None:
    finding = ReviewFinding(
        severity="high",
        location="src/app.py:42",
        message="Unvalidated input path",
        evidence="Path join accepts '..'",
    )
    result = AgentResult(
        role=AgentRole.REVIEWER,
        status=ResultStatus.CHANGES_REQUESTED,
        summary="Found path traversal risk.",
        findings=[finding],
        recommended_next_state=WorkflowState.IMPLEMENTING,
        confidence=0.92,
    )
    assert result.findings[0].severity == "high"
    usage = TokenUsage(input_tokens=120, output_tokens=45)
    assert usage.total_tokens == 165

    with pytest.raises(ValidationError):
        AgentResult(
            role=AgentRole.ARCHITECT,
            status=ResultStatus.SUCCESS,
            summary="Invalid confidence",
            confidence=1.5,
        )


def test_settings_from_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    custom_db = tmp_path / "custom.db"
    monkeypatch.setenv("AUTOFOUNDRY_ENV", "test")
    monkeypatch.setenv("AUTOFOUNDRY_DB_PATH", str(custom_db))
    monkeypatch.setenv("AUTOFOUNDRY_MAX_RETRIES", "5")
    monkeypatch.setenv("AUTOFOUNDRY_LOG_LEVEL", "debug")
    monkeypatch.setenv("AUTOFOUNDRY_DEFAULT_PROVIDER", "mock")

    settings = Settings.from_env()
    assert settings.env == "test"
    assert settings.db_path == custom_db
    assert settings.max_retries == 5
    assert settings.log_level == "DEBUG"
    assert settings.default_provider == "mock"
