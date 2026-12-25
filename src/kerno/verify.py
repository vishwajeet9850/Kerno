"""Sandboxed Docker verification for isolated task worktrees (Milestone 2, Slice 4).

Runs the fixed ``python -m pytest -p no:cacheprovider`` command inside an already-built,
explicitly identified Docker image with only the task worktree mounted read-only.

Scope boundaries:
- Never pulls or builds images automatically (``docker image inspect`` + ``--pull=never``).
- Never mounts the main repository checkout or host ``.git`` directory.
- Disables networking, uses a read-only rootfs with bounded ``/tmp`` tmpfs, drops all
  capabilities, disables privilege escalation, and enforces CPU/memory/PID/time limits.
- Passes only a minimal allowlisted host environment to ``docker`` and no host API keys.
- Invokes ``docker`` exclusively with ``shell=False`` and never accepts commands or args
  from an LLM or caller.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel, ConfigDict, Field, field_validator

from kerno.errors import WorkspaceError
from kerno.security import redact_text
from kerno.workspace import GitWorktreeManager

MAX_VERIFY_OUTPUT_BYTES = 65_536
DEFAULT_VERIFY_TIMEOUT_SECONDS = 120.0
MAX_VERIFY_TIMEOUT_SECONDS = 600.0
DEFAULT_VERIFY_CPUS = 1.0
MAX_VERIFY_CPUS = 16.0
DEFAULT_VERIFY_MEMORY = "512m"
DEFAULT_VERIFY_PIDS_LIMIT = 128
MIN_VERIFY_PIDS_LIMIT = 16
MAX_VERIFY_PIDS_LIMIT = 4096
DEFAULT_VERIFY_TMPFS_MB = 64
MIN_VERIFY_TMPFS_MB = 16
MAX_VERIFY_TMPFS_MB = 1024
DEFAULT_VERIFY_USER = "65534:65534"

_FIXED_VERIFY_ENTRYPOINT = "python"
_FIXED_VERIFY_ARGS: tuple[str, ...] = ("-m", "pytest", "-p", "no:cacheprovider")
_FIXED_VERIFY_COMMAND: tuple[str, ...] = (_FIXED_VERIFY_ENTRYPOINT, *_FIXED_VERIFY_ARGS)
_IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
_MEMORY_RE = re.compile(r"^([1-9][0-9]*)([mMgG])$")
_USER_ID_RE = re.compile(r"^([0-9]+):([0-9]+)$")
_MAX_NUMERIC_ID = 2_147_483_647
_MIN_MEMORY_MB = 64
_MAX_MEMORY_MB = 16_384
_READ_CHUNK_BYTES = 8_192
_INSPECT_TIMEOUT_SECONDS = 15.0
_CLEANUP_TIMEOUT_SECONDS = 10.0

_ALLOWED_HOST_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "SYSTEMROOT",
        "SystemRoot",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "LOCALAPPDATA",
        "APPDATA",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "DOCKER_CERT_PATH",
        "DOCKER_TLS_VERIFY",
        "DOCKER_API_VERSION",
    }
)


def validate_docker_image(image: str) -> str:
    """Validate an explicit Docker image reference (rejects flags and shell chars)."""
    if not isinstance(image, str) or not image:
        raise WorkspaceError("Docker image reference must be a non-empty string.")
    if image.startswith("-"):
        raise WorkspaceError(f"Invalid Docker image reference '{redact_text(image)}'.")
    if ".." in image or image.endswith(":"):
        raise WorkspaceError(f"Invalid Docker image reference '{redact_text(image)}'.")
    if not _IMAGE_REF_RE.match(image):
        raise WorkspaceError(
            f"Invalid Docker image reference '{redact_text(image)}': "
            "contains disallowed characters or exceeds 255 characters."
        )
    return image


def validate_memory_limit(memory: str) -> str:
    """Validate a bounded Docker memory limit string such as ``512m`` or ``2g``."""
    match = _MEMORY_RE.match(memory)
    if match is None:
        raise WorkspaceError(
            f"Invalid memory limit '{redact_text(memory)}': expected e.g. '512m' or '2g'."
        )
    value = int(match.group(1))
    unit = match.group(2).lower()
    mb = value if unit == "m" else value * 1024
    if mb < _MIN_MEMORY_MB or mb > _MAX_MEMORY_MB:
        raise WorkspaceError(
            f"Memory limit '{memory}' must be between {_MIN_MEMORY_MB}m and {_MAX_MEMORY_MB}m."
        )
    return f"{value}{unit}"


def validate_container_user(user: str) -> str:
    """Validate an explicit non-root numeric ``UID:GID`` container user string."""
    if not isinstance(user, str) or not user:
        raise WorkspaceError("Container user must be a non-empty numeric UID:GID string.")
    match = _USER_ID_RE.match(user)
    if match is None:
        raise WorkspaceError(
            f"Invalid container user '{redact_text(user)}': "
            "expected numeric non-root 'UID:GID' (e.g. '65534:65534')."
        )
    uid = int(match.group(1))
    gid = int(match.group(2))
    if uid == 0 or gid == 0:
        raise WorkspaceError(
            f"Invalid container user '{user}': root UID or GID (0) is not allowed."
        )
    if uid > _MAX_NUMERIC_ID or gid > _MAX_NUMERIC_ID:
        raise WorkspaceError(f"Invalid container user '{user}': UID/GID exceeds supported range.")
    return f"{uid}:{gid}"


def _build_minimal_docker_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a minimal allowlisted host environment for invoking the Docker CLI."""
    source = os.environ if base_env is None else base_env
    return {k: v for k, v in source.items() if k in _ALLOWED_HOST_ENV_KEYS}


