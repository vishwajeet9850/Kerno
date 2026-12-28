"""Real Docker smoke test for Kerno's Milestone 2 Slice 4/5 Docker verification.

Intended to run in an environment with a working Docker daemon (for example, the
required `.github/workflows/docker-verify.yml` GitHub Actions job). Fails loudly
if Docker or the specified local image is unavailable — never skips silently.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

from kerno import (
    DEFAULT_VERIFY_CHECKS,
    DockerVerifier,
    EventType,
    GitWorktreeManager,
    Orchestrator,
    SQLiteTaskEventStore,
    VerificationCheck,
    VerificationSuiteConfig,
    VerificationSuiteResult,
    WorkflowState,
)
from kerno.orchestrator import VERIFICATION_ACTOR

FAIL_ENTRYPOINT_SENTINEL = "FAIL_ENTRYPOINT_SENTINEL"

_POSITIVE_SMOKE_TEST = (
    "import os\n"
    "from pathlib import Path\n"
    "\n"
    "\n"
    "def test_smoke(tmp_path: Path) -> None:\n"
    "    assert 1 + 1 == 2\n"
    "    assert os.getuid() != 0\n"
    "    assert os.geteuid() != 0\n"
    "    assert os.getgid() != 0\n"
    "    assert os.getegid() != 0\n"
    '    assert os.environ.get("PYTHONDONTWRITEBYTECODE") == "1"\n'
    '    assert os.environ.get("OPENAI_API_KEY") is None\n'
    '    probe = tmp_path / "writable.txt"\n'
    '    probe.write_text("ok", encoding="utf-8")\n'
    '    assert probe.read_text(encoding="utf-8") == "ok"\n'
)

# Intentional Ruff F401 unused import and formatting issues (1 blank line, x=1+2, single quotes).
_NEGATIVE_SMOKE_TEST = (
    "import json\n"
    "import os\n"
    "from pathlib import Path\n"
    "\n"
    "def test_smoke_negative(tmp_path: Path) -> None:\n"
    "    x=1+2\n"
    "    assert x == 3\n"
    "    assert os.getuid() != 0\n"
    "    assert os.geteuid() != 0\n"
    "    assert os.getgid() != 0\n"
    "    assert os.getegid() != 0\n"
    "    assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
    "    assert os.environ.get('OPENAI_API_KEY') is None\n"
    "    probe = tmp_path / 'writable.txt'\n"
    "    probe.write_text('ok', encoding='utf-8')\n"
    "    assert probe.read_text(encoding='utf-8') == 'ok'\n"
)


def _run_checked(exe: str, args: list[str], *, cwd: Path | None = None) -> str:
    proc = subprocess.run(  # noqa: S603
        [exe, *args],
        cwd=str(cwd) if cwd is not None else None,
        shell=False,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(
            f"Command failed (exit {proc.returncode}): {Path(exe).name} {' '.join(args)}: {detail}"
        )
    return proc.stdout.strip()


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if ".git" in rel.parts or ".kerno" in rel.parts:
            continue
        if path.is_file():
            snapshot[rel.as_posix()] = path.read_bytes()
    return snapshot


def _require_docker() -> str:
    docker_exe = shutil.which("docker")
    if docker_exe is None:
        raise RuntimeError("Docker CLI is not available on PATH; real Docker smoke test failed.")
    proc = subprocess.run(  # noqa: S603
        [docker_exe, "info"],
        shell=False,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(
            f"Docker daemon is not reachable (exit {proc.returncode}): {detail or 'unknown error'}"
        )
    return docker_exe


def _confirm_default_entrypoint_fails(docker_exe: str, image: str) -> None:
    proc = subprocess.run(  # noqa: S603
        [
            docker_exe,
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            image,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
        ],
        shell=False,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    if proc.returncode == 0 or FAIL_ENTRYPOINT_SENTINEL not in combined:
        raise RuntimeError(
            "Test image default ENTRYPOINT did not fail with the expected sentinel "
            f"(exit {proc.returncode}); output={combined.strip()!r}"
        )


def _init_smoke_repo(git_exe: str, repo: Path, filename: str, test_source: str) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _run_checked(git_exe, ["init", "-b", "main"], cwd=repo)
    _run_checked(git_exe, ["config", "user.name", "Kerno Smoke"], cwd=repo)
    _run_checked(git_exe, ["config", "user.email", "smoke@example.invalid"], cwd=repo)
    (repo / ".gitignore").write_text(".kerno/\n", encoding="utf-8")
    # Windows Docker Desktop bind mounts expose files as mode 0o100777 (executable),
    # which triggers Ruff EXE002 on non-executable test modules unless ignored.
    (repo / "pyproject.toml").write_text(
        '[tool.ruff.lint]\nignore = ["EXE002"]\n',
        encoding="utf-8",
    )
    (repo / filename).write_text(test_source, encoding="utf-8")
    _run_checked(git_exe, ["add", ".gitignore", "pyproject.toml", filename], cwd=repo)
    _run_checked(git_exe, ["commit", "-m", "Add smoke test"], cwd=repo)
    return _run_checked(git_exe, ["rev-parse", "HEAD"], cwd=repo)


def _assert_worktree_unchanged(
    git_exe: str,
    repo: Path,
    wt_path: Path,
    *,
    main_before: dict[str, bytes],
    wt_before: dict[str, bytes],
    main_status_before: str,
    wt_status_before: str,
    base_sha: str,
    branch: str,
) -> None:
    assert _snapshot_tree(wt_path) == wt_before, "Task worktree files changed during verify."
    assert _snapshot_tree(repo) == main_before, "Main checkout files changed during verify."
    assert (
        _run_checked(git_exe, ["status", "--porcelain=v1", "--untracked-files=all"], cwd=wt_path)
        == wt_status_before
    ), "Task worktree git status changed during verify."
    assert (
        _run_checked(git_exe, ["status", "--porcelain=v1", "--untracked-files=all"], cwd=repo)
        == main_status_before
    ), "Main checkout git status changed during verify."
    assert _run_checked(git_exe, ["rev-parse", "HEAD"], cwd=wt_path) == base_sha
    assert _run_checked(git_exe, ["rev-parse", "HEAD"], cwd=repo) == base_sha
    assert _run_checked(git_exe, ["rev-parse", "--abbrev-ref", "HEAD"], cwd=wt_path) == branch


def _assert_no_sentinel(stdout: str, stderr: str) -> None:
    if FAIL_ENTRYPOINT_SENTINEL in stdout or FAIL_ENTRYPOINT_SENTINEL in stderr:
        raise RuntimeError("Failing default ENTRYPOINT ran instead of --entrypoint=python.")


def _format_suite_report(suite: VerificationSuiteResult) -> str:
    """Format every check's name, status, exit code, stdout, and stderr for diagnostics."""
    lines = [
        f"suite summary: passed={suite.passed} timed_out={suite.timed_out} "
        f"passed_count={suite.checks_passed} failed_count={suite.checks_failed} "
        f"timed_out_count={suite.checks_timed_out} skipped_count={suite.checks_skipped} "
        f"user={suite.user!r} message={suite.message!r}"
    ]
    for check_res in suite.checks:
        lines.append(
            f"  - check={check_res.check.value} status={check_res.status} "
            f"exit_code={check_res.exit_code} "
            f"stdout={check_res.stdout!r} stderr={check_res.stderr!r}"
        )
    return "\n".join(lines)


