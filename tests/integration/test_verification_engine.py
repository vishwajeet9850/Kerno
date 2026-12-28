"""Offline integration tests for M2 Slice 5 deterministic VerificationEngine."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from kerno import (
    ConcurrentModificationError,
    DockerVerifier,
    EventType,
    GitWorktreeManager,
    Orchestrator,
    SQLiteTaskEventStore,
    VerificationCheck,
    VerificationCheckEvidence,
    VerificationResultPayload,
    VerificationSuiteConfig,
    VerificationSuiteResult,
    WorkflowState,
)
from kerno.cli import main as cli_main

pytestmark = pytest.mark.integration

_FAKE_SUITE_DOCKER = r"""
import json
import os
import sys
import time

args = sys.argv[1:]
mode = os.environ.get("FAKE_DOCKER_MODE", "pass")
fail_check = os.environ.get("FAKE_DOCKER_FAIL_CHECK", "")
timeout_check = os.environ.get("FAKE_DOCKER_TIMEOUT_CHECK", "")
huge_check = os.environ.get("FAKE_DOCKER_HUGE_CHECK", "")

if args[:2] == ["image", "inspect"]:
    if mode == "missing_image":
        sys.stderr.write("Error: No such image\n")
        sys.exit(1)
    sys.stdout.write("[]\n")
    sys.exit(0)

if args[:2] == ["rm", "-f"]:
    sys.stdout.write(args[-1] + "\n")
    sys.exit(0)

