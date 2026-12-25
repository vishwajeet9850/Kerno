"""Offline tests for Milestone 2, Slice 4 DockerVerifier and `workspace verify`."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from kerno import (
    DockerVerifier,
    GitWorktreeManager,
    VerificationCheck,
    VerificationSuiteResult,
    WorkspaceError,
    WorkspaceVerifyConfig,
    WorkspaceVerifyResult,
)
from kerno.cli import main as cli_main

pytestmark = pytest.mark.integration

_FAKE_DOCKER_SCRIPT = r"""
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
mode = os.environ.get("FAKE_DOCKER_MODE", "pass")
record_path = os.environ.get("FAKE_DOCKER_RECORD")
if record_path:
    p = Path(record_path)
    existing = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
    existing.append(args)
    p.write_text(json.dumps(existing), encoding="utf-8")

if args[:2] == ["image", "inspect"]:
    if mode == "missing_image":
        sys.stderr.write("Error: No such image\n")
        sys.exit(1)
    if mode == "inspect_timeout":
        time.sleep(5)
    sys.stdout.write("[]\n")
    sys.exit(0)

if args[:2] == ["rm", "-f"]:
    sys.stdout.write(args[-1] + "\n")
    sys.exit(0)

if args[:1] == ["run"]:
    if mode == "timeout":
        sys.stdout.write("partial stdout before timeout\n")
        sys.stdout.flush()
        time.sleep(10)
        sys.exit(0)
    if mode == "fail":
        sys.stdout.write("1 failed\n")
        sys.stderr.write("assertion error\n")
        sys.exit(1)
    if mode == "huge_output":
        placeholder = "sk-" + "proj-VerifyPlaceholderSecret9876543210"
        sys.stdout.write(f"OUT:{placeholder}:" + ("A" * 100000) + "\n")
        sys.stderr.write(f"ERR:{placeholder}:" + ("B" * 100000) + "\n")
        sys.exit(0)
    sys.stdout.write("5 passed in 0.12s\n")
    sys.exit(0)

