"""Sandboxed Docker verification for isolated task worktrees (Milestone 2, Slices 4-5).

Runs fixed allowlisted verification checks (``pytest``, ``ruff check``,
``ruff format --check``) inside an already-built, explicitly identified Docker image
with only the task worktree mounted read-only.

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
from types import MappingProxyType
from typing import BinaryIO, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from kerno.errors import WorkspaceError
from kerno.models import (
    MAX_VERIFICATION_MESSAGE_BYTES,
    MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES,
    MAX_VERIFICATION_SUMMARY_BYTES,
    VerificationCheck,
    VerificationCheckEvidence,
    VerificationResultPayload,
    validate_verification_payload_limits,
)
from kerno.security import redact_text
from kerno.workspace import WORKTREE_IGNORED_POLICY, GitWorktreeManager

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

DEFAULT_VERIFY_CHECKS: tuple[VerificationCheck, ...] = (
    VerificationCheck.PYTEST,
    VerificationCheck.RUFF_CHECK,
    VerificationCheck.RUFF_FORMAT_CHECK,
)
VerificationCheckStatus = Literal["passed", "failed", "timed_out", "skipped"]

_FIXED_VERIFY_ENTRYPOINT = "python"
_FIXED_CHECK_ARGS: MappingProxyType[VerificationCheck, tuple[str, ...]] = MappingProxyType(
    {
        VerificationCheck.PYTEST: ("-m", "pytest", "-p", "no:cacheprovider"),
        VerificationCheck.RUFF_CHECK: ("-m", "ruff", "check", "--no-cache", "."),
        VerificationCheck.RUFF_FORMAT_CHECK: (
            "-m",
            "ruff",
            "format",
            "--check",
            "--no-cache",
            ".",
        ),
    }
)
_FIXED_VERIFY_ARGS: tuple[str, ...] = _FIXED_CHECK_ARGS[VerificationCheck.PYTEST]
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


class VerificationSuiteConfig(WorkspaceVerifyConfig):
    """Configuration for executing one or more allowlisted verification checks in Docker."""

    checks: tuple[VerificationCheck, ...] = DEFAULT_VERIFY_CHECKS
    fail_fast: bool = False

    @field_validator("checks")
    @classmethod
    def _check_checks(cls, value: tuple[VerificationCheck, ...]) -> tuple[VerificationCheck, ...]:
        if not value:
            raise ValueError("At least one verification check must be specified.")
        return tuple(dict.fromkeys(value))


def _truncate_utf8_bytes(text: str, max_bytes: int) -> tuple[str, bool]:
    """Redact secrets and trim ``text`` to at most ``max_bytes`` UTF-8 bytes cleanly."""
    encoded = redact_text(text).encode("utf-8")
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8"), False
    if max_bytes <= 0:
        return "", True
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _validate_check_status_consistency(
    *,
    command: list[str],
    status: VerificationCheckStatus,
    exit_code: int | None,
    passed: bool,
    timed_out: bool,
) -> None:
    if not command or any(not isinstance(arg, str) or not arg for arg in command):
        raise ValueError("command must be a non-empty list of non-empty strings.")
    if status == "passed":
        if not passed or exit_code != 0 or timed_out:
            raise ValueError("status='passed' requires passed=True, exit_code=0, timed_out=False.")
    elif status == "timed_out":
        if not timed_out or exit_code is not None or passed:
            raise ValueError(
                "status='timed_out' requires timed_out=True, exit_code=None, passed=False."
            )
    elif status == "skipped":
        if exit_code is not None or passed or timed_out:
            raise ValueError(
                "status='skipped' requires exit_code=None, passed=False, timed_out=False."
            )
    elif passed or timed_out or exit_code == 0:
        raise ValueError("status='failed' requires passed=False, timed_out=False, exit_code != 0.")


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


class VerificationCheckResult(BaseModel):
    """Runtime result of a single fixed verification check executed inside Docker."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    check: VerificationCheck
    container_name: str | None = None
    command: list[str]
    status: VerificationCheckStatus
    exit_code: int | None
    passed: bool
    timed_out: bool
    duration_seconds: float = Field(ge=0.0)
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    max_output_bytes: int = Field(gt=0)
    message: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_consistency(self) -> VerificationCheckResult:
        _validate_check_status_consistency(
            command=self.command,
            status=self.status,
            exit_code=self.exit_code,
            passed=self.passed,
            timed_out=self.timed_out,
        )
        return self