def _validate_bind_source_path(source: Path) -> str:
    """Ensure the bind-mount source path cannot inject extra Docker ``--mount`` options."""
    text = str(source)
    if any(ch in text for ch in (",", "\n", "\r", "\x00")):
        raise WorkspaceError(
            "Task worktree path contains characters disallowed by Docker --mount syntax."
        )
    return text


class WorkspaceVerifyConfig(BaseModel):
    """Resource and safety limits for ``kerno workspace verify``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    image: str = Field(min_length=1, max_length=255)
    timeout_seconds: float = Field(
        default=DEFAULT_VERIFY_TIMEOUT_SECONDS,
        gt=0,
        le=MAX_VERIFY_TIMEOUT_SECONDS,
    )
    cpus: float = Field(default=DEFAULT_VERIFY_CPUS, gt=0, le=MAX_VERIFY_CPUS)
    memory: str = Field(default=DEFAULT_VERIFY_MEMORY)
    pids_limit: int = Field(
        default=DEFAULT_VERIFY_PIDS_LIMIT,
        ge=MIN_VERIFY_PIDS_LIMIT,
        le=MAX_VERIFY_PIDS_LIMIT,
    )
    tmpfs_mb: int = Field(
        default=DEFAULT_VERIFY_TMPFS_MB,
        ge=MIN_VERIFY_TMPFS_MB,
        le=MAX_VERIFY_TMPFS_MB,
    )
    user: str = Field(default=DEFAULT_VERIFY_USER)
    max_output_bytes: int = Field(default=MAX_VERIFY_OUTPUT_BYTES, gt=0, le=1_048_576)

    @field_validator("image")
    @classmethod
    def _check_image(cls, value: str) -> str:
        return validate_docker_image(value)

    @field_validator("memory")
    @classmethod
    def _check_memory(cls, value: str) -> str:
        return validate_memory_limit(value)

    @field_validator("user")
    @classmethod
    def _check_user(cls, value: str) -> str:
        return validate_container_user(value)


class WorkspaceVerifyResult(BaseModel):
    """Structured result of running fixed pytest verification inside Docker."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    repo_root: str = Field(min_length=1)
    worktree_path: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    image: str = Field(min_length=1)
    user: str = Field(min_length=3)
    container_name: str = Field(min_length=1)
    command: list[str]
    exit_code: int | None
    passed: bool
    timed_out: bool
    duration_seconds: float = Field(ge=0)
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    max_output_bytes: int = Field(gt=0)
    message: str = Field(min_length=1)


@dataclass
class _BoundedRunOutput:
    returncode: int | None
    timed_out: bool
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool


def _drain_stream(
    stream: BinaryIO | None,
    limit: int,
    buf: bytearray,
    flag: list[bool],
) -> None:
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            remaining = limit - len(buf)
            if remaining > 0:
                buf.extend(chunk[:remaining])
            if len(chunk) > remaining:
                flag[0] = True
    finally:
        stream.close()


