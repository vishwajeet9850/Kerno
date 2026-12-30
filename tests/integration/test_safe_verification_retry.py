"""Offline tests for M2 Slice 7 Part 2: explicit human-invoked verification retry & revert.

Note: These tests do NOT use fake Docker as evidence of real Docker behavior.
Verification events are recorded directly via ``Orchestrator.record_verification_result()``
pinned to real ``GitWorktreeManager.snapshot()`` outputs against temporary Git repos.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from kerno import (
    AgentResult,
    AgentRole,
    EventType,
    GitWorktreeManager,
    InvalidStateTransitionError,
    MockProvider,
    Orchestrator,
    PatchRevertedPayload,
    PatchRevertRequestedPayload,
    ProposedPatch,
    ResultStatus,
    SQLiteTaskEventStore,
    TaskEvent,
    VerificationCheck,
    VerificationCheckEvidence,
    VerificationResultPayload,
    WorkflowState,
    extract_unified_diff_paths,
)
from kerno.cli import main as cli_main
from kerno.orchestrator import PATCH_REVERT_ACTOR, VERIFIED_PATCH_RETRY_SCOPE
from kerno.security import redact_text

pytestmark = pytest.mark.integration

_TEST_SECRET = "sk-proj-RetrySecretDoNotLeak1234567890"  # noqa: S105


def _git(repo: Path, *args: str) -> str:
    git_exe = shutil.which("git")
    assert git_exe is not None, "git executable required for safe retry tests"
    proc = subprocess.run(
        [git_exe, *args],
        cwd=str(repo),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _snapshot_tree_including_ignored(root: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if ".git" in rel.parts or ".kerno" in rel.parts:
            continue
        if p.is_file():
            snapshot[rel.as_posix()] = p.read_bytes()
    return snapshot


def _init_repo_with_worktree_and_ignored(
    tmp_path: Path,
    name: str,
    task_id: str,
) -> tuple[Path, Path, str, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.name", "Kerno Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text(
        ".kerno/\n.env\nignored_dir/\n*.local.log\n", encoding="utf-8", newline="\n"
    )
    (repo / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "obsolete.txt").write_text("remove me\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".gitignore", "calc.py", "obsolete.txt")
    _git(repo, "commit", "-m", "Initial commit")
    base_sha = _git(repo, "rev-parse", "HEAD")

    info = GitWorktreeManager(repo).create(task_id)
    wt_path = Path(info.worktree_path).resolve()

    # Create pre-existing ignored user data inside the task worktree only.
    (wt_path / ".env").write_text("LOCAL_FLAG=keep-me\n", encoding="utf-8", newline="\n")
    (wt_path / "ignored_dir").mkdir()
    (wt_path / "ignored_dir" / "notes.txt").write_text(
        "user local notes\n", encoding="utf-8", newline="\n"
    )
    clean_fp = GitWorktreeManager(repo).snapshot(task_id).fingerprint
    return repo.resolve(), wt_path, base_sha, clean_fp


def _attempt_1_diff() -> str:
    return (
        "diff --git a/calc.py b/calc.py\n"
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a - b\n"
        "+    return a * b\n"
        "diff --git a/sub/generated.txt b/sub/generated.txt\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/sub/generated.txt\n"
        "@@ -0,0 +1,1 @@\n"
        "+bad attempt\n"
        "diff --git a/obsolete.txt b/obsolete.txt\n"
        "deleted file mode 100644\n"
        "--- a/obsolete.txt\n"
        "+++ /dev/null\n"
        "@@ -1,1 +0,0 @@\n"
        "-remove me\n"
    )


def _attempt_2_diff() -> str:
    return (
        "diff --git a/calc.py b/calc.py\n"
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )


def _setup_failed_verification_task(
    db_path: Path,
    repo: Path,
    task_id: str,
    capsys: pytest.CaptureFixture[str],
    *,
    diff_text: str | None = None,
    max_retries: int = 2,
    passed: bool = False,
    timed_out: bool = False,
) -> dict[str, str]:
    patch_diff = _attempt_1_diff() if diff_text is None else diff_text
    patch_sha = hashlib.sha256(patch_diff.encode("utf-8")).hexdigest()

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        mock = MockProvider(
            scripted_results=[
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Plan: fix add().",
                    recommended_next_state=WorkflowState.AWAITING_APPROVAL,
                ),
                AgentResult(
                    role=AgentRole.DEVELOPER,
                    status=ResultStatus.SUCCESS,
                    summary="Attempt 1 patch.",
                    proposed_patch=ProposedPatch(unified_diff=patch_diff),
                    recommended_next_state=WorkflowState.REVIEWING,
                ),
            ]
        )
        orch = Orchestrator(store, providers={"mock": mock})
        orch.create_task(
            title=f"Retry task {task_id}",
            description="Fix add() safely.",
            max_retries=max_retries,
            task_id=task_id,
        )
        orch.plan_task(task_id, provider_name="mock")
        orch.approve_task(task_id)
        env_redactor, env_err = GitWorktreeManager(repo).build_env_secret_redactor(task_id)
        assert env_redactor is not None and env_err is None
        orch.develop_task(
            task_id,
            provider_name="mock",
            secret_redactor=env_redactor,
            secret_redactor_error=env_err,
        )
        dev_ev_id = orch.get_history(task_id)[-1].event_id
    finally:
        store.close()

    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "apply-patch",
                task_id,
                "--repo",
                str(repo),
                "--expected-sha256",
                patch_sha,
            ]
        )
        == 0
    )
    apply_out = json.loads(capsys.readouterr().out)
    patch_applied_ev_id = apply_out["event"]["event_id"]

    snap = GitWorktreeManager(repo).snapshot(task_id)
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        orch.transition_task(task_id, WorkflowState.REVIEWING)
        orch.transition_task(task_id, WorkflowState.VERIFYING)
        task = orch.get_task(task_id)
        status = "timed_out" if timed_out else ("passed" if passed else "failed")
        exit_code = None if timed_out else (0 if passed else 1)
        ver_ev = orch.record_verification_result(
            task_id,
            VerificationResultPayload(
                verification_id=f"ver-{task_id}",
                image="kerno-test-runner:local",
                user="65534:65534",
                worktree_branch=snap.branch,
                head_commit=snap.head_commit_sha,
                worktree_fingerprint=snap.fingerprint,
                worktree_ignored_policy=snap.ignored_policy,
                passed=passed and not timed_out,
                timed_out=timed_out,
                total_duration_seconds=0.4,
                checks=[
                    VerificationCheckEvidence(
                        check=VerificationCheck.PYTEST,
                        command=["python", "-m", "pytest", "-p", "no:cacheprovider"],
                        status=status,
                        exit_code=exit_code,
                        passed=passed and not timed_out,
                        timed_out=timed_out,
                        duration_seconds=0.4,
                        stdout_excerpt="1 failed\n" if not passed else "1 passed\n",
                        stderr_excerpt="",
                        stdout_truncated=False,
                        stderr_truncated=False,
                        message=f"Recorded directly for offline retry test ({status}).",
                    )
                ],
                summary=f"Offline verification evidence ({status}).",
            ),
            expected_state=task.state,
            expected_retry_count=task.retry_count,
        )
        ver_ev_id = ver_ev.event_id
    finally:
        store.close()

    return {
        "dev_ev_id": dev_ev_id,
        "patch_applied_ev_id": patch_applied_ev_id,
        "ver_ev_id": ver_ev_id,
        "patch_sha": patch_sha,
        "dirty_fp": snap.fingerprint,
    }


def test_prepare_retry_success_preserves_evidence_ignored_data_and_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, base_sha, clean_fp_before = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_ok", "retry-ok"
    )
    db_path = tmp_path / "retry_ok.db"
    main_before = _snapshot_tree_including_ignored(repo)
    env_before = (wt_path / ".env").read_bytes()
    notes_before = (wt_path / "ignored_dir" / "notes.txt").read_bytes()

    ids = _setup_failed_verification_task(db_path, repo, "retry-ok", capsys, max_retries=2)
    assert (wt_path / "sub" / "generated.txt").exists()
    assert not (wt_path / "obsolete.txt").exists()
    assert "return a * b" in (wt_path / "calc.py").read_text(encoding="utf-8")

    # Verify git reset / git clean are never executed during prepare-retry.
    git_calls: list[list[str]] = []
    real_run_git = GitWorktreeManager._run_git
    real_run_git_bytes = GitWorktreeManager._run_git_bytes

    def spy_run_git(self: GitWorktreeManager, args: list[str], **kw: Any) -> Any:
        git_calls.append(list(args))
        return real_run_git(self, args, **kw)

    def spy_run_git_bytes(self: GitWorktreeManager, args: list[str], **kw: Any) -> Any:
        git_calls.append(list(args))
        return real_run_git_bytes(self, args, **kw)

    monkeypatch.setattr(GitWorktreeManager, "_run_git", spy_run_git)
    monkeypatch.setattr(GitWorktreeManager, "_run_git_bytes", spy_run_git_bytes)

    rc = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "prepare-retry",
            "retry-ok",
            "--repo",
            str(repo),
            "--verification-event-id",
            ids["ver_ev_id"],
            "--actor",
            "human:op1",
            "--reason",
            f"Undo bad attempt ({_TEST_SECRET})",
        ]
    )
    assert rc == 0
    raw_out = capsys.readouterr().out
    assert _TEST_SECRET not in raw_out
    out = json.loads(raw_out)
    assert out["resumed_from_intent"] is False
    assert out["reverted"] is True
    assert out["task"]["state"] == WorkflowState.IMPLEMENTING.value
    assert out["task"]["retry_count"] == 1
    assert out["transition_event"]["payload"]["retry_scope"] == VERIFIED_PATCH_RETRY_SCOPE
    assert "[REDACTED]" in out["transition_event"]["payload"]["reason"]

    # Confirm zero git reset / git clean calls.
    for cmd in git_calls:
        assert "reset" not in cmd
        assert "clean" not in cmd

    # Worktree restored cleanly to base state, sub/ removed, obsolete.txt restored, ignored kept.
    assert (wt_path / "calc.py").read_text(encoding="utf-8") == (
        "def add(a: int, b: int) -> int:\n    return a - b\n"
    )
    assert not (wt_path / "sub" / "generated.txt").exists()
    assert not (wt_path / "sub").exists()
    assert (wt_path / "obsolete.txt").read_text(encoding="utf-8") == "remove me\n"
    assert (wt_path / ".env").read_bytes() == env_before
    assert (wt_path / "ignored_dir" / "notes.txt").read_bytes() == notes_before
    assert GitWorktreeManager(repo).status("retry-ok").clean is True
    assert GitWorktreeManager(repo).snapshot("retry-ok").fingerprint == clean_fp_before

    # Main checkout completely untouched.
    assert _snapshot_tree_including_ignored(repo) == main_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha

    # SQLite preserves all failed evidence immutably and has no leaked secret.
    conn = sqlite3.connect(str(db_path))
    try:
        dump = "\n".join(conn.iterdump())
    finally:
        conn.close()
    assert _TEST_SECRET not in dump

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        history = orch.get_history("retry-ok")
        types = [e.event_type for e in history]
        assert EventType.AGENT_RESULT_RECORDED in types
        assert EventType.PATCH_APPLIED in types
        assert EventType.VERIFICATION_RECORDED in types
        assert EventType.PATCH_REVERT_REQUESTED in types
        assert EventType.PATCH_REVERTED in types
        assert orch.check_task_integrity("retry-ok").healthy is True
        assert orch.check_store_integrity().healthy is True

        # Replacement Attempt 2 Developer patch can now be recorded and applied cleanly.
        patch2 = _attempt_2_diff()
        sha2 = hashlib.sha256(patch2.encode("utf-8")).hexdigest()
        orch.record_agent_result(
            "retry-ok",
            AgentResult(
                role=AgentRole.DEVELOPER,
                status=ResultStatus.SUCCESS,
                summary="Attempt 2 fix.",
                proposed_patch=ProposedPatch(unified_diff=patch2),
            ),
            secret_redactor=redact_text,
        )
    finally:
        store.close()

    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "apply-patch",
                "retry-ok",
                "--repo",
                str(repo),
                "--expected-sha256",
                sha2,
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert "return a + b" in (wt_path / "calc.py").read_text(encoding="utf-8")
    assert (wt_path / ".env").read_bytes() == env_before


def test_prepare_retry_rejects_retry_limit_passing_verification_and_agent_actor(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Retry limit exhausted (max_retries=0) refuses with zero Git or SQLite mutation.
    repo_lim, wt_lim, _sha_lim, _clean_lim = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_lim", "retry-lim"
    )
    db_lim = tmp_path / "lim.db"
    ids_lim = _setup_failed_verification_task(db_lim, repo_lim, "retry-lim", capsys, max_retries=0)
    wt_lim_before = _snapshot_tree_including_ignored(wt_lim)
    rc_lim = cli_main(
        [
            "--db",
            str(db_lim),
            "--json",
            "task",
            "prepare-retry",
            "retry-lim",
            "--repo",
            str(repo_lim),
            "--verification-event-id",
            ids_lim["ver_ev_id"],
        ]
    )
    assert rc_lim == 1
    assert "retry" in capsys.readouterr().err.lower()
    assert _snapshot_tree_including_ignored(wt_lim) == wt_lim_before

    # 2. Passing verification refused.
    repo_pass, wt_pass, _sha_p, _clean_p = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_pass", "retry-pass"
    )
    db_pass = tmp_path / "pass.db"
    ids_pass = _setup_failed_verification_task(
        db_pass, repo_pass, "retry-pass", capsys, max_retries=2, passed=True
    )
    wt_pass_before = _snapshot_tree_including_ignored(wt_pass)
    rc_pass = cli_main(
        [
            "--db",
            str(db_pass),
            "--json",
            "task",
            "prepare-retry",
            "retry-pass",
            "--repo",
            str(repo_pass),
            "--verification-event-id",
            ids_pass["ver_ev_id"],
        ]
    )
    assert rc_pass == 1
    assert "passed" in capsys.readouterr().err.lower()
    assert _snapshot_tree_including_ignored(wt_pass) == wt_pass_before

    # 3. Agent/LLM actor refused (no automatic LLM-triggered retries).
    repo_ag, wt_ag, _sha_ag, _clean_ag = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_ag", "retry-ag"
    )
    db_ag = tmp_path / "ag.db"
    _setup_failed_verification_task(db_ag, repo_ag, "retry-ag", capsys, max_retries=2)
    wt_ag_before = _snapshot_tree_including_ignored(wt_ag)
    rc_ag = cli_main(
        [
            "--db",
            str(db_ag),
            "--json",
            "task",
            "prepare-retry",
            "retry-ag",
            "--repo",
            str(repo_ag),
            "--actor",
            "developer",
        ]
    )
    assert rc_ag == 1
    assert "cannot prepare verification retry" in capsys.readouterr().err.lower()
    assert _snapshot_tree_including_ignored(wt_ag) == wt_ag_before

    # 4. Direct transition_task cannot spoof retry_scope="verified_patch_retry".
    store = SQLiteTaskEventStore(db_ag)
    store.initialize()
    try:
        orch = Orchestrator(store)
        with pytest.raises(InvalidStateTransitionError, match="complete_verification_retry"):
            orch.transition_task(
                "retry-ag",
                WorkflowState.IMPLEMENTING,
                payload={"retry_scope": VERIFIED_PATCH_RETRY_SCOPE},
            )
    finally:
        store.close()


def test_prepare_retry_refuses_worktree_and_ignored_drift(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, _base_sha, _clean_fp = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_drift", "retry-drift"
    )
    db_path = tmp_path / "drift.db"
    main_before = _snapshot_tree_including_ignored(repo)
    _setup_failed_verification_task(db_path, repo, "retry-drift", capsys)

    # Extra untracked user file causes fingerprint drift -> refused without deleting anything.
    (wt_path / "user_draft.txt").write_text("do not delete\n", encoding="utf-8", newline="\n")
    rc_untracked = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "prepare-retry",
            "retry-drift",
            "--repo",
            str(repo),
        ]
    )
    assert rc_untracked == 1
    assert "drift" in capsys.readouterr().err.lower()
    assert (wt_path / "user_draft.txt").read_text(encoding="utf-8") == "do not delete\n"
    assert "return a * b" in (wt_path / "calc.py").read_text(encoding="utf-8")
    (wt_path / "user_draft.txt").unlink()

    # Modifying a pre-existing ignored file also causes drift -> refused without touching .env.
    (wt_path / ".env").write_text("LOCAL_FLAG=modified\n", encoding="utf-8", newline="\n")
    rc_ignored = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "prepare-retry",
            "retry-drift",
            "--repo",
            str(repo),
        ]
    )
    assert rc_ignored == 1
    assert "drift" in capsys.readouterr().err.lower()
    assert (wt_path / ".env").read_text(encoding="utf-8") == "LOCAL_FLAG=modified\n"

    # Zero revert intent events recorded, task still in VERIFYING, main untouched.
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        assert orch.get_task("retry-drift").state == WorkflowState.VERIFYING
        assert orch.get_task("retry-drift").retry_count == 0
        assert all(
            e.event_type not in {EventType.PATCH_REVERT_REQUESTED, EventType.PATCH_REVERTED}
            for e in orch.get_history("retry-drift")
        )
        assert orch.check_task_integrity("retry-drift").healthy is True
    finally:
        store.close()
    assert _snapshot_tree_including_ignored(repo) == main_before


def test_prepare_retry_recovers_after_intent_crash_and_post_revert_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Case A: Simulated crash after Phase 1 (intent persisted, worktree still dirty).
    repo_a, _wt_a, _sha_a, clean_a = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_rec_a", "rec-a"
    )
    db_a = tmp_path / "rec_a.db"
    ids_a = _setup_failed_verification_task(db_a, repo_a, "rec-a", capsys)

    real_revert_patch = GitWorktreeManager.revert_patch

    def fail_before_git_reverse(self: GitWorktreeManager, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated crash before git apply --reverse")

    monkeypatch.setattr(GitWorktreeManager, "revert_patch", fail_before_git_reverse)
    with pytest.raises(RuntimeError, match="simulated crash"):
        cli_main(
            ["--db", str(db_a), "--json", "task", "prepare-retry", "rec-a", "--repo", str(repo_a)]
        )
    capsys.readouterr()

    # Open intent exists, task still VERIFYING, retry_count still 0, integrity healthy.
    store_a = SQLiteTaskEventStore(db_a)
    store_a.initialize()
    try:
        orch_a = Orchestrator(store_a)
        assert orch_a.get_task("rec-a").state == WorkflowState.VERIFYING
        assert orch_a.get_task("rec-a").retry_count == 0
        assert orch_a.check_task_integrity("rec-a").healthy is True
        reqs_a = [
            e
            for e in orch_a.get_history("rec-a")
            if e.event_type == EventType.PATCH_REVERT_REQUESTED
        ]
        assert len(reqs_a) == 1
    finally:
        store_a.close()

    # Restore revert_patch and re-run -> resumes cleanly without duplicating intent.
    monkeypatch.setattr(GitWorktreeManager, "revert_patch", real_revert_patch)
    rc_a2 = cli_main(
        ["--db", str(db_a), "--json", "task", "prepare-retry", "rec-a", "--repo", str(repo_a)]
    )
    assert rc_a2 == 0
    out_a = json.loads(capsys.readouterr().out)
    assert out_a["resumed_from_intent"] is False
    assert out_a["revert_requested_event_id"] == reqs_a[0].event_id
    assert GitWorktreeManager(repo_a).snapshot("rec-a").fingerprint == clean_a

    store_a = SQLiteTaskEventStore(db_a)
    store_a.initialize()
    try:
        orch_a = Orchestrator(store_a)
        assert orch_a.get_task("rec-a").state == WorkflowState.IMPLEMENTING
        assert orch_a.get_task("rec-a").retry_count == 1
        assert (
            sum(
                1
                for e in orch_a.get_history("rec-a")
                if e.event_type == EventType.PATCH_REVERT_REQUESTED
            )
            == 1
        )
        assert orch_a.check_task_integrity("rec-a").healthy is True
    finally:
        store_a.close()

    # Case B: Simulated crash after Phase 2 (worktree already clean, SQLite still VERIFYING).
    repo_b, wt_b, _sha_b, clean_b = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_rec_b", "rec-b"
    )
    db_b = tmp_path / "rec_b.db"
    _setup_failed_verification_task(db_b, repo_b, "rec-b", capsys)

    real_complete = Orchestrator.complete_verification_retry

    def crash_before_finalize(self: Orchestrator, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated crash before Phase 3 commit")

    monkeypatch.setattr(Orchestrator, "complete_verification_retry", crash_before_finalize)
    with pytest.raises(RuntimeError, match="simulated crash before Phase 3"):
        cli_main(
            ["--db", str(db_b), "--json", "task", "prepare-retry", "rec-b", "--repo", str(repo_b)]
        )
    capsys.readouterr()

    assert GitWorktreeManager(repo_b).status("rec-b").clean is True
    assert GitWorktreeManager(repo_b).snapshot("rec-b").fingerprint == clean_b

    # Recovery must refuse if a pre-existing ignored file changed after Phase 1.
    orig_env = (wt_b / ".env").read_bytes()
    (wt_b / ".env").write_text("LOCAL_FLAG=tampered\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(Orchestrator, "complete_verification_retry", real_complete)
    rc_b_bad = cli_main(
        ["--db", str(db_b), "--json", "task", "prepare-retry", "rec-b", "--repo", str(repo_b)]
    )
    assert rc_b_bad == 1
    assert "matches neither" in capsys.readouterr().err.lower()
    (wt_b / ".env").write_bytes(orig_env)

    # Once ignored file matches Phase 1 fingerprint, re-run finalizes without re-reversing.
    rc_b_ok = cli_main(
        ["--db", str(db_b), "--json", "task", "prepare-retry", "rec-b", "--repo", str(repo_b)]
    )
    assert rc_b_ok == 0
    out_b = json.loads(capsys.readouterr().out)
    assert out_b["resumed_from_intent"] is True
    assert out_b["revert"] is None
    assert out_b["task"]["state"] == WorkflowState.IMPLEMENTING.value
    assert out_b["task"]["retry_count"] == 1
    assert ids_a["ver_ev_id"] != out_b["transition_event"]["payload"]["verification_event_id"]


def test_prepare_retry_handles_concurrent_state_and_budget_changes_during_revert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Concurrent VERIFYING -> IMPLEMENTING during Phase 2: no double retry increment.
    repo_impl, wt_impl, _sha_i, _clean_i = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_race_impl", "race-impl"
    )
    db_impl = tmp_path / "race_impl.db"
    _setup_failed_verification_task(db_impl, repo_impl, "race-impl", capsys, max_retries=2)
    real_revert = GitWorktreeManager.revert_patch

    def race_to_implementing(
        self: GitWorktreeManager, task_id: str, patch_path: Any, **kwargs: Any
    ) -> Any:
        result = real_revert(self, task_id, patch_path, **kwargs)
        s = SQLiteTaskEventStore(db_impl)
        s.initialize()
        try:
            Orchestrator(s).transition_task(task_id, WorkflowState.IMPLEMENTING)
        finally:
            s.close()
        return result

    monkeypatch.setattr(GitWorktreeManager, "revert_patch", race_to_implementing)
    rc_race = cli_main(
        [
            "--db",
            str(db_impl),
            "--json",
            "task",
            "prepare-retry",
            "race-impl",
            "--repo",
            str(repo_impl),
        ]
    )
    assert rc_race == 1
    assert "NOT incremented twice" in capsys.readouterr().err
    assert GitWorktreeManager(repo_impl).status("race-impl").clean is True

    s_impl = SQLiteTaskEventStore(db_impl)
    s_impl.initialize()
    try:
        o_impl = Orchestrator(s_impl)
        t_impl = o_impl.get_task("race-impl")
        assert t_impl.state == WorkflowState.IMPLEMENTING
        assert t_impl.retry_count == 1
        assert o_impl.check_task_integrity("race-impl").healthy is True
        # Clean worktree can immediately accept replacement Attempt 2 patch.
        diff2 = _attempt_2_diff()
        sha2 = hashlib.sha256(diff2.encode("utf-8")).hexdigest()
        o_impl.record_agent_result(
            "race-impl",
            AgentResult(
                role=AgentRole.DEVELOPER,
                status=ResultStatus.SUCCESS,
                summary="Attempt 2 after race.",
                proposed_patch=ProposedPatch(unified_diff=diff2),
            ),
            secret_redactor=redact_text,
        )
    finally:
        s_impl.close()
    assert (
        cli_main(
            [
                "--db",
                str(db_impl),
                "--json",
                "task",
                "apply-patch",
                "race-impl",
                "--repo",
                str(repo_impl),
                "--expected-sha256",
                sha2,
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert "return a + b" in (wt_impl / "calc.py").read_text(encoding="utf-8")

    # 2. Concurrent max_retries reduction during Phase 2 fails closed; raising it resumes cleanly.
    repo_bud, _wt_bud, _sha_b, _clean_b = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_race_bud", "race-bud"
    )
    db_bud = tmp_path / "race_bud.db"
    _setup_failed_verification_task(db_bud, repo_bud, "race-bud", capsys, max_retries=1)

    def shrink_budget(
        self: GitWorktreeManager, task_id: str, patch_path: Any, **kwargs: Any
    ) -> Any:
        result = real_revert(self, task_id, patch_path, **kwargs)
        s = SQLiteTaskEventStore(db_bud)
        s.initialize()
        try:
            current = s.get_task(task_id)
            assert current is not None
            updated = current.model_copy(update={"max_retries": 0})
            s.update_task_and_append_event(
                updated,
                TaskEvent(
                    event_id="evt_shrink_budget",
                    task_id=task_id,
                    event_type=EventType.AGENT_RESULT_RECORDED,
                    from_state=current.state,
                    to_state=current.state,
                    actor="human",
                    payload={"note": "budget reduced"},
                ),
                expected_task=current,
            )
        finally:
            s.close()
        return result

    monkeypatch.setattr(GitWorktreeManager, "revert_patch", shrink_budget)
    rc_bud = cli_main(
        [
            "--db",
            str(db_bud),
            "--json",
            "task",
            "prepare-retry",
            "race-bud",
            "--repo",
            str(repo_bud),
        ]
    )
    assert rc_bud == 1
    assert "retry" in capsys.readouterr().err.lower()

    # Raise budget back to 1 -> recovery resumes from intent and completes cleanly.
    s_bud = SQLiteTaskEventStore(db_bud)
    s_bud.initialize()
    try:
        current = s_bud.get_task("race-bud")
        assert current is not None
        assert current.state == WorkflowState.VERIFYING
        assert current.retry_count == 0
        s_bud.update_task_and_append_event(
            current.model_copy(update={"max_retries": 1}),
            TaskEvent(
                event_id="evt_restore_budget",
                task_id="race-bud",
                event_type=EventType.AGENT_RESULT_RECORDED,
                from_state=current.state,
                to_state=current.state,
                actor="human",
                payload={"note": "budget restored"},
            ),
            expected_task=current,
        )
    finally:
        s_bud.close()

    monkeypatch.setattr(GitWorktreeManager, "revert_patch", real_revert)
    rc_bud_ok = cli_main(
        [
            "--db",
            str(db_bud),
            "--json",
            "task",
            "prepare-retry",
            "race-bud",
            "--repo",
            str(repo_bud),
        ]
    )
    assert rc_bud_ok == 0
    assert json.loads(capsys.readouterr().out)["resumed_from_intent"] is True

    # 3. Concurrent VERIFYING -> CANCELLED preserves clean worktree and failed evidence.
    repo_can, _wt_can, _sha_c, _clean_c = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_race_can", "race-can"
    )
    db_can = tmp_path / "race_can.db"
    _setup_failed_verification_task(db_can, repo_can, "race-can", capsys, max_retries=2)

    def race_to_cancel(
        self: GitWorktreeManager, task_id: str, patch_path: Any, **kwargs: Any
    ) -> Any:
        result = real_revert(self, task_id, patch_path, **kwargs)
        s = SQLiteTaskEventStore(db_can)
        s.initialize()
        try:
            Orchestrator(s).transition_task(task_id, WorkflowState.CANCELLED)
        finally:
            s.close()
        return result

    monkeypatch.setattr(GitWorktreeManager, "revert_patch", race_to_cancel)
    rc_can = cli_main(
        [
            "--db",
            str(db_can),
            "--json",
            "task",
            "prepare-retry",
            "race-can",
            "--repo",
            str(repo_can),
        ]
    )
    assert rc_can == 1
    assert "NOT incremented twice" in capsys.readouterr().err
    assert GitWorktreeManager(repo_can).status("race-can").clean is True

    s_can = SQLiteTaskEventStore(db_can)
    s_can.initialize()
    try:
        o_can = Orchestrator(s_can)
        assert o_can.get_task("race-can").state == WorkflowState.CANCELLED
        assert o_can.check_task_integrity("race-can").healthy is True
        types = [e.event_type for e in o_can.get_history("race-can")]
        assert EventType.PATCH_APPLIED in types
        assert EventType.VERIFICATION_RECORDED in types
        assert EventType.PATCH_REVERT_REQUESTED in types
    finally:
        s_can.close()


def test_integrity_check_flags_corrupted_revert_events(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _wt, base_sha, clean_fp = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_int", "retry-int"
    )
    db_path = tmp_path / "retry_int.db"
    ids = _setup_failed_verification_task(db_path, repo, "retry-int", capsys)

    # Inject a forged PATCH_REVERT_REQUESTED with wrong actor and mismatched fingerprint.
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        ignored_fp = GitWorktreeManager(repo).ignored_fingerprint(
            "retry-int", exclude_paths=extract_unified_diff_paths(_attempt_1_diff())
        )
        dev_ev = next(e for e in orch.get_history("retry-int") if e.event_id == ids["dev_ev_id"])
        store.append_event(
            TaskEvent(
                event_id="evt_bad_req",
                task_id="retry-int",
                event_type=EventType.PATCH_REVERT_REQUESTED,
                from_state=WorkflowState.VERIFYING,
                to_state=WorkflowState.VERIFYING,
                actor="human:spoofed",
                payload=PatchRevertRequestedPayload(
                    patch_applied_event_id=ids["patch_applied_ev_id"],
                    source_event_id=ids["dev_ev_id"],
                    source_request_id=dev_ev.payload.get("request_id"),
                    verification_event_id=ids["ver_ev_id"],
                    patch_sha256=ids["patch_sha"],
                    patch_bytes=len(_attempt_1_diff().encode("utf-8")),
                    worktree_branch="kerno/retry-int",
                    base_commit=base_sha,
                    expected_worktree_fingerprint=clean_fp,
                    expected_preserved_ignored_fingerprint=ignored_fp,
                    summary="Bad intent.",
                ).model_dump(mode="json"),
            )
        )
        rep = orch.check_task_integrity("retry-int")
        assert rep.healthy is False
        assert any(issue.code == "patch_revert_invalid" for issue in rep.issues)

        # Also flag a forged verified_patch_retry transition without a PATCH_REVERTED event.
        store.transition_task_and_append_events(
            "retry-int",
            expected_state=WorkflowState.VERIFYING,
            expected_retry_count=0,
            to_state=WorkflowState.IMPLEMENTING,
            new_retry_count=1,
            updated_at=dev_ev.created_at,
            events=[
                TaskEvent(
                    event_id="evt_bad_retry_trans",
                    task_id="retry-int",
                    event_type=EventType.STATE_TRANSITIONED,
                    from_state=WorkflowState.VERIFYING,
                    to_state=WorkflowState.IMPLEMENTING,
                    actor="human",
                    payload={"retry_scope": VERIFIED_PATCH_RETRY_SCOPE, "retry_count": 1},
                )
            ],
        )
        rep2 = orch.check_task_integrity("retry-int")
        assert rep2.healthy is False
        assert any("preceding workspace.patch_reverted" in issue.message for issue in rep2.issues)
    finally:
        store.close()

    # Reject duplicate PATCH_REVERT_REQUESTED in get_verification_retry_candidate().
    repo_dup, _wt_dup, base_dup, _clean_dup = _init_repo_with_worktree_and_ignored(
        tmp_path, "repo_dup_req", "retry-dup-req"
    )
    db_dup = tmp_path / "dup_req.db"
    ids_dup = _setup_failed_verification_task(db_dup, repo_dup, "retry-dup-req", capsys)
    store_dup = SQLiteTaskEventStore(db_dup)
    store_dup.initialize()
    try:
        orch_dup = Orchestrator(store_dup)
        dev_ev_dup = next(
            e for e in orch_dup.get_history("retry-dup-req") if e.event_id == ids_dup["dev_ev_id"]
        )
        ignored_fp_dup = GitWorktreeManager(repo_dup).ignored_fingerprint(
            "retry-dup-req", exclude_paths=extract_unified_diff_paths(_attempt_1_diff())
        )
        dup_payload = PatchRevertRequestedPayload(
            patch_applied_event_id=ids_dup["patch_applied_ev_id"],
            source_event_id=ids_dup["dev_ev_id"],
            source_request_id=dev_ev_dup.payload.get("request_id"),
            verification_event_id=ids_dup["ver_ev_id"],
            patch_sha256=ids_dup["patch_sha"],
            patch_bytes=len(_attempt_1_diff().encode("utf-8")),
            worktree_branch="kerno/retry-dup-req",
            base_commit=base_dup,
            expected_worktree_fingerprint=ids_dup["dirty_fp"],
            expected_preserved_ignored_fingerprint=ignored_fp_dup,
            summary="Intent duplicate test.",
        )
        req1 = orch_dup.record_patch_revert_requested(
            "retry-dup-req",
            dup_payload,
            expected_state=WorkflowState.VERIFYING,
            expected_retry_count=0,
        )
        store_dup.append_event(
            TaskEvent(
                event_id="evt_dup_intent_2",
                task_id="retry-dup-req",
                event_type=EventType.PATCH_REVERT_REQUESTED,
                from_state=WorkflowState.VERIFYING,
                to_state=WorkflowState.VERIFYING,
                actor=PATCH_REVERT_ACTOR,
                payload=dup_payload.model_dump(mode="json"),
            )
        )
        with pytest.raises(InvalidStateTransitionError, match="Multiple revert intent"):
            orch_dup.get_verification_retry_candidate("retry-dup-req")

        # Also test forged PATCH_REVERTED after a newer passing verification is flagged.
        db_sup = tmp_path / "sup_ver.db"
        repo_sup, _wt_sup, base_sup, clean_sup = _init_repo_with_worktree_and_ignored(
            tmp_path, "repo_sup_ver", "retry-sup-ver"
        )
        ids_sup = _setup_failed_verification_task(db_sup, repo_sup, "retry-sup-ver", capsys)
        store_sup = SQLiteTaskEventStore(db_sup)
        store_sup.initialize()
        try:
            orch_sup = Orchestrator(store_sup)
            dev_ev_sup = next(
                e
                for e in orch_sup.get_history("retry-sup-ver")
                if e.event_id == ids_sup["dev_ev_id"]
            )
            ignored_fp_sup = GitWorktreeManager(repo_sup).ignored_fingerprint(
                "retry-sup-ver", exclude_paths=extract_unified_diff_paths(_attempt_1_diff())
            )
            sup_req = orch_sup.record_patch_revert_requested(
                "retry-sup-ver",
                PatchRevertRequestedPayload(
                    patch_applied_event_id=ids_sup["patch_applied_ev_id"],
                    source_event_id=ids_sup["dev_ev_id"],
                    source_request_id=dev_ev_sup.payload.get("request_id"),
                    verification_event_id=ids_sup["ver_ev_id"],
                    patch_sha256=ids_sup["patch_sha"],
                    patch_bytes=len(_attempt_1_diff().encode("utf-8")),
                    worktree_branch="kerno/retry-sup-ver",
                    base_commit=base_sup,
                    expected_worktree_fingerprint=ids_sup["dirty_fp"],
                    expected_preserved_ignored_fingerprint=ignored_fp_sup,
                    summary="Intent before newer passing verification.",
                ),
                expected_state=WorkflowState.VERIFYING,
                expected_retry_count=0,
            )
            # Newer passing verification supersedes the failed verification.
            orch_sup.record_verification_result(
                "retry-sup-ver",
                VerificationResultPayload(
                    verification_id="ver-pass-later",
                    image="kerno-test-runner:local",
                    user="65534:65534",
                    worktree_branch="kerno/retry-sup-ver",
                    head_commit=base_sup,
                    worktree_fingerprint=ids_sup["dirty_fp"],
                    worktree_ignored_policy="included",
                    passed=True,
                    timed_out=False,
                    total_duration_seconds=0.2,
                    checks=[
                        VerificationCheckEvidence(
                            check=VerificationCheck.PYTEST,
                            command=["python", "-m", "pytest", "-p", "no:cacheprovider"],
                            status="passed",
                            exit_code=0,
                            passed=True,
                            timed_out=False,
                            duration_seconds=0.2,
                            stdout_excerpt="1 passed\n",
                            stderr_excerpt="",
                            stdout_truncated=False,
                            stderr_truncated=False,
                            message="Passed later.",
                        )
                    ],
                    summary="Passed later.",
                ),
                expected_state=WorkflowState.VERIFYING,
                expected_retry_count=0,
            )
            store_sup.append_event(
                TaskEvent(
                    event_id="evt_forged_rev_after_pass",
                    task_id="retry-sup-ver",
                    event_type=EventType.PATCH_REVERTED,
                    from_state=WorkflowState.VERIFYING,
                    to_state=WorkflowState.VERIFYING,
                    actor=PATCH_REVERT_ACTOR,
                    payload=PatchRevertedPayload(
                        revert_requested_event_id=sup_req.event_id,
                        patch_applied_event_id=ids_sup["patch_applied_ev_id"],
                        source_event_id=ids_sup["dev_ev_id"],
                        source_request_id=dev_ev_sup.payload.get("request_id"),
                        verification_event_id=ids_sup["ver_ev_id"],
                        patch_sha256=ids_sup["patch_sha"],
                        patch_bytes=len(_attempt_1_diff().encode("utf-8")),
                        worktree_branch="kerno/retry-sup-ver",
                        base_commit=base_sup,
                        reverted_worktree_fingerprint=clean_sup,
                        preserved_ignored_fingerprint=ignored_fp_sup,
                        summary="Forged revert after passing verification.",
                    ).model_dump(mode="json"),
                )
            )
            rep_sup = orch_sup.check_task_integrity("retry-sup-ver")
            assert rep_sup.healthy is False
            assert any(
                "disagrees with its workspace.patch_revert_requested" in issue.message
                for issue in rep_sup.issues
            )
        finally:
            store_sup.close()
        assert req1.event_id != "evt_dup_intent_2"
    finally:
        store_dup.close()