def _advance_to_verifying(orchestrator: Orchestrator, task_id: str, title: str) -> None:
    orchestrator.create_task(title, f"Smoke test verification for {task_id}", task_id=task_id)
    for target in (
        WorkflowState.PLANNING,
        WorkflowState.IMPLEMENTING,
        WorkflowState.REVIEWING,
        WorkflowState.VERIFYING,
    ):
        orchestrator.transition_task(task_id, target, actor="smoke", reason="docker smoke setup")


def run_smoke(image: str) -> None:
    docker_exe = _require_docker()
    git_exe = shutil.which("git")
    if git_exe is None:
        raise RuntimeError("Git executable is not available on PATH.")

    _confirm_default_entrypoint_fails(docker_exe, image)

    expected_commands = {
        VerificationCheck.PYTEST: ["python", "-m", "pytest", "-p", "no:cacheprovider"],
        VerificationCheck.RUFF_CHECK: ["python", "-m", "ruff", "check", "--no-cache", "."],
        VerificationCheck.RUFF_FORMAT_CHECK: [
            "python",
            "-m",
            "ruff",
            "format",
            "--check",
            "--no-cache",
            ".",
        ],
    }

    with tempfile.TemporaryDirectory(prefix="kerno_docker_smoke_") as tmpdir:
        tmp_root = Path(tmpdir)

        # 1. Positive 3-check suite via DockerVerifier.verify_suite()
        pos_repo = tmp_root / "repo_positive"
        pos_base_sha = _init_smoke_repo(git_exe, pos_repo, "test_smoke.py", _POSITIVE_SMOKE_TEST)
        pos_manager = GitWorktreeManager(pos_repo)
        pos_info = pos_manager.create("docker-smoke")
        pos_wt = Path(pos_info.worktree_path)

        pos_main_before = _snapshot_tree(pos_repo)
        pos_wt_before = _snapshot_tree(pos_wt)
        pos_main_status_before = _run_checked(
            git_exe, ["status", "--porcelain=v1", "--untracked-files=all"], cwd=pos_repo
        )
        pos_wt_status_before = _run_checked(
            git_exe, ["status", "--porcelain=v1", "--untracked-files=all"], cwd=pos_wt
        )

        pos_verifier = DockerVerifier(pos_repo)
        suite_config = VerificationSuiteConfig(image=image, timeout_seconds=60.0)
        pos_suite = pos_verifier.verify_suite("docker-smoke", suite_config)

        if (
            pos_suite.timed_out
            or not pos_suite.passed
            or pos_suite.checks_passed != 3
            or pos_suite.checks_failed != 0
            or pos_suite.checks_timed_out != 0
            or pos_suite.checks_skipped != 0
        ):
            raise RuntimeError(f"Positive verify_suite failed:\n{_format_suite_report(pos_suite)}")
        if pos_suite.user != "65534:65534":
            raise RuntimeError(f"Unexpected container user recorded: {pos_suite.user!r}")
        if [c.check for c in pos_suite.checks] != list(DEFAULT_VERIFY_CHECKS):
            raise RuntimeError(f"Unexpected check order: {[c.check for c in pos_suite.checks]!r}")
        for check_res in pos_suite.checks:
            if check_res.command != expected_commands[check_res.check]:
                raise RuntimeError(
                    f"Unexpected command for {check_res.check.value}: {check_res.command!r}"
                )
            if check_res.status != "passed" or not check_res.passed or check_res.exit_code != 0:
                raise RuntimeError(
                    f"Check {check_res.check.value} did not pass "
                    f"(status={check_res.status}, exit_code={check_res.exit_code}): "
                    f"stdout={check_res.stdout!r} stderr={check_res.stderr!r}"
                )
            _assert_no_sentinel(check_res.stdout, check_res.stderr)
            if check_res.stdout_truncated or check_res.stderr_truncated:
                raise RuntimeError(
                    f"Unexpected output truncation during positive check {check_res.check.value}."
                )
            if check_res.check == VerificationCheck.PYTEST and "1 passed" not in check_res.stdout:
                raise RuntimeError(
                    f"Expected '1 passed' in pytest stdout, got: {check_res.stdout!r}"
                )

        _assert_worktree_unchanged(
            git_exe,
            pos_repo,
            pos_wt,
            main_before=pos_main_before,
            wt_before=pos_wt_before,
            main_status_before=pos_main_status_before,
            wt_status_before=pos_wt_status_before,
            base_sha=pos_base_sha,
            branch="kerno/docker-smoke",
        )
        pos_manager.remove("docker-smoke")

        # 2. Negative real-Docker case: pytest passes while Ruff check & format fail
        neg_repo = tmp_root / "repo_negative"
        neg_base_sha = _init_smoke_repo(
            git_exe, neg_repo, "test_smoke_negative.py", _NEGATIVE_SMOKE_TEST
        )
        neg_manager = GitWorktreeManager(neg_repo)
        neg_info = neg_manager.create("docker-smoke-negative")
        neg_wt = Path(neg_info.worktree_path)

        neg_main_before = _snapshot_tree(neg_repo)
        neg_wt_before = _snapshot_tree(neg_wt)
        neg_main_status_before = _run_checked(
            git_exe, ["status", "--porcelain=v1", "--untracked-files=all"], cwd=neg_repo
        )
        neg_wt_status_before = _run_checked(
            git_exe, ["status", "--porcelain=v1", "--untracked-files=all"], cwd=neg_wt
        )

        neg_verifier = DockerVerifier(neg_repo)
        neg_suite = neg_verifier.verify_suite("docker-smoke-negative", suite_config)

        if (
            neg_suite.timed_out
            or neg_suite.passed
            or neg_suite.checks_passed != 1
            or neg_suite.checks_failed != 2
            or neg_suite.checks_timed_out != 0
            or neg_suite.checks_skipped != 0
        ):
            raise RuntimeError(
                "Negative verify_suite returned unexpected summary:\n"
                f"{_format_suite_report(neg_suite)}"
            )
        neg_by_check = {c.check: c for c in neg_suite.checks}
        for check_res in neg_suite.checks:
            _assert_no_sentinel(check_res.stdout, check_res.stderr)
        pytest_neg = neg_by_check[VerificationCheck.PYTEST]
        if pytest_neg.status != "passed" or not pytest_neg.passed or pytest_neg.exit_code != 0:
            raise RuntimeError(f"Expected pytest to pass in negative smoke case: {pytest_neg}")
        if "1 passed" not in pytest_neg.stdout:
            raise RuntimeError(
                f"Expected '1 passed' in negative pytest stdout, got: {pytest_neg.stdout!r}"
            )
        for ruff_check in (VerificationCheck.RUFF_CHECK, VerificationCheck.RUFF_FORMAT_CHECK):
            ruff_res = neg_by_check[ruff_check]
            if (
                ruff_res.status != "failed"
                or ruff_res.passed
                or ruff_res.timed_out
                or ruff_res.exit_code in (None, 0)
            ):
                raise RuntimeError(
                    f"Expected {ruff_check.value} to fail in negative smoke case: {ruff_res}"
                )

        _assert_worktree_unchanged(
            git_exe,
            neg_repo,
            neg_wt,
            main_before=neg_main_before,
            wt_before=neg_wt_before,
            main_status_before=neg_main_status_before,
            wt_status_before=neg_wt_status_before,
            base_sha=neg_base_sha,
            branch="kerno/docker-smoke-negative",
        )
        neg_manager.remove("docker-smoke-negative")

        # 3. Temp SQLite persistence, restart, and integrity round-trip
        db_path = tmp_root / "smoke.db"
        store = SQLiteTaskEventStore(db_path)
        try:
            store.initialize()
            orchestrator = Orchestrator(store)
            _advance_to_verifying(orchestrator, "docker-smoke", "Positive Docker smoke")
            _advance_to_verifying(orchestrator, "docker-smoke-negative", "Negative Docker smoke")

            pos_task = orchestrator.get_task("docker-smoke")
            pos_event = orchestrator.record_verification_result(
                "docker-smoke",
                pos_suite.to_event_payload(),
                expected_state=pos_task.state,
                expected_retry_count=pos_task.retry_count,
            )
            neg_task = orchestrator.get_task("docker-smoke-negative")
            neg_event = orchestrator.record_verification_result(
                "docker-smoke-negative",
                neg_suite.to_event_payload(),
                expected_state=neg_task.state,
                expected_retry_count=neg_task.retry_count,
            )
        finally:
            store.close()

        reopened_store = SQLiteTaskEventStore(db_path)
        try:
            reopened_store.initialize()
            reopened_orch = Orchestrator(reopened_store)
            for task_id, expected_event_id, expected_passed in (
                ("docker-smoke", pos_event.event_id, True),
                ("docker-smoke-negative", neg_event.event_id, False),
            ):
                reloaded_task = reopened_orch.get_task(task_id)
                assert reloaded_task.state == WorkflowState.VERIFYING
                assert reloaded_task.retry_count == 0
                history = reopened_orch.get_history(task_id)
                rec_events = [e for e in history if e.event_type == EventType.VERIFICATION_RECORDED]
                assert len(rec_events) == 1
                assert rec_events[0].event_id == expected_event_id
                assert rec_events[0].actor == VERIFICATION_ACTOR
                assert rec_events[0].payload["passed"] is expected_passed
                assert len(rec_events[0].payload["checks"]) == 3
                integrity = reopened_orch.check_task_integrity(task_id)
                if not integrity.healthy:
                    raise RuntimeError(
                        f"Integrity check failed for '{task_id}': {integrity.issues}"
                    )
            assert reopened_orch.check_store_integrity().healthy
        finally:
            reopened_store.close()

    print(
        f"OK: real DockerVerifier smoke suite passed with image={image!r} "
        "(positive 3-check pass, negative Ruff lint/format fail, worktrees unchanged, "
        "SQLite persistence & integrity round-trip healthy)."
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run the real Docker smoke suite for `kerno workspace verify` and `kerno task verify`."
        )
    )
    parser.add_argument(
        "--image",
        required=True,
        help="Locally built Docker image with pytest, ruff, and a failing default ENTRYPOINT.",
    )
    args = parser.parse_args()
    run_smoke(args.image)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