def _run_bounded(
    cmd: list[str],
    *,
    env: dict[str, str],
    timeout_seconds: float,
    max_output_bytes: int,
) -> _BoundedRunOutput:
    """Run ``cmd`` with ``shell=False``, bounded pipe capture, and timeout killing."""
    proc = subprocess.Popen(  # noqa: S603
        cmd,
        shell=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    out_buf = bytearray()
    err_buf = bytearray()
    out_trunc = [False]
    err_trunc = [False]

    t_out = threading.Thread(
        target=_drain_stream,
        args=(proc.stdout, max_output_bytes, out_buf, out_trunc),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_stream,
        args=(proc.stderr, max_output_bytes, err_buf, err_trunc),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    timed_out = False
    returncode: int | None
    try:
        returncode = proc.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5.0)
        returncode = None

    join_timeout = 2.0
    t_out.join(timeout=join_timeout)
    t_err.join(timeout=join_timeout)

    return _BoundedRunOutput(
        returncode=returncode,
        timed_out=timed_out,
        stdout=bytes(out_buf),
        stderr=bytes(err_buf),
        stdout_truncated=out_trunc[0],
        stderr_truncated=err_trunc[0],
    )


def _format_output(raw: bytes) -> str:
    return redact_text(raw.decode("utf-8", errors="replace"))


class DockerVerifier:
    """Executes the fixed pytest suite against a task worktree inside Docker."""

    def __init__(self, repo_path: Path | str):
        self._repo_path = Path(repo_path)
        self._worktree_manager = GitWorktreeManager(self._repo_path)
        docker_exe = shutil.which("docker")
        if docker_exe is None:
            raise WorkspaceError("Docker executable was not found on PATH.")
        self._docker_exe: str = docker_exe

    def _cleanup_container(self, container_name: str, env: dict[str, str]) -> None:
        try:
            _run_bounded(
                [self._docker_exe, "rm", "-f", "--", container_name],
                env=env,
                timeout_seconds=_CLEANUP_TIMEOUT_SECONDS,
                max_output_bytes=4_096,
            )
        except OSError:
            return

    def _ensure_local_image(
        self,
        image: str,
        *,
        env: dict[str, str],
        timeout_seconds: float,
    ) -> None:
        inspect_timeout = min(timeout_seconds, _INSPECT_TIMEOUT_SECONDS)
        try:
            res = _run_bounded(
                [self._docker_exe, "image", "inspect", "--", image],
                env=env,
                timeout_seconds=inspect_timeout,
                max_output_bytes=8_192,
            )
        except OSError as exc:
            raise WorkspaceError(f"Failed to execute docker: {redact_text(str(exc))}") from exc

        if res.timed_out:
            raise WorkspaceError(
                f"Timed out inspecting local Docker image '{image}' after {inspect_timeout}s."
            )
        if res.returncode != 0:
            detail = _format_output(res.stderr or res.stdout).strip()
            raise WorkspaceError(
                f"Docker image '{image}' is not available locally "
                "(automatic pulls are disabled)." + (f" Details: {detail}" if detail else "")
            )

    def _build_run_argv(
        self,
        *,
        config: WorkspaceVerifyConfig,
        container_name: str,
        resolved_wt: Path,
    ) -> list[str]:
        mount_source = _validate_bind_source_path(resolved_wt)
        return [
            self._docker_exe,
            "run",
            "--rm",
            "--pull=never",
            "--name",
            container_name,
            "--network=none",
            "--read-only",
            f"--user={config.user}",
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,nodev,mode=1777,size={config.tmpfs_mb}m",  # noqa: S108
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--cpus={config.cpus}",
            f"--memory={config.memory}",
            f"--memory-swap={config.memory}",
            f"--pids-limit={config.pids_limit}",
            "--workdir=/workspace",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "TMPDIR=/tmp",
            "--env",
            "HOME=/tmp",
            "--mount",
            f"type=bind,source={mount_source},target=/workspace,readonly",
            f"--entrypoint={_FIXED_VERIFY_ENTRYPOINT}",
            config.image,
            *_FIXED_VERIFY_ARGS,
        ]

    def verify(self, task_id: str, config: WorkspaceVerifyConfig) -> WorkspaceVerifyResult:
        """Run the fixed pytest suite inside a sandboxed container for ``task_id``."""
        safe_id, repo_root, resolved_wt, current_branch = (
            self._worktree_manager.require_registered_worktree(
                task_id, operation="workspace verify"
            )
        )
        # Validate mount path before touching Docker.
        _validate_bind_source_path(resolved_wt)
        env = _build_minimal_docker_env()
        self._ensure_local_image(config.image, env=env, timeout_seconds=config.timeout_seconds)

        container_name = f"kerno-verify-{safe_id}-{secrets.token_hex(6)}"
        argv = self._build_run_argv(
            config=config,
            container_name=container_name,
            resolved_wt=resolved_wt,
        )

        started = time.monotonic()
        try:
            run_out = _run_bounded(
                argv,
                env=env,
                timeout_seconds=config.timeout_seconds,
                max_output_bytes=config.max_output_bytes,
            )
        except OSError as exc:
            raise WorkspaceError(f"Failed to execute docker: {redact_text(str(exc))}") from exc
        duration = max(0.0, time.monotonic() - started)

        if run_out.timed_out:
            self._cleanup_container(container_name, env)

        stdout = _format_output(run_out.stdout)
        stderr = _format_output(run_out.stderr)
        passed = (not run_out.timed_out) and run_out.returncode == 0
        if run_out.timed_out:
            message = (
                f"Containerized pytest timed out after {config.timeout_seconds}s "
                "(container cleanup requested)."
            )
        elif passed:
            message = "Containerized pytest passed (exit code 0)."
        else:
            message = f"Containerized pytest failed (exit code {run_out.returncode})."

        return WorkspaceVerifyResult(
            task_id=safe_id,
            repo_root=str(repo_root),
            worktree_path=str(resolved_wt),
            branch=current_branch,
            image=config.image,
            user=config.user,
            container_name=container_name,
            command=list(_FIXED_VERIFY_COMMAND),
            exit_code=run_out.returncode,
            passed=passed,
            timed_out=run_out.timed_out,
            duration_seconds=round(duration, 4),
            stdout=stdout,
            stderr=stderr,
            stdout_truncated=run_out.stdout_truncated,
            stderr_truncated=run_out.stderr_truncated,
            max_output_bytes=config.max_output_bytes,
            message=message,
        )