if args[:1] == ["run"]:
    if "-m" in args:
        idx = args.index("-m")
        mod = args[idx + 1] if idx + 1 < len(args) else ""
        if mod == "pytest":
            check = "pytest"
        elif mod == "ruff" and "format" in args[idx + 2 :]:
            check = "ruff_format_check"
        elif mod == "ruff":
            check = "ruff_check"
        else:
            check = "unknown"
    else:
        check = "unknown"

    if check == timeout_check:
        sys.stdout.write(f"starting {check}\n")
        sys.stdout.flush()
        time.sleep(10)
        sys.exit(0)

    if check == huge_check:
        secret = "sk-" + "proj-SuitePlaceholderSecret1234567890"
        # Multibyte UTF-8 characters ("é"=2B, "🚀"=4B) well beyond 4 KiB and 64 KiB limits.
        sys.stdout.buffer.write((f"OUT:{secret}:" + ("é" * 40000) + "\n").encode("utf-8"))
        sys.stderr.buffer.write((f"ERR:{secret}:" + ("🚀" * 20000) + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
        sys.stderr.buffer.flush()
        sys.exit(0)

    if check == fail_check:
        sys.stdout.write(f"{check} failed\n")
        sys.stderr.write(f"{check} diagnostic\n")
        sys.exit(1)

    sys.stdout.write(f"{check} ok\n")
    sys.exit(0)

sys.stderr.write(f"unexpected docker args: {args}\n")
sys.exit(2)
"""


def _git(repo: Path, *args: str) -> str:
    git_exe = shutil.which("git")
    assert git_exe is not None, "git executable required"
    proc = subprocess.run(
        [git_exe, *args],
        cwd=str(repo),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_worktree(tmp_path: Path, name: str, task_id: str) -> tuple[Path, Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Kerno Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text(".kerno/\n", encoding="utf-8")
    (repo / "README.md").write_text("hello suite\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "README.md")
    _git(repo, "commit", "-m", "Initial commit")
    base_sha = _git(repo, "rev-parse", "HEAD")
    mgr = GitWorktreeManager(repo)
    info = mgr.create(task_id)
    return repo.resolve(), Path(info.worktree_path).resolve(), base_sha


def _seed_verifying_task(db_path: Path, task_id: str) -> None:
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        orch.create_task("Verify me", "M2 Slice 5 test task", task_id=task_id)
        for state in (
            WorkflowState.PLANNING,
            WorkflowState.IMPLEMENTING,
            WorkflowState.REVIEWING,
            WorkflowState.VERIFYING,
        ):
            orch.transition_task(task_id, state)
    finally:
        store.close()


def _install_fake_suite_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str = "pass",
    fail_check: str = "",
    timeout_check: str = "",
    huge_check: str = "",
) -> list[dict[str, Any]]:
    fake_script = tmp_path / "fake_suite_docker.py"
    fake_script.write_text(_FAKE_SUITE_DOCKER, encoding="utf-8")
    fake_exe = str(tmp_path / "docker-suite-fake")
    calls: list[dict[str, Any]] = []

    real_which = shutil.which

    def fake_which(cmd: str, *args: Any, **kwargs: Any) -> str | None:
        if cmd == "docker":
            return fake_exe
        return real_which(cmd, *args, **kwargs)

    real_popen = subprocess.Popen

    def spy_popen(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        cmd_list = list(cmd)
        if cmd_list[0] != fake_exe:
            return real_popen(cmd, *args, **kwargs)
        assert kwargs.get("shell") is False
        passed_env = dict(kwargs.get("env") or {})
        calls.append({"cmd": cmd_list, "env": passed_env})
        child_env = {
            **passed_env,
            "FAKE_DOCKER_MODE": mode,
            "FAKE_DOCKER_FAIL_CHECK": fail_check,
            "FAKE_DOCKER_TIMEOUT_CHECK": timeout_check,
            "FAKE_DOCKER_HUGE_CHECK": huge_check,
        }
        new_kwargs = dict(kwargs)
        new_kwargs["env"] = child_env
        return real_popen([sys.executable, str(fake_script), *cmd_list[1:]], *args, **new_kwargs)

    monkeypatch.setattr("kerno.verify.shutil.which", fake_which)
    monkeypatch.setattr("kerno.verify.subprocess.Popen", spy_popen)
    return calls


def test_task_verify_full_suite_pass_persistence_and_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, base_sha = _init_repo_with_worktree(tmp_path, "ve_pass_repo", "ve-pass")
    db_path = tmp_path / "ve_pass.db"
    _seed_verifying_task(db_path, "ve-pass")

    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "proj-NeverLeakEnvKey9876543210")
    monkeypatch.setenv("UNRELATED_HOST_VAR", "strip-me")
    calls = _install_fake_suite_docker(tmp_path, monkeypatch, mode="pass")

    rc = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "verify",
            "ve-pass",
            "--image",
            "kerno-test-runner:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["task_state"] == "VERIFYING"
    suite = VerificationSuiteResult.model_validate(out["verification"])
    assert suite.passed is True
    assert suite.head_commit == base_sha
    assert suite.worktree_fingerprint is not None
    assert len(suite.worktree_fingerprint) == 64
    assert suite.worktree_ignored_policy == "included"
    assert [c.check for c in suite.checks] == [
        VerificationCheck.PYTEST,
        VerificationCheck.RUFF_CHECK,
        VerificationCheck.RUFF_FORMAT_CHECK,
    ]
    assert out["event"]["event_type"] == EventType.VERIFICATION_RECORDED.value
    assert out["event"]["actor"] == "verifier:docker"
    assert out["event"]["from_state"] == "VERIFYING"
    assert out["event"]["to_state"] == "VERIFYING"

    # Single `image inspect` + 3 hardened `run` calls.
    assert len(calls) == 4
    assert calls[0]["cmd"][1:3] == ["image", "inspect"]
    for run_call in calls[1:]:
        argv = run_call["cmd"][1:]
        assert "--entrypoint=python" in argv
        assert "--user=65534:65534" in argv
        assert "--pull=never" in argv
        assert "--network=none" in argv
        assert "--read-only" in argv
        assert "--cap-drop=ALL" in argv
        assert "--security-opt=no-new-privileges" in argv
        assert "OPENAI_API_KEY" not in run_call["env"]
        assert "UNRELATED_HOST_VAR" not in run_call["env"]

    assert calls[1]["cmd"][-4:] == ["-m", "pytest", "-p", "no:cacheprovider"]
    assert calls[2]["cmd"][-5:] == ["-m", "ruff", "check", "--no-cache", "."]
    assert calls[3]["cmd"][-6:] == ["-m", "ruff", "format", "--check", "--no-cache", "."]

    # Worktree and main checkout unchanged.
    assert (wt_path / "README.md").read_text(encoding="utf-8") == "hello suite\n"
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha

    # Restart recovery: fresh store + orchestrator see intact history and healthy integrity.
    reopened = SQLiteTaskEventStore(db_path)
    reopened.initialize()
    try:
        orch = Orchestrator(reopened)
        assert orch.get_task("ve-pass").state == WorkflowState.VERIFYING
        assert orch.get_task("ve-pass").retry_count == 0
        history = orch.get_history("ve-pass")
        assert history[-1].event_type == EventType.VERIFICATION_RECORDED
        payload = VerificationResultPayload.model_validate(history[-1].payload)
        assert payload.passed is True
        assert payload.worktree_fingerprint == suite.worktree_fingerprint
        assert payload.worktree_ignored_policy == "included"
        assert orch.check_task_integrity("ve-pass").healthy is True
    finally:
        reopened.close()


@pytest.mark.parametrize("failing_check", ["pytest", "ruff_check", "ruff_format_check"])
@pytest.mark.parametrize("fail_fast", [False, True])
def test_task_verify_single_check_failure_run_all_and_fail_fast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failing_check: str,
    fail_fast: bool,
) -> None:
    task_id = f"ve-f-{failing_check[:4]}-{int(fail_fast)}"
    repo, _wt_path, _base_sha = _init_repo_with_worktree(tmp_path, f"r_{task_id}", task_id)
    db_path = tmp_path / f"{task_id}.db"
    _seed_verifying_task(db_path, task_id)
    calls = _install_fake_suite_docker(tmp_path, monkeypatch, fail_check=failing_check)

    argv = [
        "--db",
        str(db_path),
        "--json",
        "task",
        "verify",
        task_id,
        "--image",
        "kerno-test-runner:local",
        "--repo",
        str(repo),
    ]
    if fail_fast:
        argv.append("--fail-fast")
    rc = cli_main(argv)
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    suite = VerificationSuiteResult.model_validate(out["verification"])
    assert suite.passed is False
    assert out["task_state"] == "VERIFYING"

    order = ["pytest", "ruff_check", "ruff_format_check"]
    fail_idx = order.index(failing_check)
    for idx, res in enumerate(suite.checks):
        if idx < fail_idx:
            assert res.status == "passed"
        elif idx == fail_idx:
            assert res.status == "failed"
            assert res.exit_code == 1
        elif fail_fast:
            assert res.status == "skipped"
            assert res.container_name is None
            assert res.exit_code is None
        else:
            assert res.status == "passed"

    expected_runs = fail_idx + 1 if fail_fast else 3
    assert len(calls) == 1 + expected_runs  # 1 inspect + expected runs


def test_timeout_and_keyboard_interrupt_trigger_container_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "ve_to_repo", "ve-to")
    calls = _install_fake_suite_docker(tmp_path, monkeypatch, timeout_check="pytest")
    verifier = DockerVerifier(repo)
    cfg = VerificationSuiteConfig(
        image="kerno-test-runner:local",
        timeout_seconds=1.5,
        fail_fast=True,
    )
    res = verifier.verify_suite("ve-to", cfg)
    assert res.passed is False
    assert res.timed_out is True
    assert res.checks[0].status == "timed_out"
    assert res.checks[1].status == "skipped"
    assert res.checks[2].status == "skipped"
    cleanup_calls = [c["cmd"][1:] for c in calls if c["cmd"][1:3] == ["rm", "-f"]]
    assert cleanup_calls == [["rm", "-f", "--", res.checks[0].container_name]]

    # KeyboardInterrupt during `_run_bounded` must still invoke `_cleanup_container` and re-raise.
    cleaned: list[str] = []
    monkeypatch.setattr(
        verifier,
        "_ensure_local_image",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        verifier,
        "_cleanup_container",
        lambda name, _env: cleaned.append(name),
    )

    def raise_interrupt(*_a: Any, **_kw: Any) -> Any:
        raise KeyboardInterrupt("simulated ctrl-c")

    monkeypatch.setattr("kerno.verify._run_bounded", raise_interrupt)
    with pytest.raises(KeyboardInterrupt, match="simulated ctrl-c"):
        verifier.verify_suite("ve-to", VerificationSuiteConfig(image="kerno-test-runner:local"))
    assert len(cleaned) == 1
    assert cleaned[0].startswith("kerno-verify-ve-to-pytest-")


def test_missing_docker_and_missing_image_leave_db_and_worktree_clean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "ve_miss_repo", "ve-miss")
    db_path = tmp_path / "ve_miss.db"
    _seed_verifying_task(db_path, "ve-miss")
    before = (wt_path / "README.md").read_text(encoding="utf-8")

    # 1. Missing docker executable.
    real_which = shutil.which
    monkeypatch.setattr(
        "kerno.verify.shutil.which",
        lambda cmd, *args, **kwargs: None if cmd == "docker" else real_which(cmd, *args, **kwargs),
    )
    rc_no_docker = cli_main(
        [
            "--db",
            str(db_path),
            "task",
            "verify",
            "ve-miss",
            "--image",
            "kerno-test-runner:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc_no_docker == 1
    _ = capsys.readouterr()

    # 2. Missing local image.
    _install_fake_suite_docker(tmp_path, monkeypatch, mode="missing_image")
    rc_no_img = cli_main(
        [
            "--db",
            str(db_path),
            "task",
            "verify",
            "ve-miss",
            "--image",
            "missing:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc_no_img == 1
    _ = capsys.readouterr()

    assert (wt_path / "README.md").read_text(encoding="utf-8") == before
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        events = store.get_events("ve-miss")
        assert not any(e.event_type == EventType.VERIFICATION_RECORDED for e in events)
    finally:
        store.close()


def test_huge_multibyte_output_truncation_and_redaction_in_result_and_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "ve_big_repo", "ve-big")
    db_path = tmp_path / "ve_big.db"
    _seed_verifying_task(db_path, "ve-big")
    _install_fake_suite_docker(tmp_path, monkeypatch, huge_check="pytest")

    rc = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "verify",
            "ve-big",
            "--image",
            "kerno-test-runner:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    suite = VerificationSuiteResult.model_validate(out["verification"])
    secret = "sk-" + "proj-SuitePlaceholderSecret1234567890"
    pytest_res = suite.checks[0]
    assert pytest_res.stdout_truncated is True
    assert pytest_res.stderr_truncated is True
    assert secret not in pytest_res.stdout
    assert secret not in pytest_res.stderr
    assert pytest_res.stdout.encode("utf-8").decode("utf-8") == pytest_res.stdout
    assert pytest_res.stderr.encode("utf-8").decode("utf-8") == pytest_res.stderr

    # Raw SQLite verification: redacted, valid UTF-8, bounded, and no runtime paths/container name.
    raw = sqlite3.connect(str(db_path))
    row = raw.execute(
        "SELECT payload_json FROM task_events WHERE task_id = 've-big' AND event_type = ?",
        (EventType.VERIFICATION_RECORDED.value,),
    ).fetchone()
    raw.close()
    assert row is not None
    payload_json = row[0]
    assert secret not in payload_json
    assert "container_name" not in payload_json
    assert "repo_root" not in payload_json
    assert "worktree_path" not in payload_json
    persisted = VerificationResultPayload.model_validate(json.loads(payload_json))
    assert persisted.checks[0].stdout_truncated is True
    assert persisted.checks[0].stderr_truncated is True


def test_task_verify_rejects_non_verifying_state_and_blocks_record_event_spoofing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "ve_gate_repo", "ve-gate")
    db_path = tmp_path / "ve_gate.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        Orchestrator(store).create_task("Pending task", "Cannot verify yet", task_id="ve-gate")
    finally:
        store.close()

    calls = _install_fake_suite_docker(tmp_path, monkeypatch, mode="pass")
    rc = cli_main(
        [
            "--db",
            str(db_path),
            "task",
            "verify",
            "ve-gate",
            "--image",
            "kerno-test-runner:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc == 1
    assert "VERIFYING" in capsys.readouterr().err
    assert calls == []

    # Spoofing VERIFICATION_RECORDED via `task record-event` must be rejected by CLI parser,
    # and a verifier AgentResult must emit AGENT_RESULT_RECORDED, not VERIFICATION_RECORDED.
    with pytest.raises(SystemExit) as exc_info:
        cli_main(
            [
                "--db",
                str(db_path),
                "task",
                "record-event",
                "ve-gate",
                "--event-type",
                "verification.recorded",
                "--role",
                "verifier",
                "--status",
                "success",
                "--summary",
                "Fake pass",
            ]
        )
    assert exc_info.value.code != 0
    _ = capsys.readouterr()

    _seed_verifying_task(db_path, "ve-gate-ver")
    rc_agent = cli_main(
        [
            "--db",
            str(db_path),
            "task",
            "record-event",
            "ve-gate-ver",
            "--role",
            "verifier",
            "--status",
            "success",
            "--summary",
            "Agent verifier note",
        ]
    )
    assert rc_agent == 0
    _ = capsys.readouterr()

    check_store = SQLiteTaskEventStore(db_path)
    check_store.initialize()
    try:
        assert not any(
            e.event_type == EventType.VERIFICATION_RECORDED
            for e in check_store.get_events("ve-gate")
        )
        ver_events = check_store.get_events("ve-gate-ver")
        assert ver_events[-1].event_type == EventType.AGENT_RESULT_RECORDED
        assert not any(e.event_type == EventType.VERIFICATION_RECORDED for e in ver_events)
    finally:
        check_store.close()


def test_concurrent_state_change_during_docker_run_raises_conflict(tmp_path: Path) -> None:
    db_path = tmp_path / "ve_race.db"
    _seed_verifying_task(db_path, "ve-race")

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        snap = orch.get_task("ve-race")
        assert snap.state == WorkflowState.VERIFYING

        # Simulate another worker transitioning the task while Docker was executing.
        orch.transition_task("ve-race", WorkflowState.IMPLEMENTING)

        payload = VerificationResultPayload(
            verification_id="ver-race-1",
            image="kerno-test-runner:local",
            user="65534:65534",
            worktree_branch="kerno/ve-race",
            passed=True,
            timed_out=False,
            total_duration_seconds=0.5,
            checks=[
                VerificationCheckEvidence(
                    check=VerificationCheck.PYTEST,
                    command=["python", "-m", "pytest", "-p", "no:cacheprovider"],
                    status="passed",
                    exit_code=0,
                    passed=True,
                    timed_out=False,
                    duration_seconds=0.5,
                    stdout_excerpt="1 passed\n",
                    stderr_excerpt="",
                    message="Passed.",
                )
            ],
            summary="1/1 verification checks passed.",
        )
        with pytest.raises(ConcurrentModificationError):
            orch.record_verification_result(
                "ve-race",
                payload,
                expected_state=snap.state,
                expected_retry_count=snap.retry_count,
            )

        assert orch.get_task("ve-race").state == WorkflowState.IMPLEMENTING
        assert not any(
            e.event_type == EventType.VERIFICATION_RECORDED for e in orch.get_history("ve-race")
        )
    finally:
        store.close()
