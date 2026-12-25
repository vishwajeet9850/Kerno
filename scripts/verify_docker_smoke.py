"""Real Docker smoke test for Kerno's Milestone 2, Slice 4 `workspace verify`.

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
    DockerVerifier,
    GitWorktreeManager,
    WorkspaceVerifyConfig,
)

FAIL_ENTRYPOINT_SENTINEL = "FAIL_ENTRYPOINT_SENTINEL"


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


def run_smoke(image: str) -> None:
    docker_exe = _require_docker()
    git_exe = shutil.which("git")
    if git_exe is None:
        raise RuntimeError("Git executable is not available on PATH.")

    _confirm_default_entrypoint_fails(docker_exe, image)

    with tempfile.TemporaryDirectory(prefix="kerno_docker_smoke_") as tmpdir:
        repo = Path(tmpdir) / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        _run_checked(git_exe, ["init", "-b", "main"], cwd=repo)
        _run_checked(git_exe, ["config", "user.name", "Kerno Smoke"], cwd=repo)
        _run_checked(git_exe, ["config", "user.email", "smoke@example.invalid"], cwd=repo)
        (repo / ".gitignore").write_text(".kerno/\n", encoding="utf-8")
        (repo / "test_smoke.py").write_text(
            "import os\n"
            "from pathlib import Path\n\n"
            "def test_smoke(tmp_path: Path) -> None:\n"
            "    assert 1 + 1 == 2\n"
            "    assert os.getuid() != 0\n"
            "    assert os.geteuid() != 0\n"
            "    assert os.getgid() != 0\n"
            "    assert os.getegid() != 0\n"
            "    assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
            "    assert os.environ.get('OPENAI_API_KEY') is None\n"
            "    probe = tmp_path / 'writable.txt'\n"
            "    probe.write_text('ok', encoding='utf-8')\n"
            "    assert probe.read_text(encoding='utf-8') == 'ok'\n",
            encoding="utf-8",
        )
        _run_checked(git_exe, ["add", ".gitignore", "test_smoke.py"], cwd=repo)
        _run_checked(git_exe, ["commit", "-m", "Add smoke test"], cwd=repo)
        base_sha = _run_checked(git_exe, ["rev-parse", "HEAD"], cwd=repo)

        manager = GitWorktreeManager(repo)
        info = manager.create("docker-smoke")
        wt_path = Path(info.worktree_path)

        main_before = _snapshot_tree(repo)
        wt_before = _snapshot_tree(wt_path)
        main_status_before = _run_checked(
            git_exe, ["status", "--porcelain=v1", "--untracked-files=all"], cwd=repo
        )
        wt_status_before = _run_checked(
            git_exe, ["status", "--porcelain=v1", "--untracked-files=all"], cwd=wt_path
        )

        verifier = DockerVerifier(repo)
        config = WorkspaceVerifyConfig(image=image, timeout_seconds=60.0)
        result = verifier.verify("docker-smoke", config)

        if result.timed_out or not result.passed or result.exit_code != 0:
            raise RuntimeError(
                f"DockerVerifier failed (passed={result.passed}, timed_out={result.timed_out}, "
                f"exit_code={result.exit_code}): stdout={result.stdout!r} stderr={result.stderr!r}"
            )
        if result.command != ["python", "-m", "pytest", "-p", "no:cacheprovider"]:
            raise RuntimeError(f"Unexpected command recorded: {result.command!r}")
        if result.user != "65534:65534":
            raise RuntimeError(f"Unexpected container user recorded: {result.user!r}")
        if "1 passed" not in result.stdout:
            raise RuntimeError(f"Expected '1 passed' in pytest stdout, got: {result.stdout!r}")
        if FAIL_ENTRYPOINT_SENTINEL in result.stdout or FAIL_ENTRYPOINT_SENTINEL in result.stderr:
            raise RuntimeError("Failing default ENTRYPOINT ran instead of --entrypoint=python.")
        if result.stdout_truncated or result.stderr_truncated:
            raise RuntimeError("Unexpected output truncation during single-test smoke run.")

        assert _snapshot_tree(wt_path) == wt_before, "Task worktree files changed during verify."
        assert _snapshot_tree(repo) == main_before, "Main checkout files changed during verify."
        assert (
            _run_checked(
                git_exe, ["status", "--porcelain=v1", "--untracked-files=all"], cwd=wt_path
            )
            == wt_status_before
        ), "Task worktree git status changed during verify."
        assert (
            _run_checked(git_exe, ["status", "--porcelain=v1", "--untracked-files=all"], cwd=repo)
            == main_status_before
        ), "Main checkout git status changed during verify."
        assert _run_checked(git_exe, ["rev-parse", "HEAD"], cwd=wt_path) == base_sha
        assert _run_checked(git_exe, ["rev-parse", "HEAD"], cwd=repo) == base_sha
        assert _run_checked(git_exe, ["rev-parse", "--abbrev-ref", "HEAD"], cwd=wt_path) == (
            "kerno/docker-smoke"
        )

        manager.remove("docker-smoke")

    print(
        f"OK: real DockerVerifier smoke test passed with image={image!r}, "
        f"exit_code={result.exit_code}, worktree unchanged."
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the real Docker smoke test for `kerno workspace verify`."
    )
    parser.add_argument(
        "--image",
        required=True,
        help="Locally built Docker image with pytest and a failing default ENTRYPOINT.",
    )
    args = parser.parse_args()
    run_smoke(args.image)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
