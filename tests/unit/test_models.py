"""Unit tests for Pydantic v2 domain models and environment settings."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from kerno.config import Settings
from kerno.models import (
    MAX_VERIFICATION_CHECKS_COUNT,
    MAX_VERIFICATION_MESSAGE_BYTES,
    MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES,
    MAX_VERIFICATION_PAYLOAD_BYTES,
    MAX_VERIFICATION_SUMMARY_BYTES,
    AgentResult,
    AgentRole,
    EventType,
    ResultStatus,
    ReviewFinding,
    TaskRecord,
    TokenUsage,
    VerificationCheck,
    VerificationCheckEvidence,
    VerificationResultPayload,
    WorkflowState,
    validate_verification_payload_limits,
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
    monkeypatch.setenv("KERNO_ENV", "test")
    monkeypatch.setenv("KERNO_DB_PATH", str(custom_db))
    monkeypatch.setenv("KERNO_MAX_RETRIES", "5")
    monkeypatch.setenv("KERNO_LOG_LEVEL", "debug")
    monkeypatch.setenv("KERNO_DEFAULT_PROVIDER", "mock")

    settings = Settings.from_env()
    assert settings.env == "test"
    assert settings.db_path == custom_db
    assert settings.max_retries == 5
    assert settings.log_level == "DEBUG"
    assert settings.default_provider == "mock"


def _make_check_evidence(**overrides: object) -> VerificationCheckEvidence:
    defaults: dict[str, object] = {
        "check": VerificationCheck.PYTEST,
        "command": ["python", "-m", "pytest", "-p", "no:cacheprovider"],
        "status": "passed",
        "exit_code": 0,
        "passed": True,
        "timed_out": False,
        "duration_seconds": 0.25,
        "stdout_excerpt": "1 passed\n",
        "stderr_excerpt": "",
        "stdout_truncated": False,
        "stderr_truncated": False,
        "message": "Check passed.",
    }
    defaults.update(overrides)
    return VerificationCheckEvidence.model_validate(defaults)


def test_verification_models_status_consistency_and_extra_fields() -> None:
    assert EventType.VERIFICATION_RECORDED.value == "verification.recorded"
    assert [c.value for c in VerificationCheck] == [
        "pytest",
        "ruff_check",
        "ruff_format_check",
    ]

    passed = _make_check_evidence()
    failed = _make_check_evidence(
        check=VerificationCheck.RUFF_CHECK,
        command=["python", "-m", "ruff", "check", "--no-cache", "."],
        status="failed",
        exit_code=1,
        passed=False,
        timed_out=False,
        message="Lint failed.",
    )
    timed_out = _make_check_evidence(
        check=VerificationCheck.RUFF_FORMAT_CHECK,
        command=["python", "-m", "ruff", "format", "--check", "--no-cache", "."],
        status="timed_out",
        exit_code=None,
        passed=False,
        timed_out=True,
        message="Timed out.",
    )
    skipped = _make_check_evidence(
        check=VerificationCheck.RUFF_FORMAT_CHECK,
        command=["python", "-m", "ruff", "format", "--check", "--no-cache", "."],
        status="skipped",
        exit_code=None,
        passed=False,
        timed_out=False,
        message="Skipped due to fail-fast.",
    )
    assert passed.status == "passed"
    assert failed.status == "failed"
    assert timed_out.status == "timed_out"
    assert skipped.status == "skipped"

    # Inconsistent status combinations must be rejected.
    bad_combos = [
        {"status": "passed", "exit_code": 1, "passed": True, "timed_out": False},
        {"status": "passed", "exit_code": 0, "passed": False, "timed_out": False},
        {"status": "failed", "exit_code": 0, "passed": False, "timed_out": False},
        {"status": "failed", "exit_code": 1, "passed": True, "timed_out": False},
        {"status": "failed", "exit_code": 1, "passed": False, "timed_out": True},
        {"status": "timed_out", "exit_code": 0, "passed": False, "timed_out": True},
        {"status": "timed_out", "exit_code": None, "passed": False, "timed_out": False},
        {"status": "skipped", "exit_code": 0, "passed": False, "timed_out": False},
        {"status": "skipped", "exit_code": None, "passed": True, "timed_out": False},
    ]
    for combo in bad_combos:
        with pytest.raises(ValidationError):
            _make_check_evidence(**combo)

    # Extra fields (including runtime-only container_name/repo_root/worktree_path) rejected.
    with pytest.raises(ValidationError):
        _make_check_evidence(container_name="kerno-verify-123")

    for forbidden in ("container_name", "repo_root", "worktree_path"):
        with pytest.raises(ValidationError):
            VerificationResultPayload.model_validate(
                {
                    "verification_id": "ver-1",
                    "image": "kerno-test:local",
                    "user": "65534:65534",
                    "worktree_branch": "kerno/t-1",
                    "passed": True,
                    "timed_out": False,
                    "total_duration_seconds": 0.25,
                    "checks": [passed.model_dump(mode="json")],
                    "summary": "All passed.",
                    forbidden: "should-not-persist",
                }
            )

    # Aggregate passed/timed_out mismatch rejected.
    with pytest.raises(ValidationError):
        VerificationResultPayload(
            verification_id="ver-bad",
            image="kerno-test:local",
            user="65534:65534",
            worktree_branch="kerno/t-1",
            passed=True,
            timed_out=False,
            total_duration_seconds=0.5,
            checks=[failed],
            summary="Inconsistent passed flag.",
        )


def test_verification_payload_utf8_byte_bounds_and_total_limit() -> None:
    # Multibyte UTF-8 characters: "é" is 2 bytes, "🚀" is 4 bytes.
    max_stdout_ok = "é" * (MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES // 2)
    ev = _make_check_evidence(stdout_excerpt=max_stdout_ok, stderr_excerpt="")
    assert len(ev.stdout_excerpt.encode("utf-8")) == MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES

    with pytest.raises(ValidationError):
        _make_check_evidence(stdout_excerpt=max_stdout_ok + "a")

    with pytest.raises(ValidationError):
        _make_check_evidence(
            stderr_excerpt="🚀" * ((MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES // 4) + 1)
        )

    with pytest.raises(ValidationError):
        _make_check_evidence(message="é" * ((MAX_VERIFICATION_MESSAGE_BYTES // 2) + 1))

    with pytest.raises(ValidationError):
        VerificationResultPayload(
            verification_id="ver-sum",
            image="kerno-test:local",
            user="65534:65534",
            worktree_branch="kerno/t-1",
            passed=True,
            timed_out=False,
            total_duration_seconds=0.1,
            checks=[ev],
            summary="é" * ((MAX_VERIFICATION_SUMMARY_BYTES // 2) + 1),
        )

    # Exceeding MAX_VERIFICATION_CHECKS_COUNT is rejected.
    with pytest.raises(ValidationError):
        VerificationResultPayload(
            verification_id="ver-many",
            image="kerno-test:local",
            user="65534:65534",
            worktree_branch="kerno/t-1",
            passed=True,
            timed_out=False,
            total_duration_seconds=0.1,
            checks=[_make_check_evidence() for _ in range(MAX_VERIFICATION_CHECKS_COUNT + 1)],
            summary="Too many checks.",
        )

    # Compact JSON > MAX_VERIFICATION_PAYLOAD_BYTES rejected by payload validator.
    heavy_check = _make_check_evidence(
        stdout_excerpt="A" * MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES,
        stderr_excerpt="B" * MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES,
    )
    heavy_payload = VerificationResultPayload(
        verification_id="ver-heavy",
        image="kerno-test:local",
        user="65534:65534",
        worktree_branch="kerno/t-1",
        passed=True,
        timed_out=False,
        total_duration_seconds=1.0,
        checks=[heavy_check for _ in range(5)],
        summary="Exceeds 32 KiB total JSON limit.",
    )
    assert len(heavy_payload.model_dump_json().encode("utf-8")) > MAX_VERIFICATION_PAYLOAD_BYTES
    with pytest.raises(ValueError, match="bytes"):
        validate_verification_payload_limits(heavy_payload)


def test_verification_payload_worktree_fingerprint_validation() -> None:
    good_fp = "a" * 64
    payload = VerificationResultPayload(
        verification_id="ver-fp-ok",
        image="kerno-test:local",
        user="65534:65534",
        worktree_branch="kerno/t-1",
        head_commit="b" * 40,
        worktree_fingerprint=good_fp,
        worktree_ignored_policy="included",
        passed=True,
        timed_out=False,
        total_duration_seconds=0.1,
        checks=[_make_check_evidence()],
        summary="Passed with fingerprint.",
    )
    assert payload.worktree_fingerprint == good_fp
    assert payload.worktree_ignored_policy == "included"

    # Uppercase or wrong-length SHA-256 rejected.
    for bad_fp in ("A" * 64, "a" * 63, "z" * 64):
        with pytest.raises(ValidationError):
            VerificationResultPayload(
                verification_id="ver-fp-bad",
                image="kerno-test:local",
                user="65534:65534",
                worktree_branch="kerno/t-1",
                worktree_fingerprint=bad_fp,
                worktree_ignored_policy="included",
                passed=True,
                timed_out=False,
                total_duration_seconds=0.1,
                checks=[_make_check_evidence()],
                summary="Bad fp.",
            )

    # Half-populated fingerprint / ignored_policy rejected.
    with pytest.raises(ValidationError, match="both be set"):
        VerificationResultPayload(
            verification_id="ver-fp-half-1",
            image="kerno-test:local",
            user="65534:65534",
            worktree_branch="kerno/t-1",
            worktree_fingerprint=good_fp,
            passed=True,
            timed_out=False,
            total_duration_seconds=0.1,
            checks=[_make_check_evidence()],
            summary="Missing policy.",
        )
    with pytest.raises(ValidationError, match="both be set"):
        VerificationResultPayload(
            verification_id="ver-fp-half-2",
            image="kerno-test:local",
            user="65534:65534",
            worktree_branch="kerno/t-1",
            worktree_ignored_policy="included",
            passed=True,
            timed_out=False,
            total_duration_seconds=0.1,
            checks=[_make_check_evidence()],
            summary="Missing fingerprint.",
        )
