"""Offline tests for Milestone 2, Slice 6 human approval for verified workspace changes."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from kerno import (
    WORKTREE_IGNORED_POLICY,
    ConcurrentModificationError,
    EventType,
    GitWorktreeManager,
    InvalidStateTransitionError,
    Orchestrator,
    RetryLimitExceededError,
    SQLiteTaskEventStore,
    VerificationCheck,
    VerificationCheckEvidence,
    VerificationResultPayload,
    WorkflowState,
    WorkspaceError,
)
from kerno.cli import main as cli_main
from kerno.errors import AuthorizationError
from kerno.orchestrator import VERIFIED_APPROVAL_SCOPE

pytestmark = pytest.mark.integration

_FAKE_DOCKER_SCRIPT = r"""
import sys

args = sys.argv[1:]
if args[:2] == ["image", "inspect"]:
    sys.stdout.write("[]\n")
    sys.exit(0)
if args[:2] == ["rm", "-f"]:
    sys.stdout.write(args[-1] + "\n")
    sys.exit(0)
if args[:1] == ["run"]:
    sys.stdout.write("ok\n")
    sys.exit(0)
sys.stderr.write(f"unexpected args: {args}\n")
sys.exit(2)
"""


def _git(repo: Path, *args: str) -> str:
    git_exe = shutil.which("git")
    assert git_exe is not None, "git executable required for verified approval tests"
    proc = subprocess.run(
        [git_exe, *args],
        cwd=str(repo),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if ".git" in rel.parts or ".kerno" in rel.parts:
            continue
        if p.is_file():
            snapshot[rel.as_posix()] = p.read_bytes()
    return snapshot


def _init_repo_with_worktree(tmp_path: Path, name: str, task_id: str) -> tuple[Path, Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Kerno Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text(".kerno/\n.env\nignored_dir/\n", encoding="utf-8")
    (repo / "README.md").write_text("hello kerno\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "README.md")
    _git(repo, "commit", "-m", "Initial commit")
    base_sha = _git(repo, "rev-parse", "HEAD")
    info = GitWorktreeManager(repo).create(task_id)
    wt_path = Path(info.worktree_path).resolve()
    # Simulate an applied workspace change inside the task worktree only.
    (wt_path / "README.md").write_text("hello kerno\nverified edit\n", encoding="utf-8")
    return repo.resolve(), wt_path, base_sha


def _advance_to_verifying(
    orch: Orchestrator,
    task_id: str,
    *,
    max_retries: int = 3,
) -> None:
    orch.create_task(
        title=f"Task {task_id}",
        description="Verified workspace approval test task",
        max_retries=max_retries,
        task_id=task_id,
    )
    for target in (
        WorkflowState.PLANNING,
        WorkflowState.IMPLEMENTING,
        WorkflowState.REVIEWING,
        WorkflowState.VERIFYING,
    ):
        orch.transition_task(task_id, target)


def _record_verification(
    orch: Orchestrator,
    task_id: str,
    *,
    branch: str,
    head_commit: str | None,
    worktree_fingerprint: str | None = None,
    worktree_ignored_policy: str | None = None,
    passed: bool = True,
    timed_out: bool = False,
    verification_id: str = "ver_001",
) -> str:
    task = orch.get_task(task_id)
    status = "timed_out" if timed_out else ("passed" if passed else "failed")
    exit_code = None if timed_out else (0 if passed else 1)
    payload = VerificationResultPayload(
        verification_id=verification_id,
        image="kerno-test-runner:local",
        user="65534:65534",
        worktree_branch=branch,
        head_commit=head_commit,
        worktree_fingerprint=worktree_fingerprint,
        worktree_ignored_policy=worktree_ignored_policy,  # type: ignore[arg-type]
        passed=passed,
        timed_out=timed_out,
        total_duration_seconds=0.5,
        checks=[
            VerificationCheckEvidence(
                check=VerificationCheck.PYTEST,
                command=["python", "-m", "pytest", "-p", "no:cacheprovider"],
                status=status,
                exit_code=exit_code,
                passed=passed and not timed_out,
                timed_out=timed_out,
                duration_seconds=0.5,
                stdout_excerpt="1 passed\n" if (passed and not timed_out) else "1 failed\n",
                stderr_excerpt="",
                stdout_truncated=False,
                stderr_truncated=False,
                message=f"pytest {status}",
            )
        ],
        summary=f"Verification {status}",
    )
    ev = orch.record_verification_result(
        task_id,
        payload,
        expected_state=task.state,
        expected_retry_count=task.retry_count,
    )
    return ev.event_id


def _install_fake_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    on_run: Any = None,
) -> None:
    fake_script = tmp_path / "fake_va_docker.py"
    fake_script.write_text(_FAKE_DOCKER_SCRIPT, encoding="utf-8")
    fake_exe = str(tmp_path / "docker-va-fake")
    real_which = shutil.which
    real_popen = subprocess.Popen

    def fake_which(cmd: str, *args: Any, **kwargs: Any) -> str | None:
        if cmd == "docker":
            return fake_exe
        return real_which(cmd, *args, **kwargs)

    def spy_popen(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        cmd_list = list(cmd)
        if cmd_list[0] != fake_exe:
            return real_popen(cmd, *args, **kwargs)
        if on_run is not None and cmd_list[1:2] == ["run"]:
            on_run()
        return real_popen([sys.executable, str(fake_script), *cmd_list[1:]], *args, **kwargs)

    monkeypatch.setattr("kerno.verify.shutil.which", fake_which)
    monkeypatch.setattr("kerno.verify.subprocess.Popen", spy_popen)


def test_verified_approval_happy_path_cli_and_integrity(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, base_sha = _init_repo_with_worktree(tmp_path, "va_ok", "va-ok")
    db_path = tmp_path / "va_ok.db"
    snap = GitWorktreeManager(repo).snapshot("va-ok")
    main_before = _snapshot_tree(repo)
    wt_before = _snapshot_tree(wt_path)

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        _advance_to_verifying(orch, "va-ok")
        ver_evt_id = _record_verification(
            orch,
            "va-ok",
            branch=snap.branch,
            head_commit=snap.head_commit_sha,
            worktree_fingerprint=snap.fingerprint,
            worktree_ignored_policy=snap.ignored_policy,
            passed=True,
        )
    finally:
        store.close()

    # 1. Request verified approval pauses in AWAITING_APPROVAL
    rc_req = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "request-approval",
            "va-ok",
            "--verification-event-id",
            ver_evt_id,
            "--repo",
            str(repo),
            "--reason",
            "All checks green",
        ]
    )
    assert rc_req == 0
    req_out = json.loads(capsys.readouterr().out)
    assert req_out["state"] == WorkflowState.AWAITING_APPROVAL.value

    # 2. Approve verified changes transitions AWAITING_APPROVAL -> COMPLETED
    secret = "sk-" + "proj-RedactedApprovalSecret1234567890"
    rc_app = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "approve-verified",
            "va-ok",
            "--verification-event-id",
            ver_evt_id,
            "--actor",
            "human:reviewer1",
            "--reason",
            f"Looks good ({secret})",
            "--repo",
            str(repo),
        ]
    )
    assert rc_app == 0
    app_out = json.loads(capsys.readouterr().out)
    assert app_out["state"] == WorkflowState.COMPLETED.value
    assert app_out["retry_count"] == 0

    # Verify persisted events, fingerprint pinning, redaction, and read-only integrity check.
    reopened = SQLiteTaskEventStore(db_path)
    reopened.initialize()
    try:
        re_orch = Orchestrator(reopened)
        history = re_orch.get_history("va-ok")
        req_ev = [e for e in history if e.to_state == WorkflowState.AWAITING_APPROVAL][-1]
        app_ev = history[-1]
        assert req_ev.payload["approval_scope"] == VERIFIED_APPROVAL_SCOPE
        assert req_ev.payload["verification_event_id"] == ver_evt_id
        assert req_ev.payload["worktree_fingerprint"] == snap.fingerprint
        assert req_ev.payload["worktree_ignored_policy"] == WORKTREE_IGNORED_POLICY
        assert app_ev.event_type == EventType.APPROVAL_GRANTED
        assert app_ev.from_state == WorkflowState.AWAITING_APPROVAL
        assert app_ev.to_state == WorkflowState.COMPLETED
        assert app_ev.payload["approval_scope"] == VERIFIED_APPROVAL_SCOPE
        assert app_ev.payload["verification_event_id"] == ver_evt_id
        assert app_ev.payload["worktree_fingerprint"] == snap.fingerprint
        assert app_ev.payload["worktree_ignored_policy"] == WORKTREE_IGNORED_POLICY
        assert app_ev.payload["principal_id"] == "human:reviewer1"
        assert app_ev.payload["auth_method"] == "trusted_local_cli_unauthenticated"
        assert secret not in str(app_ev.payload)
        assert re_orch.check_task_integrity("va-ok").healthy is True
    finally:
        reopened.close()

    # Raw SQLite contains no leaked secret.
    conn = sqlite3.connect(str(db_path))
    try:
        raw_payloads = [r[0] for r in conn.execute("SELECT payload_json FROM task_events")]
        assert all(secret not in p for p in raw_payloads)
    finally:
        conn.close()

    # Neither main nor worktree was merged, pushed, deleted, or modified.
    assert _snapshot_tree(repo) == main_before
    assert _snapshot_tree(wt_path) == wt_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha


def test_verified_rejection_cancel_and_retry_leave_worktree_and_main_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_c, wt_c, sha_c = _init_repo_with_worktree(tmp_path, "va_rej_cancel", "va-rejc")
    repo_r, wt_r, sha_r = _init_repo_with_worktree(tmp_path, "va_rej_retry", "va-rejr")
    snap_c = GitWorktreeManager(repo_c).snapshot("va-rejc")
    snap_r = GitWorktreeManager(repo_r).snapshot("va-rejr")
    db_path = tmp_path / "va_rej.db"

    main_c_before, wt_c_before = _snapshot_tree(repo_c), _snapshot_tree(wt_c)
    main_r_before, wt_r_before = _snapshot_tree(repo_r), _snapshot_tree(wt_r)

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        _advance_to_verifying(orch, "va-rejc")
        _record_verification(
            orch,
            "va-rejc",
            branch=snap_c.branch,
            head_commit=snap_c.head_commit_sha,
            worktree_fingerprint=snap_c.fingerprint,
            worktree_ignored_policy=snap_c.ignored_policy,
        )
        orch.request_verified_approval(
            "va-rejc",
            live_branch=snap_c.branch,
            live_head_commit=snap_c.head_commit_sha,
            live_worktree_fingerprint=snap_c.fingerprint,
        )

        _advance_to_verifying(orch, "va-rejr", max_retries=1)
        _record_verification(
            orch,
            "va-rejr",
            branch=snap_r.branch,
            head_commit=snap_r.head_commit_sha,
            worktree_fingerprint=snap_r.fingerprint,
            worktree_ignored_policy=snap_r.ignored_policy,
        )
        orch.request_verified_approval(
            "va-rejr",
            live_branch=snap_r.branch,
            live_head_commit=snap_r.head_commit_sha,
            live_worktree_fingerprint=snap_r.fingerprint,
        )
    finally:
        store.close()

    # 1. Default reject-verified -> CANCELLED (retry_count unchanged)
    rc_c = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "reject-verified",
            "va-rejc",
            "--reason",
            "Not ready to ship",
        ]
    )
    assert rc_c == 0
    out_c = json.loads(capsys.readouterr().out)
    assert out_c["state"] == WorkflowState.CANCELLED.value
    assert out_c["retry_count"] == 0

    # 2. reject-verified --return-to-implementing -> IMPLEMENTING (retry_count=1)
    rc_r = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "reject-verified",
            "va-rejr",
            "--return-to-implementing",
            "--reason",
            "Need one revision",
        ]
    )
    assert rc_r == 0
    out_r = json.loads(capsys.readouterr().out)
    assert out_r["state"] == WorkflowState.IMPLEMENTING.value
    assert out_r["retry_count"] == 1

    # Verify integrity & retry-ceiling enforcement on second rejection attempt.
    reopened = SQLiteTaskEventStore(db_path)
    reopened.initialize()
    try:
        re_orch = Orchestrator(reopened)
        assert re_orch.check_task_integrity("va-rejc").healthy is True
        assert re_orch.check_task_integrity("va-rejr").healthy is True

        # Re-enter VERIFYING -> record new passing verification -> request approval
        re_orch.transition_task("va-rejr", WorkflowState.REVIEWING)
        re_orch.transition_task("va-rejr", WorkflowState.VERIFYING)
        # Old cycle's passing verification must NOT satisfy this new VERIFYING episode!
        with pytest.raises(InvalidStateTransitionError, match="No recorded verification"):
            re_orch.request_verified_approval(
                "va-rejr",
                live_branch=snap_r.branch,
                live_head_commit=snap_r.head_commit_sha,
                live_worktree_fingerprint=snap_r.fingerprint,
            )

        _record_verification(
            re_orch,
            "va-rejr",
            branch=snap_r.branch,
            head_commit=snap_r.head_commit_sha,
            worktree_fingerprint=snap_r.fingerprint,
            worktree_ignored_policy=snap_r.ignored_policy,
            verification_id="ver_002",
        )
        re_orch.request_verified_approval(
            "va-rejr",
            live_branch=snap_r.branch,
            live_head_commit=snap_r.head_commit_sha,
            live_worktree_fingerprint=snap_r.fingerprint,
        )
        with pytest.raises(RetryLimitExceededError):
            re_orch.reject_verified_changes("va-rejr", return_to_implementing=True)
        assert re_orch.get_task("va-rejr").state == WorkflowState.AWAITING_APPROVAL
        assert re_orch.get_task("va-rejr").retry_count == 1
    finally:
        reopened.close()

    # Worktrees and main checkouts remain completely untouched after rejection.
    assert _snapshot_tree(repo_c) == main_c_before
    assert _snapshot_tree(wt_c) == wt_c_before
    assert _git(repo_c, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo_c, "rev-parse", "HEAD") == sha_c
    assert _snapshot_tree(repo_r) == main_r_before
    assert _snapshot_tree(wt_r) == wt_r_before
    assert _git(repo_r, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo_r, "rev-parse", "HEAD") == sha_r


def test_missing_failed_timed_out_stale_verification_and_spoof_guards(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, base_sha = _init_repo_with_worktree(tmp_path, "va_stale", "va-stale")
    snap = GitWorktreeManager(repo).snapshot("va-stale")
    store = SQLiteTaskEventStore(tmp_path / "va_stale.db")
    store.initialize()
    try:
        orch = Orchestrator(store)
        _advance_to_verifying(orch, "va-stale")

        # 1. Missing verification
        with pytest.raises(InvalidStateTransitionError, match="No recorded verification"):
            orch.request_verified_approval(
                "va-stale",
                live_branch=snap.branch,
                live_head_commit=snap.head_commit_sha,
                live_worktree_fingerprint=snap.fingerprint,
            )

        # 2. Failed verification
        _record_verification(
            orch,
            "va-stale",
            branch=snap.branch,
            head_commit=base_sha,
            worktree_fingerprint=snap.fingerprint,
            worktree_ignored_policy=snap.ignored_policy,
            passed=False,
            verification_id="ver_fail",
        )
        with pytest.raises(InvalidStateTransitionError, match="did not pass"):
            orch.request_verified_approval(
                "va-stale",
                live_branch=snap.branch,
                live_head_commit=snap.head_commit_sha,
                live_worktree_fingerprint=snap.fingerprint,
            )

        # 3. Timed-out verification
        _record_verification(
            orch,
            "va-stale",
            branch=snap.branch,
            head_commit=base_sha,
            worktree_fingerprint=snap.fingerprint,
            worktree_ignored_policy=snap.ignored_policy,
            passed=False,
            timed_out=True,
            verification_id="ver_to",
        )
        with pytest.raises(InvalidStateTransitionError, match="did not pass"):
            orch.request_verified_approval(
                "va-stale",
                live_branch=snap.branch,
                live_head_commit=snap.head_commit_sha,
                live_worktree_fingerprint=snap.fingerprint,
            )

        # 4. Passing verification superseded by a newer failing verification is stale
        pass_evt_id = _record_verification(
            orch,
            "va-stale",
            branch=snap.branch,
            head_commit=base_sha,
            worktree_fingerprint=snap.fingerprint,
            worktree_ignored_policy=snap.ignored_policy,
            passed=True,
            verification_id="ver_pass_old",
        )
        _record_verification(
            orch,
            "va-stale",
            branch=snap.branch,
            head_commit=base_sha,
            worktree_fingerprint=snap.fingerprint,
            worktree_ignored_policy=snap.ignored_policy,
            passed=False,
            verification_id="ver_fail_new",
        )
        with pytest.raises(InvalidStateTransitionError, match="stale"):
            orch.request_verified_approval(
                "va-stale",
                verification_event_id=pass_evt_id,
                live_branch=snap.branch,
                live_head_commit=snap.head_commit_sha,
                live_worktree_fingerprint=snap.fingerprint,
            )

        # 5. Live branch / HEAD / fingerprint mismatch rejected
        latest_pass = _record_verification(
            orch,
            "va-stale",
            branch=snap.branch,
            head_commit=base_sha,
            worktree_fingerprint=snap.fingerprint,
            worktree_ignored_policy=snap.ignored_policy,
            passed=True,
            verification_id="ver_pass_live",
        )
        with pytest.raises(InvalidStateTransitionError, match="branch"):
            orch.request_verified_approval(
                "va-stale",
                verification_event_id=latest_pass,
                live_branch="kerno/other",
                live_head_commit=base_sha,
                live_worktree_fingerprint=snap.fingerprint,
            )
        with pytest.raises(InvalidStateTransitionError, match="HEAD"):
            orch.request_verified_approval(
                "va-stale",
                verification_event_id=latest_pass,
                live_branch=snap.branch,
                live_head_commit="f" * 40,
                live_worktree_fingerprint=snap.fingerprint,
            )
        with pytest.raises(InvalidStateTransitionError, match="fingerprint"):
            orch.request_verified_approval(
                "va-stale",
                verification_event_id=latest_pass,
                live_branch=snap.branch,
                live_head_commit=base_sha,
                live_worktree_fingerprint="0" * 64,
            )

        # 6. Spoofing approval_scope via transition_task is blocked
        with pytest.raises(InvalidStateTransitionError, match="request_verified_approval"):
            orch.transition_task(
                "va-stale",
                WorkflowState.AWAITING_APPROVAL,
                payload={"approval_scope": VERIFIED_APPROVAL_SCOPE},
            )

        # 7. Agent/LLM actors cannot request, approve, or reject verified changes
        for bad_actor in (
            "orchestrator",
            "architect",
            "developer",
            "reviewer",
            "verifier",
            "verifier:docker",
            "mock:agent",
            "gemini:flash",
        ):
            with pytest.raises(InvalidStateTransitionError, match="Agent/LLM actor"):
                orch.request_verified_approval(
                    "va-stale",
                    actor=bad_actor,
                    live_branch=snap.branch,
                    live_head_commit=snap.head_commit_sha,
                    live_worktree_fingerprint=snap.fingerprint,
                )

        orch.request_verified_approval(
            "va-stale",
            verification_event_id=latest_pass,
            live_branch=snap.branch,
            live_head_commit=snap.head_commit_sha,
            live_worktree_fingerprint=snap.fingerprint,
        )
        for bad_actor in ("orchestrator", "architect", "developer", "reviewer", "mock:agent"):
            with pytest.raises(AuthorizationError):
                orch.approve_verified_changes(
                    "va-stale",
                    actor=bad_actor,
                    live_branch=snap.branch,
                    live_head_commit=snap.head_commit_sha,
                    live_worktree_fingerprint=snap.fingerprint,
                )
            with pytest.raises(AuthorizationError):
                orch.reject_verified_changes("va-stale", actor=bad_actor)

        # 8. Direct transition_task / approve_task / reject_task cannot bypass verified approval
        with pytest.raises(InvalidStateTransitionError, match="approve_verified_changes"):
            orch.transition_task("va-stale", WorkflowState.COMPLETED, actor="human")
        with pytest.raises(InvalidStateTransitionError, match="IMPLEMENTING or PLANNING"):
            orch.approve_task("va-stale", target_state=WorkflowState.COMPLETED, actor="human")
        with pytest.raises(InvalidStateTransitionError, match="verified workspace approval"):
            orch.approve_task("va-stale", target_state=WorkflowState.IMPLEMENTING, actor="human")
        with pytest.raises(InvalidStateTransitionError, match="verified workspace approval"):
            orch.reject_task("va-stale", actor="human")
        with pytest.raises(InvalidStateTransitionError, match="verified workspace approval"):
            orch.reject_task("va-stale", actor="human", return_to_planning=True)
        with pytest.raises(InvalidStateTransitionError, match="verified workspace approval"):
            orch.transition_task("va-stale", WorkflowState.CANCELLED, actor="human")

        # 9. Plan-approval AWAITING_APPROVAL cannot use approve-verified / reject-verified
        orch.create_task("Plan task", "Plan approval guard", task_id="va-plan")
        orch.transition_task("va-plan", WorkflowState.PLANNING)
        orch.transition_task("va-plan", WorkflowState.AWAITING_APPROVAL)
        with pytest.raises(InvalidStateTransitionError, match="not a verified workspace"):
            orch.approve_verified_changes(
                "va-plan",
                live_branch=snap.branch,
                live_head_commit=snap.head_commit_sha,
                live_worktree_fingerprint=snap.fingerprint,
            )
        with pytest.raises(InvalidStateTransitionError, match="not a verified workspace"):
            orch.reject_verified_changes("va-plan")

        # 10. Advance worktree HEAD and confirm approve_verified_changes rejects stale HEAD
        (wt_path / "extra.txt").write_text("moved head\n", encoding="utf-8")
        _git(wt_path, "add", "extra.txt")
        _git(wt_path, "commit", "-m", "Move HEAD")
        moved_snap = GitWorktreeManager(repo).snapshot("va-stale")
        with pytest.raises(InvalidStateTransitionError, match="HEAD"):
            orch.approve_verified_changes(
                "va-stale",
                live_branch=moved_snap.branch,
                live_head_commit=moved_snap.head_commit_sha,
                live_worktree_fingerprint=moved_snap.fingerprint,
            )
    finally:
        store.close()

    # 11. Detached HEAD worktree is rejected when --repo is supplied to approve-verified CLI.
    _git(wt_path, "checkout", "--detach", "HEAD")
    rc_detached = cli_main(
        [
            "--db",
            str(tmp_path / "va_stale.db"),
            "--json",
            "task",
            "approve-verified",
            "va-stale",
            "--repo",
            str(repo),
        ]
    )
    assert rc_detached != 0
    assert "detached HEAD" in capsys.readouterr().err

    assert _git(repo, "rev-parse", "HEAD") == base_sha


def test_dirty_worktree_staleness_rejects_request_and_approval_without_head_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, base_sha = _init_repo_with_worktree(tmp_path, "va_dirty", "va-dirty")
    db_path = tmp_path / "va_dirty.db"
    _install_fake_docker(tmp_path, monkeypatch)

    # Pre-existing ignored file present BEFORE verification (must remain allowed if unchanged).
    (wt_path / ".env").write_text("LOCAL_FLAG=before\n", encoding="utf-8")
    (wt_path / "README.md").write_text("hello kerno\nverified edit\n", encoding="utf-8")

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        _advance_to_verifying(Orchestrator(store), "va-dirty")
    finally:
        store.close()

    # Verify via full CLI pipeline (`task verify`).
    rc_ver = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "verify",
            "va-dirty",
            "--image",
            "kerno-test-runner:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc_ver == 0
    ver_out = json.loads(capsys.readouterr().out)
    assert ver_out["verification"]["worktree_ignored_policy"] == WORKTREE_IGNORED_POLICY
    verified_fp = ver_out["verification"]["worktree_fingerprint"]
    assert verified_fp is not None
    assert len(verified_fp) == 64

    def _assert_request_rejected() -> None:
        assert _git(wt_path, "rev-parse", "HEAD") == base_sha
        rc = cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "request-approval",
                "va-dirty",
                "--repo",
                str(repo),
            ]
        )
        assert rc == 1
        assert "fingerprint" in capsys.readouterr().err

    def _assert_approve_rejected() -> None:
        assert _git(wt_path, "rev-parse", "HEAD") == base_sha
        rc = cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "approve-verified",
                "va-dirty",
                "--repo",
                str(repo),
            ]
        )
        assert rc == 1
        assert "fingerprint" in capsys.readouterr().err

    # 1. Tracked file modified without changing HEAD -> request-approval rejects.
    (wt_path / "README.md").write_text("hello kerno\ntampered edit\n", encoding="utf-8")
    _assert_request_rejected()
    (wt_path / "README.md").write_text("hello kerno\nverified edit\n", encoding="utf-8")

    # 2. Untracked file added/modified -> request-approval rejects.
    untracked = wt_path / "sneaky.py"
    untracked.write_text("x = 1\n", encoding="utf-8")
    _assert_request_rejected()
    untracked.unlink()

    # 3. Ignored file modified / new ignored file added -> request-approval rejects.
    (wt_path / ".env").write_text("LOCAL_FLAG=after\n", encoding="utf-8")
    _assert_request_rejected()
    (wt_path / ".env").write_text("LOCAL_FLAG=before\n", encoding="utf-8")

    ignored_dir = wt_path / "ignored_dir"
    ignored_dir.mkdir()
    (ignored_dir / "conftest.py").write_text("def pytest_configure(): pass\n", encoding="utf-8")
    _assert_request_rejected()
    shutil.rmtree(ignored_dir)

    # 4. Staged-only change (same bytes) and empty directory -> request-approval rejects.
    empty_dir = wt_path / "empty_pkg"
    empty_dir.mkdir()
    _assert_request_rejected()
    empty_dir.rmdir()

    _git(wt_path, "add", "README.md")
    _assert_request_rejected()
    _git(wt_path, "reset", "--quiet", "HEAD", "--", "README.md")

    # 5. Restored exact state (including unchanged pre-existing .env) allows request-approval!
    assert GitWorktreeManager(repo).snapshot("va-dirty").fingerprint == verified_fp
    rc_req = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "request-approval",
            "va-dirty",
            "--repo",
            str(repo),
        ]
    )
    assert rc_req == 0
    assert json.loads(capsys.readouterr().out)["state"] == WorkflowState.AWAITING_APPROVAL.value

    # 6. Now modify tracked, untracked, ignored, and assume-unchanged files while AWAITING_APPROVAL.
    (wt_path / "README.md").write_text("hello kerno\npost-request tamper\n", encoding="utf-8")
    _assert_approve_rejected()
    (wt_path / "README.md").write_text("hello kerno\nverified edit\n", encoding="utf-8")

    untracked.write_text("y = 2\n", encoding="utf-8")
    _assert_approve_rejected()
    untracked.unlink()

    (wt_path / ".env").write_text("LOCAL_FLAG=tampered\n", encoding="utf-8")
    _assert_approve_rejected()
    (wt_path / ".env").write_text("LOCAL_FLAG=before\n", encoding="utf-8")

    # Hide a tracked modification via assume-unchanged: raw content hash MUST still catch it!
    _git(wt_path, "update-index", "--assume-unchanged", "README.md")
    (wt_path / "README.md").write_text("hello kerno\nhidden edit\n", encoding="utf-8")
    _assert_approve_rejected()
    (wt_path / "README.md").write_text("hello kerno\nverified edit\n", encoding="utf-8")
    _git(wt_path, "update-index", "--no-assume-unchanged", "README.md")

    # Restoring exact verified state allows approval to complete cleanly.
    rc_app = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "approve-verified",
            "va-dirty",
            "--repo",
            str(repo),
        ]
    )
    assert rc_app == 0
    assert json.loads(capsys.readouterr().out)["state"] == WorkflowState.COMPLETED.value
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha


def test_mid_verification_edit_legacy_event_missing_repo_and_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, base_sha = _init_repo_with_worktree(tmp_path, "va_edge", "va-edge")
    db_path = tmp_path / "va_edge.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        _advance_to_verifying(orch, "va-edge")
    finally:
        store.close()

    # 1. Worktree modified WHILE Docker verification is running -> refused, no event persisted.
    def mutate_during_run() -> None:
        (wt_path / "README.md").write_text("hello kerno\nedited mid-run\n", encoding="utf-8")

    _install_fake_docker(tmp_path, monkeypatch, on_run=mutate_during_run)
    rc_mid = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "verify",
            "va-edge",
            "--image",
            "kerno-test-runner:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc_mid == 1
    assert "changed while verification was running" in capsys.readouterr().err

    # 2. Legacy VERIFICATION_RECORDED without worktree_fingerprint is rejected fail-closed.
    snap = GitWorktreeManager(repo).snapshot("va-edge")
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        assert not any(
            e.event_type == EventType.VERIFICATION_RECORDED for e in orch.get_history("va-edge")
        )
        _record_verification(
            orch,
            "va-edge",
            branch=snap.branch,
            head_commit=base_sha,
            worktree_fingerprint=None,
            worktree_ignored_policy=None,
            verification_id="ver_legacy",
        )
        with pytest.raises(InvalidStateTransitionError, match="missing worktree_fingerprint"):
            orch.request_verified_approval(
                "va-edge",
                live_branch=snap.branch,
                live_head_commit=snap.head_commit_sha,
                live_worktree_fingerprint=snap.fingerprint,
            )
    finally:
        store.close()

    # 3. CLI requires --repo on both request-approval and approve-verified.
    for subcmd in ("request-approval", "approve-verified"):
        with pytest.raises(SystemExit) as exc_info:
            cli_main(["--db", str(db_path), "task", subcmd, "va-edge"])
        assert exc_info.value.code != 0
        _ = capsys.readouterr()

    # 4. Snapshot safety bounds fail closed instead of silently skipping entries/bytes.
    mgr = GitWorktreeManager(repo)
    monkeypatch.setattr("kerno.workspace.MAX_SNAPSHOT_ENTRIES", 1)
    with pytest.raises(WorkspaceError, match="maximum entry count"):
        mgr.snapshot("va-edge")
    monkeypatch.setattr("kerno.workspace.MAX_SNAPSHOT_ENTRIES", 50_000)
    monkeypatch.setattr("kerno.workspace.MAX_SNAPSHOT_BYTES", 4)
    with pytest.raises(WorkspaceError, match="maximum size"):
        mgr.snapshot("va-edge")


def test_symlink_target_change_invalidates_snapshot_fingerprint(tmp_path: Path) -> None:
    repo, wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "va_sym", "va-sym")
    link_path = wt_path / "link.txt"
    try:
        os.symlink("README.md", link_path)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation unavailable on this host: {exc}")

    mgr = GitWorktreeManager(repo)
    fp_a = mgr.snapshot("va-sym").fingerprint
    link_path.unlink()
    os.symlink("other.txt", link_path)
    fp_b = mgr.snapshot("va-sym").fingerprint
    assert fp_a != fp_b


def test_repeated_and_concurrent_verified_approval_requests(tmp_path: Path) -> None:
    repo, _wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "va_conc", "va-conc")
    snap = GitWorktreeManager(repo).snapshot("va-conc")
    db_path = tmp_path / "va_conc.db"
    setup_store = SQLiteTaskEventStore(db_path)
    setup_store.initialize()
    try:
        setup_orch = Orchestrator(setup_store)
        _advance_to_verifying(setup_orch, "va-conc")
        ver_evt_id = _record_verification(
            setup_orch,
            "va-conc",
            branch=snap.branch,
            head_commit=snap.head_commit_sha,
            worktree_fingerprint=snap.fingerprint,
            worktree_ignored_policy=snap.ignored_policy,
            passed=True,
        )
        setup_orch.request_verified_approval(
            "va-conc",
            verification_event_id=ver_evt_id,
            live_branch=snap.branch,
            live_head_commit=snap.head_commit_sha,
            live_worktree_fingerprint=snap.fingerprint,
        )
    finally:
        setup_store.close()

    # Concurrent approve vs reject across two separate SQLite store connections.
    store_a = SQLiteTaskEventStore(db_path)
    store_b = SQLiteTaskEventStore(db_path)
    store_a.initialize()
    store_b.initialize()
    barrier = threading.Barrier(2)
    results: dict[str, Any] = {}

    def worker_approve() -> None:
        orch = Orchestrator(store_a)
        barrier.wait()
        try:
            task = orch.approve_verified_changes(
                "va-conc",
                actor="human:a",
                live_branch=snap.branch,
                live_head_commit=snap.head_commit_sha,
                live_worktree_fingerprint=snap.fingerprint,
            )
            results["approve"] = task.state.value
        except Exception as exc:
            results["approve_err"] = type(exc)

    def worker_reject() -> None:
        orch = Orchestrator(store_b)
        barrier.wait()
        try:
            task = orch.reject_verified_changes("va-conc", actor="human:b")
            results["reject"] = task.state.value
        except Exception as exc:
            results["reject_err"] = type(exc)

    try:
        t1 = threading.Thread(target=worker_approve)
        t2 = threading.Thread(target=worker_reject)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
    finally:
        store_a.close()
        store_b.close()

    successes = [k for k in ("approve", "reject") if k in results]
    errors = [results[k] for k in ("approve_err", "reject_err") if k in results]
    assert len(successes) == 1
    assert errors == [ConcurrentModificationError]

    # Repeated requests after terminal state must fail with no duplicate events.
    check_store = SQLiteTaskEventStore(db_path)
    check_store.initialize()
    try:
        check_orch = Orchestrator(check_store)
        with pytest.raises(InvalidStateTransitionError):
            check_orch.approve_verified_changes(
                "va-conc",
                actor="human:c",
                live_branch=snap.branch,
                live_head_commit=snap.head_commit_sha,
                live_worktree_fingerprint=snap.fingerprint,
            )
        with pytest.raises(InvalidStateTransitionError):
            check_orch.reject_verified_changes("va-conc", actor="human:c")

        history = check_orch.get_history("va-conc")
        exit_events = [
            e
            for e in history
            if e.event_type in {EventType.APPROVAL_GRANTED, EventType.APPROVAL_REJECTED}
            and e.from_state == WorkflowState.AWAITING_APPROVAL
        ]
        assert len(exit_events) == 1
        assert check_orch.check_task_integrity("va-conc").healthy is True
    finally:
        check_store.close()