class VerificationSuiteResult(BaseModel):
    """Aggregate runtime result of executing a suite of fixed checks inside Docker."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    repo_root: str = Field(min_length=1)
    worktree_path: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    head_commit: str | None = None
    worktree_fingerprint: str | None = None
    worktree_ignored_policy: Literal["included"] | None = None
    image: str = Field(min_length=1)
    user: str = Field(min_length=3)
    passed: bool
    timed_out: bool
    fail_fast: bool
    duration_seconds: float = Field(ge=0.0)
    checks: list[VerificationCheckResult] = Field(min_length=1)
    checks_passed: int = Field(ge=0)
    checks_failed: int = Field(ge=0)
    checks_timed_out: int = Field(ge=0)
    checks_skipped: int = Field(ge=0)
    message: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_aggregates(self) -> VerificationSuiteResult:
        expected_passed = all(c.status == "passed" for c in self.checks)
        expected_timed_out = any(c.timed_out for c in self.checks)
        if self.passed != expected_passed:
            raise ValueError("passed must equal all(c.status == 'passed' for c in checks).")
        if self.timed_out != expected_timed_out:
            raise ValueError("timed_out must equal any(c.timed_out for c in checks).")
        if self.checks_passed != sum(1 for c in self.checks if c.status == "passed"):
            raise ValueError("checks_passed does not match check results.")
        if self.checks_failed != sum(1 for c in self.checks if c.status == "failed"):
            raise ValueError("checks_failed does not match check results.")
        if self.checks_timed_out != sum(1 for c in self.checks if c.status == "timed_out"):
            raise ValueError("checks_timed_out does not match check results.")
        if self.checks_skipped != sum(1 for c in self.checks if c.status == "skipped"):
            raise ValueError("checks_skipped does not match check results.")
        return self

    def to_event_payload(self, *, verification_id: str | None = None) -> VerificationResultPayload:
        """Convert runtime output into a bounded, redacted immutable event payload."""
        vid = verification_id if verification_id is not None else f"verify-{secrets.token_hex(8)}"
        summary_text, _ = _truncate_utf8_bytes(self.message, MAX_VERIFICATION_SUMMARY_BYTES)
        if not summary_text:
            summary_text = "Verification completed."

        excerpt_limit = MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES
        while True:
            evidences: list[VerificationCheckEvidence] = []
            for check in self.checks:
                out_excerpt, out_trimmed = _truncate_utf8_bytes(check.stdout, excerpt_limit)
                err_excerpt, err_trimmed = _truncate_utf8_bytes(check.stderr, excerpt_limit)
                msg_text, _ = _truncate_utf8_bytes(check.message, MAX_VERIFICATION_MESSAGE_BYTES)
                if not msg_text:
                    msg_text = f"{check.check.value}: {check.status}."
                evidences.append(
                    VerificationCheckEvidence(
                        check=check.check,
                        command=list(check.command),
                        status=check.status,
                        exit_code=check.exit_code,
                        passed=check.passed,
                        timed_out=check.timed_out,
                        duration_seconds=check.duration_seconds,
                        stdout_excerpt=out_excerpt,
                        stderr_excerpt=err_excerpt,
                        stdout_truncated=check.stdout_truncated or out_trimmed,
                        stderr_truncated=check.stderr_truncated or err_trimmed,
                        message=msg_text,
                    )
                )
            payload = VerificationResultPayload(
                verification_id=vid,
                image=self.image,
                user=self.user,
                worktree_branch=self.branch,
                head_commit=self.head_commit,
                worktree_fingerprint=self.worktree_fingerprint,
                worktree_ignored_policy=self.worktree_ignored_policy,
                passed=self.passed,
                timed_out=self.timed_out,
                total_duration_seconds=self.duration_seconds,
                checks=evidences,
                summary=summary_text,
            )
            try:
                validate_verification_payload_limits(payload)
                return payload
            except ValueError:
                if excerpt_limit == 0:
                    raise
                excerpt_limit //= 2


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
    except BaseException:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=5.0)
        raise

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
        check: VerificationCheck = VerificationCheck.PYTEST,
    ) -> list[str]:
        mount_source = _validate_bind_source_path(resolved_wt)
        check_args = _FIXED_CHECK_ARGS[check]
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
            *check_args,
        ]

    def _execute_container_run(
        self,
        argv: list[str],
        *,
        container_name: str,
        env: dict[str, str],
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> tuple[_BoundedRunOutput, float]:
        started = time.monotonic()
        timed_out = False
        interrupted = False
        try:
            try:
                run_out = _run_bounded(
                    argv,
                    env=env,
                    timeout_seconds=timeout_seconds,
                    max_output_bytes=max_output_bytes,
                )
            except OSError as exc:
                raise WorkspaceError(f"Failed to execute docker: {redact_text(str(exc))}") from exc
            timed_out = run_out.timed_out
        except WorkspaceError:
            raise
        except BaseException:
            interrupted = True
            raise
        finally:
            if timed_out or interrupted:
                self._cleanup_container(container_name, env)
        duration = max(0.0, time.monotonic() - started)
        return run_out, duration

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
            check=VerificationCheck.PYTEST,
        )
        run_out, duration = self._execute_container_run(
            argv,
            container_name=container_name,
            env=env,
            timeout_seconds=config.timeout_seconds,
            max_output_bytes=config.max_output_bytes,
        )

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

    def verify_suite(
        self, task_id: str, config: VerificationSuiteConfig
    ) -> VerificationSuiteResult:
        """Run allowlisted verification checks sequentially inside sandboxed containers."""
        safe_id, repo_root, resolved_wt, current_branch = (
            self._worktree_manager.require_registered_worktree(
                task_id, operation="workspace verify"
            )
        )
        snapshot_before = self._worktree_manager.snapshot(safe_id)
        head_commit = snapshot_before.head_commit_sha
        _validate_bind_source_path(resolved_wt)
        env = _build_minimal_docker_env()
        self._ensure_local_image(config.image, env=env, timeout_seconds=config.timeout_seconds)

        results: list[VerificationCheckResult] = []
        failed_check_name: str | None = None
        suite_started = time.monotonic()

        for check in config.checks:
            check_cmd = [_FIXED_VERIFY_ENTRYPOINT, *_FIXED_CHECK_ARGS[check]]
            if failed_check_name is not None:
                results.append(
                    VerificationCheckResult(
                        check=check,
                        container_name=None,
                        command=check_cmd,
                        status="skipped",
                        exit_code=None,
                        passed=False,
                        timed_out=False,
                        duration_seconds=0.0,
                        stdout="",
                        stderr="",
                        stdout_truncated=False,
                        stderr_truncated=False,
                        max_output_bytes=config.max_output_bytes,
                        message=(
                            f"Skipped '{check.value}' due to fail-fast after '{failed_check_name}'."
                        ),
                    )
                )
                continue

            check_slug = check.value.replace("_", "-")
            container_name = f"kerno-verify-{safe_id}-{check_slug}-{secrets.token_hex(6)}"
            argv = self._build_run_argv(
                config=config,
                container_name=container_name,
                resolved_wt=resolved_wt,
                check=check,
            )
            run_out, duration = self._execute_container_run(
                argv,
                container_name=container_name,
                env=env,
                timeout_seconds=config.timeout_seconds,
                max_output_bytes=config.max_output_bytes,
            )

            stdout = _format_output(run_out.stdout)
            stderr = _format_output(run_out.stderr)
            status: VerificationCheckStatus
            if run_out.timed_out:
                status = "timed_out"
                passed = False
                message = (
                    f"Containerized {check.value} timed out after {config.timeout_seconds}s "
                    "(container cleanup requested)."
                )
            elif run_out.returncode == 0:
                status = "passed"
                passed = True
                message = f"Containerized {check.value} passed (exit code 0)."
            else:
                status = "failed"
                passed = False
                message = f"Containerized {check.value} failed (exit code {run_out.returncode})."

            results.append(
                VerificationCheckResult(
                    check=check,
                    container_name=container_name,
                    command=check_cmd,
                    status=status,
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
            )
            if not passed and config.fail_fast:
                failed_check_name = check.value

        total_duration = max(0.0, time.monotonic() - suite_started)
        checks_passed = sum(1 for c in results if c.status == "passed")
        checks_failed = sum(1 for c in results if c.status == "failed")
        checks_timed_out = sum(1 for c in results if c.status == "timed_out")
        checks_skipped = sum(1 for c in results if c.status == "skipped")
        overall_passed = all(c.status == "passed" for c in results)
        overall_timed_out = any(c.timed_out for c in results)

        if overall_passed:
            summary = f"Verification passed ({checks_passed}/{len(results)} checks passed)."
        else:
            summary = (
                f"Verification failed ({checks_passed} passed, {checks_failed} failed, "
                f"{checks_timed_out} timed out, {checks_skipped} skipped)."
            )

        snapshot_after = self._worktree_manager.snapshot(safe_id)
        if (
            snapshot_after.branch != snapshot_before.branch
            or snapshot_after.head_commit_sha != snapshot_before.head_commit_sha
            or snapshot_after.fingerprint != snapshot_before.fingerprint
            or snapshot_after.ignored_policy != snapshot_before.ignored_policy
        ):
            raise WorkspaceError(
                f"Task worktree for '{safe_id}' changed while verification was running; "
                "refusing to return verification result."
            )

        return VerificationSuiteResult(
            task_id=safe_id,
            repo_root=str(repo_root),
            worktree_path=str(resolved_wt),
            branch=current_branch,
            head_commit=head_commit,
            worktree_fingerprint=snapshot_before.fingerprint,
            worktree_ignored_policy=WORKTREE_IGNORED_POLICY,
            image=config.image,
            user=config.user,
            passed=overall_passed,
            timed_out=overall_timed_out,
            fail_fast=config.fail_fast,
            duration_seconds=round(total_duration, 4),
            checks=results,
            checks_passed=checks_passed,
            checks_failed=checks_failed,
            checks_timed_out=checks_timed_out,
            checks_skipped=checks_skipped,
            message=summary,
        )