sys.stderr.write(f"unexpected docker args: {args}\n")
sys.exit(2)
"""


def _git(repo: Path, *args: str) -> str:
    git_exe = shutil.which("git")
    assert git_exe is not None, "git executable required for workspace verify tests"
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
    (repo / "README.md").write_text("hello kerno\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "README.md")
    _git(repo, "commit", "-m", "Initial commit")
    base_sha = _git(repo, "rev-parse", "HEAD")
    mgr = GitWorktreeManager(repo)
    info = mgr.create(task_id)
    return repo.resolve(), Path(info.worktree_path).resolve(), base_sha


def _install_fake_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str = "pass",
) -> list[dict[str, Any]]:
    """Patch `shutil.which('docker')` and `kerno.verify.subprocess.Popen` to run fake Docker.

    Executes `_FAKE_DOCKER_SCRIPT` as a real child OS process via `sys.executable` so pipe
    draining, byte truncation, exit codes, and timeouts run end-to-end without Windows `.cmd`
    argument-quoting corruption.
    """
    fake_script = tmp_path / "fake_docker.py"
    fake_script.write_text(_FAKE_DOCKER_SCRIPT, encoding="utf-8")
    fake_exe = str(tmp_path / "docker-fake")
    record_file = tmp_path / "docker_calls.json"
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
        calls.append({"cmd": cmd_list, "env": passed_env, "shell": kwargs.get("shell")})
        child_env = {
            **passed_env,
            "FAKE_DOCKER_MODE": mode,
            "FAKE_DOCKER_RECORD": str(record_file),
        }
        new_kwargs = dict(kwargs)
        new_kwargs["env"] = child_env
        return real_popen([sys.executable, str(fake_script), *cmd_list[1:]], *args, **new_kwargs)

    monkeypatch.setattr("kerno.verify.shutil.which", fake_which)
    monkeypatch.setattr("kerno.verify.subprocess.Popen", spy_popen)
    return calls


def test_workspace_verify_success_argv_env_isolation_and_dirty_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, base_sha = _init_repo_with_worktree(tmp_path, "v_ok_repo", "verify-ok")
    # Simulate an applied patch inside the task worktree (dirty worktree is allowed).
    (wt_path / "README.md").write_text("hello kerno\napplied\n", encoding="utf-8")

    # Inject host secrets and unrelated vars that MUST NOT reach the docker subprocess.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "proj-ShouldNeverLeak1234567890")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza" + "ShouldNeverLeak1234567890123456")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-" + "ant-ShouldNeverLeak1234567890")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/secret/creds.json")
    monkeypatch.setenv("KERNO_DB_PATH", "/secret/kerno.db")
    monkeypatch.setenv("UNRELATED_HOST_VAR", "do-not-forward")

    calls = _install_fake_docker(tmp_path, monkeypatch, mode="pass")
    rc = cli_main(
        [
            "--json",
            "workspace",
            "verify",
            "verify-ok",
            "--image",
            "kerno-test-runner:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    result = WorkspaceVerifyResult.model_validate(payload)
    assert result.passed is True
    assert result.timed_out is False
    assert result.exit_code == 0
    assert result.branch == "kerno/verify-ok"
    assert result.image == "kerno-test-runner:local"
    assert result.user == "65534:65534"
    assert result.command == ["python", "-m", "pytest", "-p", "no:cacheprovider"]
    assert "5 passed" in result.stdout
    assert result.stdout_truncated is False
    assert result.stderr_truncated is False

    assert len(calls) == 2
    inspect_call, run_call = calls[0], calls[1]
    assert inspect_call["cmd"][1:] == ["image", "inspect", "--", "kerno-test-runner:local"]

    argv = run_call["cmd"][1:]
    assert argv[0] == "run"
    assert "--rm" in argv
    assert "--pull=never" in argv
    assert "--network=none" in argv
    assert "--read-only" in argv
    assert "--user=65534:65534" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges" in argv
    assert "--cpus=1.0" in argv
    assert "--memory=512m" in argv
    assert "--memory-swap=512m" in argv
    assert "--pids-limit=128" in argv
    assert "--workdir=/workspace" in argv
    assert "/tmp:rw,noexec,nosuid,nodev,mode=1777,size=64m" in argv  # noqa: S108
    assert f"type=bind,source={wt_path},target=/workspace,readonly" in argv
    assert "--entrypoint=python" in argv
    assert argv.index("--entrypoint=python") < argv.index("kerno-test-runner:local")
    assert argv[-6:] == [
        "--entrypoint=python",
        "kerno-test-runner:local",
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
    ]
    assert "--env" in argv
    env_pairs = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--env"]
    assert env_pairs == [
        "PYTHONDONTWRITEBYTECODE=1",
        "TMPDIR=/tmp",
        "HOME=/tmp",
    ]

    # Verify minimal host env allowlist stripped all secrets and unrelated vars.
    for call in calls:
        host_env = call["env"]
        for forbidden in (
            "OPENAI_API_KEY",
            "GEMINI_API_KEY",
            "ANTHROPIC_API_KEY",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "KERNO_DB_PATH",
            "UNRELATED_HOST_VAR",
        ):
            assert forbidden not in host_env

    # Neither the worktree patch nor the main checkout was altered.
    assert (wt_path / "README.md").read_text(encoding="utf-8") == "hello kerno\napplied\n"
    assert (repo / "README.md").read_text(encoding="utf-8") == "hello kerno\n"
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha


def test_workspace_verify_failure_and_timeout_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "v_fail_repo", "verify-fail")

    _install_fake_docker(tmp_path, monkeypatch, mode="fail")
    rc_fail = cli_main(
        [
            "--json",
            "workspace",
            "verify",
            "verify-fail",
            "--image",
            "kerno-test-runner:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc_fail == 1
    fail_res = WorkspaceVerifyResult.model_validate(json.loads(capsys.readouterr().out))
    assert fail_res.passed is False
    assert fail_res.timed_out is False
    assert fail_res.exit_code == 1
    assert "1 failed" in fail_res.stdout
    assert "assertion error" in fail_res.stderr

    # Timeout path triggers best-effort container cleanup via `docker rm -f -- <name>`.
    timeout_calls = _install_fake_docker(tmp_path, monkeypatch, mode="timeout")
    rc_to = cli_main(
        [
            "--json",
            "workspace",
            "verify",
            "verify-fail",
            "--image",
            "kerno-test-runner:local",
            "--timeout",
            "1.5",
            "--repo",
            str(repo),
        ]
    )
    to_captured = capsys.readouterr()
    assert rc_to == 1, to_captured.err
    to_res = WorkspaceVerifyResult.model_validate(json.loads(to_captured.out))
    assert to_res.passed is False
    assert to_res.timed_out is True
    assert to_res.exit_code is None
    assert len(timeout_calls) == 3
    cleanup_cmd = timeout_calls[2]["cmd"][1:]
    assert cleanup_cmd == ["rm", "-f", "--", to_res.container_name]


def test_workspace_verify_bounds_and_redacts_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "v_out_repo", "verify-out")
    _install_fake_docker(tmp_path, monkeypatch, mode="huge_output")

    placeholder = "sk-" + "proj-VerifyPlaceholderSecret9876543210"
    verifier = DockerVerifier(repo)
    cfg = WorkspaceVerifyConfig(
        image="kerno-test-runner:local",
        max_output_bytes=4096,
    )
    res = verifier.verify("verify-out", cfg)
    assert res.passed is True
    assert res.stdout_truncated is True
    assert res.stderr_truncated is True
    assert len(res.stdout.encode("utf-8")) <= 4096
    assert len(res.stderr.encode("utf-8")) <= 4096
    assert placeholder not in res.stdout
    assert placeholder not in res.stderr


def test_workspace_verify_missing_docker_and_missing_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "v_miss_repo", "verify-miss")
    before = (wt_path / "README.md").read_text(encoding="utf-8")

    # 1. Docker executable missing from PATH.
    real_which = shutil.which
    monkeypatch.setattr(
        "kerno.verify.shutil.which",
        lambda cmd, *args, **kwargs: None if cmd == "docker" else real_which(cmd, *args, **kwargs),
    )
    rc_no_docker = cli_main(
        [
            "workspace",
            "verify",
            "verify-miss",
            "--image",
            "kerno-test-runner:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc_no_docker == 1
    assert "Docker executable was not found" in capsys.readouterr().err
    assert (wt_path / "README.md").read_text(encoding="utf-8") == before

    # 2. Image missing locally: fails without invoking `docker run`.
    calls = _install_fake_docker(tmp_path, monkeypatch, mode="missing_image")
    rc_no_image = cli_main(
        [
            "workspace",
            "verify",
            "verify-miss",
            "--image",
            "not-built:local",
            "--repo",
            str(repo),
        ]
    )
    assert rc_no_image == 1
    err_text = capsys.readouterr().err
    assert "not available locally" in err_text
    assert "automatic pulls are disabled" in err_text
    assert len(calls) == 1
    assert calls[0]["cmd"][1:3] == ["image", "inspect"]
    assert (wt_path / "README.md").read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "bad_image",
    [
        "",
        "--pull=always",
        "my image:latest",
        "repo/img;rm -rf /",
        "../evil:latest",
        "repo/img:",
        "a" * 256,
    ],
)
def test_workspace_verify_rejects_invalid_images_and_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_image: str,
) -> None:
    with pytest.raises((WorkspaceError, ValidationError)):
        WorkspaceVerifyConfig(image=bad_image)

    for kwargs in (
        {"memory": "10m"},
        {"memory": "512k"},
        {"memory": "99g"},
        {"timeout_seconds": 0},
        {"timeout_seconds": 601},
        {"cpus": 0},
        {"cpus": 17},
        {"pids_limit": 8},
        {"tmpfs_mb": 4},
        {"user": "0:0"},
        {"user": "0:65534"},
        {"user": "65534:0"},
        {"user": "root"},
        {"user": "root:root"},
        {"user": "nobody:nogroup"},
        {"user": ""},
        {"user": "-1:1000"},
    ):
        with pytest.raises((WorkspaceError, ValidationError)):
            WorkspaceVerifyConfig(image="kerno-test-runner:local", **kwargs)

    # Rejects missing and unregistered worktrees before running Docker.
    repo, _wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "v_inv_repo", "verify-real")
    calls = _install_fake_docker(tmp_path, monkeypatch, mode="pass")
    verifier = DockerVerifier(repo)
    cfg = WorkspaceVerifyConfig(image="kerno-test-runner:local")

    with pytest.raises(WorkspaceError, match="does not exist"):
        verifier.verify("verify-missing", cfg)

    unreg = repo / ".kerno" / "worktrees" / "verify-unreg"
    unreg.mkdir(parents=True)
    with pytest.raises(WorkspaceError, match="does not exist"):
        verifier.verify("verify-unreg", cfg)

    assert calls == []


def test_workspace_verify_rejects_comma_in_bind_mount_source_and_cli_bad_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "repo,comma", "verify-comma")
    calls = _install_fake_docker(tmp_path, monkeypatch, mode="pass")
    verifier = DockerVerifier(repo)
    with pytest.raises(WorkspaceError, match="--mount"):
        verifier.verify("verify-comma", WorkspaceVerifyConfig(image="kerno-test-runner:local"))
    assert calls == []

    rc = cli_main(
        [
            "workspace",
            "verify",
            "verify-comma",
            "--image=--bad-flag",
            "--repo",
            str(repo),
        ]
    )
    assert rc == 1
    assert "Error:" in capsys.readouterr().err

    rc_root = cli_main(
        [
            "workspace",
            "verify",
            "verify-comma",
            "--image",
            "kerno-test-runner:local",
            "--user",
            "0:0",
            "--repo",
            str(repo),
        ]
    )
    assert rc_root == 1
    assert "root" in capsys.readouterr().err.lower()


def test_workspace_verify_suite_flags_and_arbitrary_check_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "v_suite_repo", "verify-suite")

    # 1. Repeatable --check runs only selected fixed checks in order (1 inspect + 2 runs).
    calls = _install_fake_docker(tmp_path, monkeypatch, mode="pass")
    rc = cli_main(
        [
            "--json",
            "workspace",
            "verify",
            "verify-suite",
            "--image",
            "kerno-test-runner:local",
            "--check",
            "pytest",
            "--check",
            "ruff_check",
            "--repo",
            str(repo),
        ]
    )
    assert rc == 0
    suite = VerificationSuiteResult.model_validate(json.loads(capsys.readouterr().out))
    assert suite.passed is True
    assert suite.fail_fast is False
    assert [c.check for c in suite.checks] == [
        VerificationCheck.PYTEST,
        VerificationCheck.RUFF_CHECK,
    ]
    assert suite.checks_passed == 2
    assert suite.checks_failed == 0
    assert suite.checks_skipped == 0
    assert len(calls) == 3
    assert calls[0]["cmd"][1:3] == ["image", "inspect"]
    assert calls[1]["cmd"][-4:] == ["-m", "pytest", "-p", "no:cacheprovider"]
    assert calls[2]["cmd"][-5:] == ["-m", "ruff", "check", "--no-cache", "."]

    # 2. --fail-fast with failing first check skips remaining checks.
    ff_calls = _install_fake_docker(tmp_path, monkeypatch, mode="fail")
    rc_ff = cli_main(
        [
            "--json",
            "workspace",
            "verify",
            "verify-suite",
            "--image",
            "kerno-test-runner:local",
            "--fail-fast",
            "--repo",
            str(repo),
        ]
    )
    assert rc_ff == 1
    ff_suite = VerificationSuiteResult.model_validate(json.loads(capsys.readouterr().out))
    assert ff_suite.passed is False
    assert ff_suite.fail_fast is True
    assert ff_suite.checks[0].status == "failed"
    assert ff_suite.checks[1].status == "skipped"
    assert ff_suite.checks[1].container_name is None
    assert ff_suite.checks[2].status == "skipped"
    assert ff_suite.checks[2].container_name is None
    assert ff_suite.checks_failed == 1
    assert ff_suite.checks_skipped == 2
    assert len(ff_calls) == 2  # 1 inspect + 1 failed run

    # 3. Arbitrary/non-allowlisted check names are rejected before spawning Docker.
    bad_calls = _install_fake_docker(tmp_path, monkeypatch, mode="pass")
    for bad_check in ("bandit", "pytest; rm -rf /"):
        with pytest.raises(SystemExit) as exc_info:
            cli_main(
                [
                    "workspace",
                    "verify",
                    "verify-suite",
                    "--image",
                    "kerno-test-runner:local",
                    "--check",
                    bad_check,
                    "--repo",
                    str(repo),
                ]
            )
        assert exc_info.value.code != 0
    assert bad_calls == []
