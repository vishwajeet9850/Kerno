"""Unit tests for Pydantic v2 domain models and environment settings."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from kerno.config import Settings
from kerno.models import (
    MAX_PATCH_EVENT_PAYLOAD_BYTES,
    MAX_PATCH_REVERT_PAYLOAD_BYTES,
    MAX_PATCH_STATUS_LINES_COUNT,
    MAX_RESULT_PATCH_BYTES,
    MAX_REVIEW_DIFF_BYTES,
    MAX_REVIEW_DIFF_FILES_COUNT,
    MAX_VERIFICATION_CHECKS_COUNT,
    MAX_VERIFICATION_MESSAGE_BYTES,
    MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES,
    MAX_VERIFICATION_PAYLOAD_BYTES,
    MAX_VERIFICATION_SUMMARY_BYTES,
    AgentResult,
    AgentRole,
    EventType,
    PatchAppliedPayload,
    PatchRevertedPayload,
    PatchRevertRequestedPayload,
    ProposedPatch,
    ResultStatus,
    ReviewFinding,
    TaskRecord,
    TokenUsage,
    VerificationCheck,
    VerificationCheckEvidence,
    VerificationResultPayload,
    WorkflowState,
    WorktreeDiffContext,
    extract_unified_diff_paths,
    validate_agent_result_limits,
    validate_patch_applied_payload_limits,
    validate_patch_revert_requested_payload_limits,
    validate_patch_reverted_payload_limits,
    validate_verification_payload_limits,
    validate_worktree_diff_context_limits,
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


_VALID_SIMPLE_DIFF = (
    "diff --git a/app.py b/app.py\n"
    "index 1111111..2222222 100644\n"
    "--- a/app.py\n"
    "+++ b/app.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def value() -> int:\n"
    "-    return 1\n"
    "+    return 2\n"
)


def test_proposed_patch_validation_and_role_restriction() -> None:
    patch = ProposedPatch(unified_diff=_VALID_SIMPLE_DIFF)
    digest = patch.compute_sha256()
    assert len(digest) == 64
    assert ProposedPatch(unified_diff=_VALID_SIMPLE_DIFF, sha256=digest).sha256 == digest

    # New file, delete file, plain unified diff without diff --git, and CRLF are accepted.
    new_file_diff = "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,1 @@\n+hello\n"
    delete_file_diff = "--- a/old.txt\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-bye\n"
    crlf_diff = _VALID_SIMPLE_DIFF.replace("\n", "\r\n")
    assert ProposedPatch(unified_diff=new_file_diff).format == "unified_diff"
    assert ProposedPatch(unified_diff=delete_file_diff).format == "unified_diff"
    assert ProposedPatch(unified_diff=crlf_diff).unified_diff == crlf_diff

    # Only DEVELOPER may carry proposed_patch.
    dev_res = AgentResult(
        role=AgentRole.DEVELOPER,
        status=ResultStatus.SUCCESS,
        summary="Propose returning 2.",
        proposed_patch=patch,
    )
    assert dev_res.proposed_patch == patch
    for role in (AgentRole.ARCHITECT, AgentRole.REVIEWER, AgentRole.VERIFIER):
        with pytest.raises(ValidationError):
            AgentResult(
                role=role,
                status=ResultStatus.SUCCESS,
                summary="Should not carry patch.",
                proposed_patch=patch,
            )

    # Bad sha256 format or digest mismatch rejected.
    with pytest.raises(ValidationError):
        ProposedPatch(unified_diff=_VALID_SIMPLE_DIFF, sha256="not-a-sha")
    with pytest.raises(ValidationError):
        ProposedPatch(unified_diff=_VALID_SIMPLE_DIFF, sha256="0" * 64)
    with pytest.raises(ValidationError):
        ProposedPatch(unified_diff=_VALID_SIMPLE_DIFF, format="git_bundle")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        ProposedPatch(unified_diff=_VALID_SIMPLE_DIFF, extra="x")  # type: ignore[call-arg]

    # Exact UTF-8 byte cap enforced (including multibyte UTF-8 characters).
    header = "--- a/u.txt\n+++ b/u.txt\n@@ -0,0 +1,1 @@\n+"
    trailer = "\n"
    remaining = MAX_RESULT_PATCH_BYTES - len((header + trailer).encode("utf-8"))
    n_emoji, rem = divmod(remaining, 4)
    exact_diff = header + ("🚀" * n_emoji) + ("a" * rem) + trailer
    assert len(exact_diff.encode("utf-8")) == MAX_RESULT_PATCH_BYTES
    assert ProposedPatch(unified_diff=exact_diff).unified_diff == exact_diff
    with pytest.raises(ValidationError):
        ProposedPatch(unified_diff=exact_diff[:-1] + "aa\n")

    # Malformed or unsafe unified diffs rejected.
    bad_diffs = [
        "",
        "   \n",
        "rm -rf /\n",
        "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-a\n+b\x00\n",
        "--- a/app.py\n",
        "--- a/app.py\n+++ b/app.py\n",
        "--- /dev/null\n+++ /dev/null\n@@ -0,0 +0,0 @@\n",
        "--- a/app.py\n+++ b/app.py\n@@ -bad +1 @@\n-a\n+b\n",
        "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n-a\n+b\n",
        "--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,1 @@\n-a\n+b\n+c\n",
        "--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,1 @@\n*invalid\n",
        "diff --git a/x b/x\nGIT binary patch\nliteral 0\n",
        "--- a/../escape.py\n+++ b/../escape.py\n@@ -1 +1 @@\n-a\n+b\n",
        "--- /etc/passwd\n+++ /etc/passwd\n@@ -1 +1 @@\n-a\n+b\n",
        "--- a/C:\\win.py\n+++ b/C:\\win.py\n@@ -1 +1 @@\n-a\n+b\n",
        "--- a/.git/config\n+++ b/.git/config\n@@ -1 +1 @@\n-a\n+b\n",
        '--- "a/quoted.py"\n+++ "b/quoted.py"\n@@ -1 +1 @@\n-a\n+b\n',
        "diff --git a/only_header.py b/only_header.py\nindex 111..222 100644\n",
        "diff --git a/.git/HEAD b/.git/HEAD\n"
        "--- a/.git/HEAD\n"
        "+++ b/.git/HEAD\n"
        "@@ -1 +1 @@\n-a\n+b\n",
    ]
    for bad in bad_diffs:
        with pytest.raises(ValidationError):
            ProposedPatch(unified_diff=bad)

    # model_construct bypasses are still caught by validate_agent_result_limits.
    bypassed = AgentResult.model_construct(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="bypass",
        artifacts=[],
        findings=[],
        proposed_patch=patch,
        recommended_next_state=None,
        confidence=1.0,
        metadata={},
    )
    with pytest.raises(ValueError, match="developer"):
        validate_agent_result_limits(bypassed)


def test_patch_applied_payload_validation_and_limits() -> None:
    assert EventType.PATCH_APPLIED.value == "workspace.patch_applied"
    payload = PatchAppliedPayload(
        source_event_id="evt_dev_1",
        source_request_id="req_1",
        patch_sha256="a" * 64,
        patch_bytes=128,
        worktree_branch="kerno/task-1",
        base_commit="b" * 40,
        worktree_fingerprint="c" * 64,
        status_lines=[" M app.py"],
        summary="Patch applied.",
    )
    validate_patch_applied_payload_limits(payload)
    assert payload.worktree_ignored_policy == "included"
    assert payload.checked is True
    assert payload.applied is True

    # Extra host paths and invalid digests/flags are rejected.
    with pytest.raises(ValidationError):
        PatchAppliedPayload.model_validate(
            {**payload.model_dump(), "worktree_path": "/abs/host/worktree"}
        )
    with pytest.raises(ValidationError):
        PatchAppliedPayload.model_validate({**payload.model_dump(), "patch_sha256": "BAD"})
    with pytest.raises(ValidationError):
        PatchAppliedPayload.model_validate({**payload.model_dump(), "applied": False})
    with pytest.raises(ValidationError):
        PatchAppliedPayload.model_validate(
            {**payload.model_dump(), "status_lines": ["x"] * (MAX_PATCH_STATUS_LINES_COUNT + 1)}
        )
    assert MAX_PATCH_EVENT_PAYLOAD_BYTES > 0


def test_patch_revert_models_and_extract_paths() -> None:
    assert EventType.PATCH_REVERT_REQUESTED.value == "workspace.patch_revert_requested"
    assert EventType.PATCH_REVERTED.value == "workspace.patch_reverted"
    multi_diff = (
        "diff --git a/calc.py b/calc.py\n"
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1 +1 @@\n-a\n+b\n"
        "diff --git a/sub/new.txt b/sub/new.txt\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/sub/new.txt\n"
        "@@ -0,0 +1,1 @@\n+hi\n"
    )
    assert extract_unified_diff_paths(multi_diff) == frozenset({"calc.py", "sub/new.txt"})

    req = PatchRevertRequestedPayload(
        patch_applied_event_id="evt_app_1",
        source_event_id="evt_dev_1",
        source_request_id="req_1",
        verification_event_id="evt_ver_1",
        patch_sha256="a" * 64,
        patch_bytes=120,
        worktree_branch="kerno/t-1",
        base_commit="b" * 40,
        expected_worktree_fingerprint="c" * 64,
        expected_preserved_ignored_fingerprint="d" * 64,
        reason="Verification failed",
        summary="Intent recorded.",
    )
    validate_patch_revert_requested_payload_limits(req)
    rev = PatchRevertedPayload(
        revert_requested_event_id="evt_req_1",
        patch_applied_event_id="evt_app_1",
        source_event_id="evt_dev_1",
        source_request_id="req_1",
        verification_event_id="evt_ver_1",
        patch_sha256="a" * 64,
        patch_bytes=120,
        worktree_branch="kerno/t-1",
        base_commit="b" * 40,
        reverted_worktree_fingerprint="e" * 64,
        preserved_ignored_fingerprint="d" * 64,
        reason="Verification failed",
        summary="Patch reversed.",
    )
    validate_patch_reverted_payload_limits(rev)
    with pytest.raises(ValidationError):
        PatchRevertedPayload.model_validate({**rev.model_dump(), "clean": False})
    with pytest.raises(ValidationError):
        PatchRevertRequestedPayload.model_validate({**req.model_dump(), "worktree_path": "/abs"})
    assert MAX_PATCH_REVERT_PAYLOAD_BYTES > 0


def test_worktree_diff_context_validation_and_limits() -> None:
    ctx = WorktreeDiffContext(
        branch="kerno/t-1",
        head_commit="a" * 40,
        worktree_fingerprint="b" * 64,
        diff_text="diff --git a/a.py b/a.py\n-1\n+2\n",
        truncated=False,
        untracked_files=["new.py"],
    )
    validate_worktree_diff_context_limits(ctx)

    # Exact UTF-8 byte boundary enforced on diff_text.
    n_emoji, rem = divmod(MAX_REVIEW_DIFF_BYTES, 4)
    exact_text = ("🚀" * n_emoji) + ("a" * rem)
    assert len(exact_text.encode("utf-8")) == MAX_REVIEW_DIFF_BYTES
    WorktreeDiffContext(
        branch="kerno/t-1",
        head_commit="a" * 40,
        worktree_fingerprint="b" * 64,
        diff_text=exact_text,
    )
    with pytest.raises(ValidationError):
        WorktreeDiffContext(
            branch="kerno/t-1",
            head_commit="a" * 40,
            worktree_fingerprint="b" * 64,
            diff_text=exact_text + "x",
        )
    with pytest.raises(ValidationError):
        WorktreeDiffContext(
            branch="kerno/t-1",
            head_commit="a" * 40,
            worktree_fingerprint="BAD",
        )
    with pytest.raises(ValidationError):
        WorktreeDiffContext(
            branch="kerno/t-1",
            head_commit="a" * 40,
            worktree_fingerprint="b" * 64,
            untracked_files=["f"] * (MAX_REVIEW_DIFF_FILES_COUNT + 1),
        )
    with pytest.raises(ValidationError):
        WorktreeDiffContext.model_validate({**ctx.model_dump(), "worktree_path": "/abs/path"})

    bypassed = WorktreeDiffContext.model_construct(
        branch="kerno/t-1",
        head_commit="a" * 40,
        worktree_fingerprint="b" * 64,
        worktree_ignored_policy="included",
        diff_text=exact_text + "x",
        truncated=False,
        untracked_files=[],
        untracked_truncated=False,
    )
    with pytest.raises(ValueError, match="diff_text"):
        validate_worktree_diff_context_limits(bypassed)
