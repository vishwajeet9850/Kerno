"""Isolated per-task Git worktree manager (Milestone 2, Slices 1-3).

Creates, inspects, safely removes, runs read-only ``git apply --check``, and
explicitly applies SHA-256-verified patches inside dedicated Git worktrees under
``<repo>/.kerno/worktrees/<task_id>`` on branch ``kerno/<task_id>``.

Scope boundaries:
- Uses explicit ``git`` subprocess argument lists with ``shell=False``.
- Never executes commands, flags, or paths supplied by an LLM.
- Never passes ``--unsafe-paths``, runs tests from patches, merges, pushes, or force-removes.
- Never deletes branches that existed before creation or touches the main worktree.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from kerno.errors import WorkspaceError
from kerno.models import (
    MAX_REVIEW_DIFF_BYTES,
    MAX_REVIEW_DIFF_FILE_PATH_BYTES,
    MAX_REVIEW_DIFF_FILES_COUNT,
    MAX_REVIEW_DIFF_FILES_TOTAL_BYTES,
    WorktreeDiffContext,
)
from kerno.security import redact_text

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_MANAGED_DIR_NAME = ".kerno"
_WORKTREES_SUBDIR = "worktrees"
_META_SUBDIR = "worktree-meta"
_BRANCH_PREFIX = "kerno/"
_GIT_TIMEOUT_SECONDS = 30.0
# Maximum patch size accepted by ``workspace apply-check`` and ``workspace apply`` (1 MiB).
MAX_PATCH_BYTES = 1_048_576
# Ignored-file policy for worktree verification snapshots (documented in ADR-0014):
# Docker mounts the entire worktree read-only and verification disables cache/bytecode writes,
# so ignored files are included in the snapshot hash alongside tracked and untracked files.
WORKTREE_IGNORED_POLICY: Literal["included"] = "included"
MAX_SNAPSHOT_ENTRIES = 50_000
MAX_SNAPSHOT_BYTES = 512 * 1024 * 1024
# Maximum untracked file size read whole for secret redaction before diff truncation.
MAX_UNTRACKED_REDACT_READ_BYTES = 262_144
_MIN_ENV_SECRET_LEN = 8
_MIN_SENSITIVE_BOUNDARY_LEN = 4
_MAX_ENV_SCAN_FILES = 32
_MAX_ENV_TOTAL_BYTES = 1_048_576
_ENV_IGNORED_PATHSPECS: tuple[str, ...] = (
    ":(glob,icase)**/.env",
    ":(glob,icase)**/.env.*",
    ":(glob,icase)**/.env/**",
    ":(glob,icase)**/.env.*/**",
)
_SENSITIVE_ENV_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "secret",
        "secrets",
        "password",
        "passwd",
        "passphrase",
        "passcode",
        "pass",
        "pwd",
        "token",
        "apikey",
        "credential",
        "credentials",
        "pin",
        "otp",
        "totp",
        "cvv",
        "cvc",
        "passkey",
        "auth",
        "authorization",
        "bearer",
        "cookie",
        "session",
        "salt",
        "private",
    }
)
_SENSITIVE_ENV_KEY_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "passwd",
    "passphrase",
    "passcode",
    "secret",
    "token",
    "apikey",
    "credential",
    "passkey",
    "dbpass",
)
_NON_SECRET_KEY_QUALIFIERS: frozenset[str] = frozenset(
    {
        "public",
        "sort",
        "cache",
        "primary",
        "foreign",
        "partition",
        "routing",
        "i18n",
        "translation",
        "idempotency",
    }
)
_SHORT_QUOTED_VALUE_RE = re.compile(r"""(?P<q>["'])(?P<val>[^"'\r\n]{1,3})(?P=q)""")
_SENSITIVE_ASSIGN_RE = re.compile(
    r"""(?P<prefix>(?P<q1>["']?)(?P<key>[A-Za-z_][A-Za-z0-9_.-]*)(?P=q1)\s*[:=]\s*(?P<q2>["']?))"""
    r"""(?P<val>[^"' \t\r\n,;)\]}]+)""",
)
_ENV_NON_SECRET_LITERALS: frozenset[str] = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",  # noqa: S104
        "development",
        "production",
        "staging",
        "disabled",
        "enabled",
        "postgresql",
        "postgres",
        "sqlite",
        "mysql",
        "redis",
        "mongodb",
        "warning",
        "default",
        "utf8mb4",
        "application/json",
        "example.com",
        "example.invalid",
    }
)
_SNAPSHOT_VERSION_HEADER = b"kerno-worktree-snapshot-v1\x00"
_IGNORED_SNAPSHOT_VERSION_HEADER = b"kerno-ignored-snapshot-v1\x00"
_READ_CHUNK_BYTES = 65_536
_FORBIDDEN_GIT_MODES: dict[str, str] = {
    "120000": "symlink",
    "160000": "submodule",
}


class WorkspaceInfo(BaseModel):
    """Structured snapshot describing a managed task Git worktree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    repo_root: str = Field(min_length=1)
    worktree_path: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    exists: bool
    registered: bool
    base_commit_sha: str | None = None
    head_commit_sha: str | None = None
    branch_created: bool | None = None
    clean: bool | None = None
    status_lines: list[str] = Field(default_factory=list)
    removed: bool = False
    branch_deleted: bool | None = None
    note: str | None = None


class WorktreeSnapshot(BaseModel):
    """Deterministic content-and-state snapshot of a registered task Git worktree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    repo_root: str = Field(min_length=1)
    worktree_path: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    head_commit_sha: str = Field(min_length=1)
    fingerprint: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    ignored_policy: Literal["included"] = WORKTREE_IGNORED_POLICY
    entry_count: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    ignored_entry_count: int = Field(ge=0)


class WorktreeDiff(BaseModel):
    """Read-only, bounded, redacted diff captured from a registered task worktree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    head_commit_sha: str = Field(min_length=1)
    worktree_fingerprint: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    ignored_policy: Literal["included"] = WORKTREE_IGNORED_POLICY
    diff_text: str
    diff_bytes: int = Field(ge=0)
    truncated: bool = False
    untracked_files: list[str] = Field(default_factory=list)
    untracked_truncated: bool = False

    def to_context(self) -> WorktreeDiffContext:
        """Convert into plain validated data (no host paths) for Orchestrator."""
        return WorktreeDiffContext(
            branch=self.branch,
            head_commit=self.head_commit_sha,
            worktree_fingerprint=self.worktree_fingerprint,
            worktree_ignored_policy=self.ignored_policy,
            diff_text=self.diff_text,
            truncated=self.truncated,
            untracked_files=list(self.untracked_files),
            untracked_truncated=self.untracked_truncated,
        )


class _EnvSecretRules(NamedTuple):
    """Compiled redaction rules learned from tracked, untracked, and ignored ``.env`` files."""

    literal_values: tuple[str, ...] = ()
    boundary_values: tuple[str, ...] = ()
    short_values: frozenset[str] = frozenset()
    sensitive_keys: frozenset[str] = frozenset()


_EMPTY_ENV_RULES = _EnvSecretRules()


def _is_sensitive_env_key(key: str) -> bool:
    """Return True if a ``.env`` key name indicates a secret/credential value."""
    lower = key.strip().lower()
    if not lower:
        return False
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", lower) if tok]
    if any(tok in _SENSITIVE_ENV_KEY_TOKENS for tok in tokens):
        return True
    if any(sub in lower for sub in _SENSITIVE_ENV_KEY_SUBSTRINGS):
        return True
    return tokens == ["key"] or (
        bool(tokens)
        and tokens[-1] == "key"
        and not any(tok in _NON_SECRET_KEY_QUALIFIERS for tok in tokens[:-1])
    )


def _replace_boundary_value(text: str, value: str) -> str:
    """Replace ``value`` with ``[REDACTED]`` on alphanumeric/underscore boundaries."""
    left = r"(?<![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", value[0]) else ""
    right = r"(?![A-Za-z0-9_])" if re.match(r"[A-Za-z0-9_]", value[-1]) else ""
    pattern = re.compile(f"{left}{re.escape(value)}{right}")
    return pattern.sub("[REDACTED]", text)


def _redact_with_env_values(text: str, env_rules: _EnvSecretRules = _EMPTY_ENV_RULES) -> str:
    """Redact values learned from ``.env`` / ``.env.*`` files, then pattern-redact."""
    redacted = text
    for secret in env_rules.literal_values:
        if secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    for secret in env_rules.boundary_values:
        if secret in redacted:
            redacted = _replace_boundary_value(redacted, secret)
    if env_rules.short_values:
        short_vals = env_rules.short_values
        sens_keys = env_rules.sensitive_keys

        def _replace_quoted(match: re.Match[str]) -> str:
            val = match.group("val")
            if val in short_vals:
                q = match.group("q")
                return f"{q}[REDACTED]{q}"
            return match.group(0)

        def _replace_assigned(match: re.Match[str]) -> str:
            val = match.group("val")
            if val not in short_vals:
                return match.group(0)
            key = match.group("key").lower()
            if key in sens_keys or _is_sensitive_env_key(key):
                return f"{match.group('prefix')}[REDACTED]"
            return match.group(0)

        redacted = _SHORT_QUOTED_VALUE_RE.sub(_replace_quoted, redacted)
        redacted = _SENSITIVE_ASSIGN_RE.sub(_replace_assigned, redacted)
    return redact_text(redacted)


def _trim_utf8_redacted(
    text: str,
    max_bytes: int,
    *,
    env_secrets: _EnvSecretRules = _EMPTY_ENV_RULES,
) -> tuple[str, bool]:
    """Redact secrets before trimming cleanly on a UTF-8 code-point boundary."""
    encoded = _redact_with_env_values(text, env_secrets).encode()
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8"), False
    if max_bytes <= 0:
        return "", True
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _extract_env_secret_rules(
    text: str,
    *,
    literal_values: set[str],
    boundary_values: set[str],
    short_values: set[str],
    sensitive_keys: set[str],
) -> None:
    """Populate secret redaction buckets from ``.env`` / ``.env.*`` file content."""
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        candidate_line = stripped
        if candidate_line.lower().startswith("export "):
            after_export = candidate_line[7:].lstrip()
            if "=" in after_export:
                candidate_line = after_export
        key_name = ""
        is_sensitive_key = False
        candidates: list[str] = []
        if "=" in candidate_line:
            raw_key, rhs = candidate_line.split("=", 1)
            key_name = raw_key.strip()
            is_sensitive_key = _is_sensitive_env_key(key_name)
            rhs = rhs.strip()
            if len(rhs) >= 2 and rhs[0] == rhs[-1] and rhs[0] in {'"', "'"}:
                inner = rhs[1:-1]
                candidates.append(inner)
                if rhs[0] == '"':
                    candidates.append(inner.replace('\\"', '"').replace("\\\\", "\\"))
            else:
                candidates.append(rhs)
                if " #" in rhs or "\t#" in rhs:
                    stripped_rhs = re.split(r"\s+#", rhs, maxsplit=1)[0].rstrip()
                    candidates.append(stripped_rhs)
                    if (
                        len(stripped_rhs) >= 2
                        and stripped_rhs[0] == stripped_rhs[-1]
                        and stripped_rhs[0] in {'"', "'"}
                    ):
                        inner = stripped_rhs[1:-1]
                        candidates.append(inner)
                        if stripped_rhs[0] == '"':
                            candidates.append(inner.replace('\\"', '"').replace("\\\\", "\\"))
        else:
            candidates.append(stripped)
        for raw_val in candidates:
            val = raw_val.strip()
            if not val or val == "[REDACTED]":
                continue
            if is_sensitive_key:
                sensitive_keys.add(key_name.lower())
                if len(val) >= _MIN_ENV_SECRET_LEN:
                    literal_values.add(val)
                elif len(val) >= _MIN_SENSITIVE_BOUNDARY_LEN:
                    boundary_values.add(val)
                else:
                    short_values.add(val)
            else:
                if (
                    len(val) < _MIN_ENV_SECRET_LEN
                    or val.isdigit()
                    or val.lower() in _ENV_NON_SECRET_LITERALS
                ):
                    continue
                literal_values.add(val)


def _hash_snapshot_field(hasher: hashlib._Hash, tag: bytes, data: bytes) -> None:
    """Feed a length-prefixed, domain-separated field into a SHA-256 hasher."""
    hasher.update(tag)
    hasher.update(b":")
    hasher.update(str(len(data)).encode("ascii"))
    hasher.update(b":")
    hasher.update(data)
    hasher.update(b"\n")


class PatchCheckResult(BaseModel):
    """Structured result of a read-only ``git apply --check`` operation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    repo_root: str = Field(min_length=1)
    worktree_path: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    patch_path: str = Field(min_length=1)
    patch_bytes: int = Field(ge=0)
    patch_sha256: str = Field(min_length=64, max_length=64)
    max_patch_bytes: int = Field(gt=0)
    valid: bool
    applied: bool = False
    message: str = Field(min_length=1)
    details: str | None = None


class PatchApplyResult(BaseModel):
    """Structured result of an explicit ``git apply`` inside a managed task worktree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    repo_root: str = Field(min_length=1)
    worktree_path: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    patch_path: str = Field(min_length=1)
    patch_bytes: int = Field(ge=0)
    patch_sha256: str = Field(min_length=64, max_length=64)
    expected_sha256: str = Field(min_length=64, max_length=64)
    max_patch_bytes: int = Field(gt=0)
    checked: bool
    applied: bool
    status_lines: list[str] = Field(default_factory=list)
    message: str = Field(min_length=1)
    details: str | None = None


class PatchRevertCheckResult(BaseModel):
    """Structured result of a read-only ``git apply --reverse --check`` operation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    repo_root: str = Field(min_length=1)
    worktree_path: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    patch_bytes: int = Field(ge=0)
    patch_sha256: str = Field(min_length=64, max_length=64)
    expected_sha256: str = Field(min_length=64, max_length=64)
    valid: bool
    reverted: bool = False
    message: str = Field(min_length=1)
    details: str | None = None


class PatchRevertResult(BaseModel):
    """Structured result of reversing an exact SHA-256-verified patch in a task worktree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    repo_root: str = Field(min_length=1)
    worktree_path: str = Field(min_length=1)
    branch: str = Field(min_length=1)
    base_commit_sha: str = Field(min_length=1)
    patch_bytes: int = Field(ge=0)
    patch_sha256: str = Field(min_length=64, max_length=64)
    expected_sha256: str = Field(min_length=64, max_length=64)
    reverted_worktree_fingerprint: str = Field(min_length=64, max_length=64)
    preserved_ignored_fingerprint: str = Field(min_length=64, max_length=64)
    clean: bool
    checked: bool
    reverted: bool
    status_lines: list[str] = Field(default_factory=list)
    message: str = Field(min_length=1)
    details: str | None = None


def _validate_sha256_digest(digest: str) -> str:
    """Validate and normalize a 64-character hexadecimal SHA-256 digest."""
    if not isinstance(digest, str) or not _SHA256_HEX_RE.match(digest):
        raise WorkspaceError("Expected SHA-256 digest must be exactly 64 hexadecimal characters.")
    return digest.lower()


def _parse_forbidden_modes_from_raw_diff(raw_output: bytes) -> list[str]:
    """Parse ``git diff-index --cached --raw -z --no-renames`` for forbidden modes."""
    if not raw_output:
        return []
    parts = raw_output.split(b"\x00")
    if parts and parts[-1] == b"":
        parts.pop()
    if len(parts) % 2 != 0:
        raise WorkspaceError(
            "Unexpected output from git diff-index --raw -z during patch mode inspection."
        )

    violations: list[str] = []
    for idx in range(0, len(parts), 2):
        meta = parts[idx].decode("utf-8", errors="replace")
        path_text = parts[idx + 1].decode("utf-8", errors="replace")
        if not meta.startswith(":"):
            raise WorkspaceError(
                "Malformed metadata record from git diff-index during patch mode inspection."
            )
        fields = meta[1:].split(" ")
        if len(fields) != 5:
            raise WorkspaceError(
                "Unexpected metadata field count from git diff-index during patch mode inspection."
            )
        old_mode, new_mode, _old_oid, _new_oid, status = fields
        if status.startswith(("R", "C")):
            raise WorkspaceError("Unexpected rename/copy record from git diff-index --no-renames.")
        matched_kinds: list[str] = []
        for mode in (old_mode, new_mode):
            kind = _FORBIDDEN_GIT_MODES.get(mode)
            if kind is not None and kind not in matched_kinds:
                matched_kinds.append(kind)
        if matched_kinds:
            kind_label = "/".join(matched_kinds)
            violations.append(f"{kind_label} ({old_mode} -> {new_mode}): {path_text}")
    return violations


def _read_patch_bytes(
    patch_path: Path | str, *, max_bytes: int = MAX_PATCH_BYTES
) -> tuple[Path, bytes]:
    """Safely read a regular, non-symlink patch file up to ``max_bytes`` bytes."""
    if max_bytes <= 0:
        raise WorkspaceError("max_patch_bytes must be a positive integer.")
    if isinstance(patch_path, str):
        if not patch_path:
            raise WorkspaceError("Patch path must be a non-empty path.")
        raw_path = Path(patch_path)
    else:
        raw_path = patch_path
        if not str(raw_path):
            raise WorkspaceError("Patch path must be a non-empty path.")

    if raw_path.is_symlink():
        raise WorkspaceError(f"Refusing symlinked patch path: '{redact_text(str(raw_path))}'.")

    try:
        lstat_info = os.lstat(raw_path)
    except OSError as exc:
        raise WorkspaceError(
            f"Patch path could not be accessed '{redact_text(str(raw_path))}': "
            f"{redact_text(str(exc))}"
        ) from exc

    if stat.S_ISLNK(lstat_info.st_mode):
        raise WorkspaceError(f"Refusing symlinked patch path: '{redact_text(str(raw_path))}'.")
    if not stat.S_ISREG(lstat_info.st_mode):
        raise WorkspaceError(f"Patch path is not a regular file: '{redact_text(str(raw_path))}'.")
    if lstat_info.st_size > max_bytes:
        raise WorkspaceError(
            f"Patch file exceeds maximum size of {max_bytes} bytes "
            f"(got {lstat_info.st_size} bytes)."
        )

    flags = os.O_RDONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(raw_path, flags)
    except OSError as exc:
        raise WorkspaceError(
            f"Failed to open patch file '{redact_text(str(raw_path))}': {redact_text(str(exc))}"
        ) from exc

    try:
        fstat_info = os.fstat(fd)
        if not stat.S_ISREG(fstat_info.st_mode):
            raise WorkspaceError(
                f"Patch path is not a regular file: '{redact_text(str(raw_path))}'."
            )
        if not os.path.samestat(lstat_info, fstat_info):
            raise WorkspaceError(
                f"Patch file changed while opening: '{redact_text(str(raw_path))}'."
            )
        if fstat_info.st_size > max_bytes:
            raise WorkspaceError(
                f"Patch file exceeds maximum size of {max_bytes} bytes "
                f"(got {fstat_info.st_size} bytes)."
            )

        chunks: list[bytes] = []
        total = 0
        while True:
            remaining = (max_bytes + 1) - total
            chunk = os.read(fd, min(_READ_CHUNK_BYTES, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise WorkspaceError(f"Patch file exceeds maximum size of {max_bytes} bytes.")
    finally:
        os.close(fd)

    return raw_path.resolve(strict=False), b"".join(chunks)


def validate_task_id(task_id: str) -> str:
    """Validate a task ID before using it in filesystem paths or Git branch names."""
    if not isinstance(task_id, str) or not task_id:
        raise WorkspaceError("Task ID must be a non-empty string.")
    if "/" in task_id or "\\" in task_id or ".." in task_id or "." in task_id:
        raise WorkspaceError(
            f"Invalid task ID '{redact_text(task_id)}': path separators and dots are forbidden."
        )
    if task_id.lower() in _RESERVED_NAMES:
        raise WorkspaceError(f"Invalid task ID '{redact_text(task_id)}': reserved device name.")
    if not _TASK_ID_RE.match(task_id):
        raise WorkspaceError(
            f"Invalid task ID '{redact_text(task_id)}': "
            "must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$."
        )
    return task_id


def _is_forbidden_component(name: str) -> bool:
    lower = name.lower()
    return lower in {".git", ".env"} or lower.startswith(".env.")


def _is_env_relpath(rel_posix: str) -> bool:
    """Return True if any path segment is ``.env`` or ``.env.*`` (case-insensitive)."""
    parts = rel_posix.replace("\\", "/").split("/")
    return any(part.lower() == ".env" or part.lower().startswith(".env.") for part in parts)


def _is_sensitive_or_unsafe_relpath(rel_posix: str) -> bool:
    """Return True if a Git-relative path contains empty, dot, or forbidden segments."""
    parts = rel_posix.replace("\\", "/").split("/")
    return any(part in {"", ".", ".."} or _is_forbidden_component(part) for part in parts)


def _assert_no_symlink_components(base: Path, target: Path) -> None:
    """Reject symlinks along every relative segment from ``base`` to ``target``."""
    try:
        rel = target.relative_to(base)
    except ValueError as exc:
        raise WorkspaceError("Managed path escaped the repository root.") from exc
    current = base
    for part in rel.parts:
        if part in {".", ".."} or _is_forbidden_component(part):
            raise WorkspaceError(f"Forbidden path component '{part}' in managed workspace path.")
        current = current / part
        if current.is_symlink():
            raise WorkspaceError(f"Refusing symlink inside managed workspace path: '{current}'.")


def _assert_within_root(root: Path, candidate: Path, *, label: str) -> Path:
    """Ensure ``candidate`` resolves strictly inside ``root`` and avoids ``.git`` / ``.env``."""
    resolved_root = root.resolve(strict=False)
    resolved_candidate = candidate.resolve(strict=False)
    if resolved_candidate == resolved_root or not resolved_candidate.is_relative_to(resolved_root):
        raise WorkspaceError(f"{label} resolved outside the managed root.")
    rel = resolved_candidate.relative_to(resolved_root)
    for part in rel.parts:
        if part in {".", ".."} or _is_forbidden_component(part):
            raise WorkspaceError(f"Forbidden path component '{part}' in {label}.")
    return resolved_candidate


class GitWorktreeManager:
    """Manages isolated per-task Git worktrees under ``.kerno/worktrees/``."""

    def __init__(self, repo_path: Path | str, *, git_timeout_seconds: float = _GIT_TIMEOUT_SECONDS):
        self._input_repo_path = Path(repo_path)
        self._git_timeout_seconds = git_timeout_seconds
        git_exe = shutil.which("git")
        if git_exe is None:
            raise WorkspaceError("Git executable was not found on PATH.")
        self._git_exe: str = git_exe

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path,
        allow_failure: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        try:
            proc = subprocess.run(  # noqa: S603
                [self._git_exe, *args],
                cwd=str(cwd),
                shell=False,
                capture_output=True,
                text=True,
                timeout=self._git_timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceError(
                f"Git command timed out after {self._git_timeout_seconds}s: git {args[0]}"
            ) from exc
        except OSError as exc:
            raise WorkspaceError(f"Failed to execute git: {redact_text(str(exc))}") from exc

        if proc.returncode != 0 and not allow_failure:
            detail = redact_text((proc.stderr or proc.stdout).strip())
            raise WorkspaceError(
                f"Git command failed (exit {proc.returncode}): {detail or 'unknown error'}"
            )
        return proc

    def _run_git_bytes(
        self,
        args: list[str],
        *,
        cwd: Path,
        input_bytes: bytes,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(  # noqa: S603
                [self._git_exe, *args],
                cwd=str(cwd),
                input=input_bytes,
                env=env,
                shell=False,
                capture_output=True,
                timeout=self._git_timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceError(
                f"Git command timed out after {self._git_timeout_seconds}s: git {args[0]}"
            ) from exc
        except OSError as exc:
            raise WorkspaceError(f"Failed to execute git: {redact_text(str(exc))}") from exc

    def _resolve_repo_root(self) -> tuple[Path, Path]:
        """Return ``(repo_root, main_worktree_root)`` after validating the repository."""
        if not self._input_repo_path.exists():
            raise WorkspaceError(f"Repository path does not exist: '{self._input_repo_path}'.")
        if not self._input_repo_path.is_dir():
            raise WorkspaceError(f"Repository path is not a directory: '{self._input_repo_path}'.")
        # Reject repository paths targeting .git or .env directories directly.
        for part in self._input_repo_path.parts:
            if _is_forbidden_component(part):
                raise WorkspaceError(f"Forbidden repository path component '{part}'.")

        top = self._run_git(
            ["rev-parse", "--show-toplevel"],
            cwd=self._input_repo_path,
        ).stdout.strip()
        repo_root = Path(top).resolve(strict=True)
        worktrees = self._list_worktree_paths(repo_root)
        if not worktrees:
            raise WorkspaceError("Could not determine the repository's main worktree.")
        main_worktree = worktrees[0]
        if repo_root != main_worktree:
            raise WorkspaceError(
                "Worktree operations must target the repository's main worktree, "
                f"not a linked worktree ('{repo_root}')."
            )
        return repo_root, main_worktree

    def _managed_paths(self, repo_root: Path, task_id: str) -> tuple[Path, Path, Path, Path]:
        """Return validated ``(worktrees_root, worktree_path, meta_root, meta_path)``."""
        managed_dir = repo_root / _MANAGED_DIR_NAME
        worktrees_root = managed_dir / _WORKTREES_SUBDIR
        meta_root = managed_dir / _META_SUBDIR
        worktree_path = worktrees_root / task_id
        meta_path = meta_root / f"{task_id}.json"

        _assert_no_symlink_components(repo_root, worktree_path)
        _assert_no_symlink_components(repo_root, meta_path)
        _assert_within_root(repo_root, worktrees_root, label="worktrees root")
        _assert_within_root(worktrees_root, worktree_path, label="worktree path")
        _assert_within_root(repo_root, meta_root, label="worktree metadata root")
        _assert_within_root(meta_root, meta_path, label="worktree metadata file")
        return worktrees_root, worktree_path, meta_root, meta_path

    def _list_worktree_paths(self, repo_root: Path) -> list[Path]:
        proc = self._run_git(["worktree", "list", "--porcelain"], cwd=repo_root)
        paths: list[Path] = []
        for line in proc.stdout.splitlines():
            if line.startswith("worktree "):
                raw = line[len("worktree ") :].strip()
                paths.append(Path(raw).resolve(strict=False))
        return paths

    def _branch_exists(self, repo_root: Path, branch: str) -> bool:
        proc = self._run_git(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=repo_root,
            allow_failure=True,
        )
        return proc.returncode == 0

    def _status_lines(self, path: Path, *, include_ignored: bool = False) -> list[str]:
        args = ["status", "--porcelain=v1", "--untracked-files=all"]
        if include_ignored:
            args.append("--ignored=matching")
        proc = self._run_git(args, cwd=path)
        return [line for line in proc.stdout.splitlines() if line]

    def _is_git_ignored(self, repo_root: Path, candidate: Path) -> bool:
        """Return True iff Git ignores ``candidate`` (checked without modifying the repo)."""
        rel = candidate.relative_to(repo_root).as_posix()
        proc = self._run_git(
            ["check-ignore", "-q", "--", rel],
            cwd=repo_root,
            allow_failure=True,
        )
        if proc.returncode == 0:
            return True
        if proc.returncode == 1:
            return False
        detail = redact_text((proc.stderr or proc.stdout).strip())
        raise WorkspaceError(
            f"Git check-ignore failed (exit {proc.returncode}) for '{rel}': "
            f"{detail or 'unknown error'}"
        )

    def _read_metadata(self, meta_path: Path) -> dict[str, Any] | None:
        if not meta_path.exists():
            return None
        try:
            parsed = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise WorkspaceError(
                f"Failed to read workspace metadata '{meta_path}': {redact_text(str(exc))}"
            ) from exc
        if not isinstance(parsed, dict):
            raise WorkspaceError(f"Malformed workspace metadata '{meta_path}': expected object.")
        return parsed

    def _write_metadata(self, meta_path: Path, payload: dict[str, Any]) -> None:
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with meta_path.open("x", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, indent=2, sort_keys=True))
        except FileExistsError as exc:
            raise WorkspaceError(
                f"Workspace metadata already exists: '{meta_path}'; refusing to overwrite it."
            ) from exc

    def create(self, task_id: str) -> WorkspaceInfo:
        """Create a clean isolated worktree and branch ``kerno/<task_id>`` from HEAD."""
        safe_id = validate_task_id(task_id)
        repo_root, _main_wt = self._resolve_repo_root()
        worktrees_root, worktree_path, meta_root, meta_path = self._managed_paths(
            repo_root, safe_id
        )
        branch = f"{_BRANCH_PREFIX}{safe_id}"

        dirty_lines = self._status_lines(repo_root)
        if dirty_lines:
            raise WorkspaceError(
                "Source repository working tree is not clean; refusing to create worktree."
            )

        if not self._is_git_ignored(repo_root, worktree_path):
            raise WorkspaceError(
                f"Managed worktree path '{worktree_path.relative_to(repo_root).as_posix()}' "
                "is not ignored by Git (add '.kerno/' to .gitignore)."
            )
        if not self._is_git_ignored(repo_root, meta_path):
            raise WorkspaceError(
                f"Managed metadata path '{meta_path.relative_to(repo_root).as_posix()}' "
                "is not ignored by Git (add '.kerno/' to .gitignore)."
            )

        base_sha = self._run_git(["rev-parse", "--verify", "HEAD"], cwd=repo_root).stdout.strip()
        if not base_sha:
            raise WorkspaceError("Could not resolve repository HEAD commit SHA.")

        if worktree_path.exists():
            raise WorkspaceError(f"Worktree path already exists: '{worktree_path}'.")
        if meta_path.exists():
            raise WorkspaceError(
                f"Workspace metadata already exists: '{meta_path}'; refusing to overwrite it."
            )
        if self._branch_exists(repo_root, branch):
            raise WorkspaceError(
                f"Branch '{branch}' already exists; refusing to reuse or overwrite it."
            )

        worktrees_root.mkdir(parents=True, exist_ok=True)
        meta_root.mkdir(parents=True, exist_ok=True)
        self._assert_paths_after_mkdir(repo_root, worktrees_root, worktree_path, meta_root)

        self._run_git(
            ["worktree", "add", "-b", branch, "--", str(worktree_path), base_sha],
            cwd=repo_root,
        )
        metadata: dict[str, Any] = {
            "task_id": safe_id,
            "branch": branch,
            "base_commit_sha": base_sha,
            "worktree_path": str(worktree_path.resolve(strict=False)),
            "branch_created": True,
            "created_at": datetime.now(UTC).isoformat(),
        }
        self._write_metadata(meta_path, metadata)

        wt_lines = self._status_lines(worktree_path)
        return WorkspaceInfo(
            task_id=safe_id,
            repo_root=str(repo_root),
            worktree_path=str(worktree_path.resolve(strict=False)),
            branch=branch,
            exists=True,
            registered=True,
            base_commit_sha=base_sha,
            head_commit_sha=base_sha,
            branch_created=True,
            clean=len(wt_lines) == 0,
            status_lines=wt_lines,
        )

    def _assert_paths_after_mkdir(
        self,
        repo_root: Path,
        worktrees_root: Path,
        worktree_path: Path,
        meta_root: Path,
    ) -> None:
        _assert_no_symlink_components(repo_root, worktree_path)
        _assert_within_root(repo_root, worktrees_root, label="worktrees root")
        _assert_within_root(worktrees_root, worktree_path, label="worktree path")
        _assert_within_root(repo_root, meta_root, label="worktree metadata root")

    def status(self, task_id: str) -> WorkspaceInfo:
        """Inspect a managed task worktree without modifying repository state."""
        safe_id = validate_task_id(task_id)
        repo_root, _main_wt = self._resolve_repo_root()
        worktrees_root, worktree_path, _meta_root, meta_path = self._managed_paths(
            repo_root, safe_id
        )
        resolved_wt = _assert_within_root(worktrees_root, worktree_path, label="worktree path")
        registered_paths = self._list_worktree_paths(repo_root)
        is_registered = resolved_wt in registered_paths
        exists = worktree_path.exists()
        meta = self._read_metadata(meta_path)
        expected_branch = f"{_BRANCH_PREFIX}{safe_id}"

        base_sha = meta.get("base_commit_sha") if isinstance(meta, dict) else None
        branch_created = meta.get("branch_created") if isinstance(meta, dict) else None
        if not isinstance(base_sha, str):
            base_sha = None
        if not isinstance(branch_created, bool):
            branch_created = None

        if not exists or not is_registered:
            return WorkspaceInfo(
                task_id=safe_id,
                repo_root=str(repo_root),
                worktree_path=str(resolved_wt),
                branch=expected_branch,
                exists=exists,
                registered=is_registered,
                base_commit_sha=base_sha,
                head_commit_sha=None,
                branch_created=branch_created,
                clean=None,
                status_lines=[],
            )

        current_branch = self._run_git(
            ["rev-parse", "--abbrev-ref", "HEAD"], cwd=resolved_wt
        ).stdout.strip()
        head_sha = self._run_git(["rev-parse", "HEAD"], cwd=resolved_wt).stdout.strip()
        wt_lines = self._status_lines(resolved_wt)
        return WorkspaceInfo(
            task_id=safe_id,
            repo_root=str(repo_root),
            worktree_path=str(resolved_wt),
            branch=current_branch,
            exists=True,
            registered=True,
            base_commit_sha=base_sha,
            head_commit_sha=head_sha,
            branch_created=branch_created,
            clean=len(wt_lines) == 0,
            status_lines=wt_lines,
        )

    def _hash_regular_file(
        self,
        path: Path,
        lstat_info: os.stat_result,
        *,
        remaining_bytes: int,
    ) -> tuple[int, str]:
        """Stream-hash a regular non-symlink file while enforcing ``remaining_bytes``."""
        if lstat_info.st_size > remaining_bytes:
            raise WorkspaceError(
                f"Worktree snapshot exceeded maximum size of {MAX_SNAPSHOT_BYTES} bytes."
            )
        flags = os.O_RDONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise WorkspaceError(
                f"Failed to read worktree file '{redact_text(str(path))}': {redact_text(str(exc))}"
            ) from exc

        file_hasher = hashlib.sha256()
        total_read = 0
        try:
            fstat_info = os.fstat(fd)
            if not stat.S_ISREG(fstat_info.st_mode):
                raise WorkspaceError(
                    f"Worktree entry is no longer a regular file: '{redact_text(str(path))}'."
                )
            if not os.path.samestat(lstat_info, fstat_info):
                raise WorkspaceError(
                    f"Worktree file changed while snapshotting: '{redact_text(str(path))}'."
                )
            if fstat_info.st_size > remaining_bytes:
                raise WorkspaceError(
                    f"Worktree snapshot exceeded maximum size of {MAX_SNAPSHOT_BYTES} bytes."
                )
            while True:
                chunk = os.read(fd, _READ_CHUNK_BYTES)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > remaining_bytes:
                    raise WorkspaceError(
                        f"Worktree snapshot exceeded maximum size of {MAX_SNAPSHOT_BYTES} bytes."
                    )
                file_hasher.update(chunk)
            if total_read != fstat_info.st_size:
                raise WorkspaceError(
                    f"Worktree file size changed while snapshotting: '{redact_text(str(path))}'."
                )
        finally:
            os.close(fd)
        return total_read, file_hasher.hexdigest()

    def _collect_snapshot_entries(
        self,
        resolved_wt: Path,
    ) -> list[tuple[bytes, str, Path, os.stat_result]]:
        """Collect all non-root-``.git`` entries recursively without following symlinks."""
        collected: list[tuple[bytes, str, Path, os.stat_result]] = []
        pending_dirs: list[tuple[Path, tuple[str, ...]]] = [(resolved_wt, ())]
        while pending_dirs:
            current_dir, rel_parts = pending_dirs.pop()
            try:
                with os.scandir(current_dir) as it:
                    for entry in it:
                        child_parts = (*rel_parts, entry.name)
                        # Skip only the worktree-root .git gitdir pointer file;
                        # nested .git entries are part of the mounted workspace tree.
                        if child_parts == (".git",):
                            continue
                        if len(collected) >= MAX_SNAPSHOT_ENTRIES:
                            raise WorkspaceError(
                                "Worktree snapshot exceeded maximum entry count of "
                                f"{MAX_SNAPSHOT_ENTRIES}."
                            )
                        child_path = Path(entry.path)
                        try:
                            st = os.lstat(child_path)
                        except OSError as exc:
                            raise WorkspaceError(
                                f"Failed to stat worktree entry '{redact_text(entry.path)}': "
                                f"{redact_text(str(exc))}"
                            ) from exc
                        rel_posix = "/".join(child_parts)
                        rel_bytes = rel_posix.encode("utf-8", errors="surrogateescape")
                        collected.append((rel_bytes, rel_posix, child_path, st))
                        if stat.S_ISDIR(st.st_mode):
                            pending_dirs.append((child_path, child_parts))
            except OSError as exc:
                raise WorkspaceError(
                    f"Failed to scan worktree directory '{redact_text(str(current_dir))}': "
                    f"{redact_text(str(exc))}"
                ) from exc
        collected.sort(key=lambda item: item[0])
        return collected

    def snapshot(self, task_id: str) -> WorktreeSnapshot:
        """Compute a deterministic SHA-256 snapshot of the task worktree (read-only).

        Covers branch, ``HEAD``, read-only ``git status --porcelain=v2 -z``
        (including staged/unstaged/index-mode/untracked/ignored status records),
        and every non-root-``.git`` filesystem entry — tracked, untracked, and
        **ignored** files alike (``ignored_policy="included"``) — without following
        symlinks. Fails closed on special files, symlinked root ``.git``, detached
        ``HEAD``, or entries/bytes exceeding configured safety limits.
        """
        safe_id, repo_root, resolved_wt, current_branch = self.require_registered_worktree(
            task_id, operation="workspace snapshot"
        )
        if not current_branch or current_branch == "HEAD":
            raise WorkspaceError(
                f"Task worktree for '{safe_id}' must be on a named branch (not detached HEAD)."
            )
        root_git_entry = resolved_wt / ".git"
        if root_git_entry.is_symlink():
            raise WorkspaceError(f"Refusing symlinked .git entry in worktree '{resolved_wt}'.")

        head_sha = self._run_git(
            ["--no-optional-locks", "rev-parse", "--verify", "HEAD"],
            cwd=resolved_wt,
        ).stdout.strip()
        if not head_sha:
            raise WorkspaceError(f"Could not resolve HEAD commit for worktree '{resolved_wt}'.")

        status_proc = self._run_git_bytes(
            [
                "--no-optional-locks",
                "status",
                "--porcelain=v2",
                "-z",
                "--untracked-files=all",
                "--ignored=matching",
            ],
            cwd=resolved_wt,
            input_bytes=b"",
        )
        if status_proc.returncode != 0:
            detail = redact_text(
                (status_proc.stderr or status_proc.stdout).decode("utf-8", errors="replace").strip()
            )
            raise WorkspaceError(
                f"Git status failed during worktree snapshot (exit {status_proc.returncode}): "
                f"{detail or 'unknown error'}"
            )
        ignored_entry_count = sum(
            1 for rec in status_proc.stdout.split(b"\x00") if rec.startswith(b"! ")
        )

        entries = self._collect_snapshot_entries(resolved_wt)
        hasher = hashlib.sha256()
        hasher.update(_SNAPSHOT_VERSION_HEADER)
        _hash_snapshot_field(hasher, b"branch", current_branch.encode("utf-8"))
        _hash_snapshot_field(hasher, b"head", head_sha.encode("utf-8"))
        _hash_snapshot_field(hasher, b"ignored_policy", WORKTREE_IGNORED_POLICY.encode("ascii"))
        _hash_snapshot_field(hasher, b"git_status_v2_z", status_proc.stdout)

        total_bytes = 0
        for rel_bytes, rel_posix, entry_path, st in entries:
            if stat.S_ISLNK(st.st_mode):
                try:
                    target = os.fsencode(os.readlink(entry_path))
                except OSError as exc:
                    raise WorkspaceError(
                        f"Failed to read symlink '{redact_text(rel_posix)}': "
                        f"{redact_text(str(exc))}"
                    ) from exc
                _hash_snapshot_field(hasher, b"symlink", rel_bytes)
                _hash_snapshot_field(hasher, b"target", target)
            elif stat.S_ISDIR(st.st_mode):
                _hash_snapshot_field(hasher, b"dir", rel_bytes)
            elif stat.S_ISREG(st.st_mode):
                file_bytes, file_sha = self._hash_regular_file(
                    entry_path,
                    st,
                    remaining_bytes=MAX_SNAPSHOT_BYTES - total_bytes,
                )
                total_bytes += file_bytes
                mode_tag = (
                    b"win"
                    if os.name == "nt"
                    else (b"exec" if (stat.S_IMODE(st.st_mode) & 0o111) else b"noexec")
                )
                _hash_snapshot_field(hasher, b"file", rel_bytes)
                _hash_snapshot_field(hasher, b"mode", mode_tag)
                _hash_snapshot_field(hasher, b"size", str(file_bytes).encode("ascii"))
                _hash_snapshot_field(hasher, b"sha256", file_sha.encode("ascii"))
            else:
                raise WorkspaceError(
                    f"Unsupported special file in worktree '{redact_text(rel_posix)}'; "
                    "refusing snapshot."
                )

        return WorktreeSnapshot(
            task_id=safe_id,
            repo_root=str(repo_root),
            worktree_path=str(resolved_wt),
            branch=current_branch,
            head_commit_sha=head_sha,
            fingerprint=hasher.hexdigest(),
            ignored_policy=WORKTREE_IGNORED_POLICY,
            entry_count=len(entries),
            total_bytes=total_bytes,
            ignored_entry_count=ignored_entry_count,
        )

    def _hash_entry_list(
        self,
        hasher: hashlib._Hash,
        entries: list[tuple[bytes, str, Path, os.stat_result]],
    ) -> int:
        total_bytes = 0
        for rel_bytes, rel_posix, entry_path, st in entries:
            if stat.S_ISLNK(st.st_mode):
                try:
                    target = os.fsencode(os.readlink(entry_path))
                except OSError as exc:
                    raise WorkspaceError(
                        f"Failed to read symlink '{redact_text(rel_posix)}': "
                        f"{redact_text(str(exc))}"
                    ) from exc
                _hash_snapshot_field(hasher, b"symlink", rel_bytes)
                _hash_snapshot_field(hasher, b"target", target)
            elif stat.S_ISDIR(st.st_mode):
                _hash_snapshot_field(hasher, b"dir", rel_bytes)
            elif stat.S_ISREG(st.st_mode):
                file_bytes, file_sha = self._hash_regular_file(
                    entry_path,
                    st,
                    remaining_bytes=MAX_SNAPSHOT_BYTES - total_bytes,
                )
                total_bytes += file_bytes
                mode_tag = (
                    b"win"
                    if os.name == "nt"
                    else (b"exec" if (stat.S_IMODE(st.st_mode) & 0o111) else b"noexec")
                )
                _hash_snapshot_field(hasher, b"file", rel_bytes)
                _hash_snapshot_field(hasher, b"mode", mode_tag)
                _hash_snapshot_field(hasher, b"size", str(file_bytes).encode("ascii"))
                _hash_snapshot_field(hasher, b"sha256", file_sha.encode("ascii"))
            else:
                raise WorkspaceError(
                    f"Unsupported special file in worktree '{redact_text(rel_posix)}'; "
                    "refusing snapshot."
                )
        return total_bytes

    def ignored_fingerprint(
        self,
        task_id: str,
        *,
        exclude_paths: frozenset[str] = frozenset(),
    ) -> str:
        """Compute a deterministic SHA-256 hash of ignored entries (read-only).

        Excludes normalized POSIX paths in ``exclude_paths`` so callers can prove
        pre-existing ignored files untouched by a patch remain byte-for-byte intact
        across ``git apply --reverse`` and crash recovery.
        """
        _safe_id, _repo_root, resolved_wt, _branch = self.require_registered_worktree(
            task_id, operation="workspace ignored snapshot"
        )
        root_git_entry = resolved_wt / ".git"
        if root_git_entry.is_symlink():
            raise WorkspaceError(f"Refusing symlinked .git entry in worktree '{resolved_wt}'.")

        status_proc = self._run_git_bytes(
            [
                "--no-optional-locks",
                "status",
                "--porcelain=v2",
                "-z",
                "--untracked-files=all",
                "--ignored=matching",
            ],
            cwd=resolved_wt,
            input_bytes=b"",
        )
        if status_proc.returncode != 0:
            detail = redact_text(
                (status_proc.stderr or status_proc.stdout).decode("utf-8", errors="replace").strip()
            )
            raise WorkspaceError(
                f"Git status failed during ignored snapshot (exit {status_proc.returncode}): "
                f"{detail or 'unknown error'}"
            )

        collected_by_key: dict[bytes, tuple[bytes, str, Path, os.stat_result]] = {}

        def _add_path(rel_posix: str) -> None:
            normalized = rel_posix.rstrip("/")
            if not normalized or normalized == ".git":
                return
            parts = tuple(normalized.split("/"))
            if parts[0] == ".git" or any(part in {"", ".", ".."} for part in parts):
                return
            target_path = resolved_wt.joinpath(*parts)
            try:
                st = os.lstat(target_path)
            except FileNotFoundError:
                return
            except OSError as exc:
                raise WorkspaceError(
                    f"Failed to stat ignored entry '{redact_text(normalized)}': "
                    f"{redact_text(str(exc))}"
                ) from exc

            if normalized not in exclude_paths:
                key = normalized.encode("utf-8", errors="surrogateescape")
                if key not in collected_by_key:
                    if len(collected_by_key) >= MAX_SNAPSHOT_ENTRIES:
                        raise WorkspaceError(
                            "Ignored snapshot exceeded maximum entry count of "
                            f"{MAX_SNAPSHOT_ENTRIES}."
                        )
                    collected_by_key[key] = (key, normalized, target_path, st)

            if stat.S_ISDIR(st.st_mode):
                pending_dirs: list[tuple[Path, tuple[str, ...]]] = [(target_path, parts)]
                while pending_dirs:
                    cur_dir, cur_parts = pending_dirs.pop()
                    try:
                        with os.scandir(cur_dir) as it:
                            for entry in it:
                                child_parts = (*cur_parts, entry.name)
                                if child_parts == (".git",):
                                    continue
                                child_rel = "/".join(child_parts)
                                child_path = Path(entry.path)
                                try:
                                    child_st = os.lstat(child_path)
                                except OSError as exc:
                                    raise WorkspaceError(
                                        f"Failed to stat ignored entry '{redact_text(entry.path)}':"
                                        f" {redact_text(str(exc))}"
                                    ) from exc
                                if child_rel not in exclude_paths:
                                    ckey = child_rel.encode("utf-8", errors="surrogateescape")
                                    if ckey not in collected_by_key:
                                        if len(collected_by_key) >= MAX_SNAPSHOT_ENTRIES:
                                            raise WorkspaceError(
                                                "Ignored snapshot exceeded maximum entry count of "
                                                f"{MAX_SNAPSHOT_ENTRIES}."
                                            )
                                        collected_by_key[ckey] = (
                                            ckey,
                                            child_rel,
                                            child_path,
                                            child_st,
                                        )
                                if stat.S_ISDIR(child_st.st_mode):
                                    pending_dirs.append((child_path, child_parts))
                    except OSError as exc:
                        raise WorkspaceError(
                            f"Failed to scan ignored directory '{redact_text(str(cur_dir))}': "
                            f"{redact_text(str(exc))}"
                        ) from exc

        for rec in status_proc.stdout.split(b"\x00"):
            if rec.startswith(b"! "):
                rel_text = rec[2:].decode("utf-8", errors="surrogateescape")
                _add_path(rel_text)

        excluded_ancestors: set[str] = set()
        for excl in exclude_paths:
            parts = excl.split("/")
            for depth in range(1, len(parts)):
                excluded_ancestors.add("/".join(parts[:depth]))

        if excluded_ancestors:
            kept_rels = {item[1] for item in collected_by_key.values()}
            drop_keys = [
                key
                for key, (_k, rel_posix, _p, st) in collected_by_key.items()
                if stat.S_ISDIR(st.st_mode)
                and rel_posix in excluded_ancestors
                and not any(other.startswith(f"{rel_posix}/") for other in kept_rels)
            ]
            for key in drop_keys:
                del collected_by_key[key]

        sorted_entries = sorted(collected_by_key.values(), key=lambda item: item[0])
        hasher = hashlib.sha256()
        hasher.update(_IGNORED_SNAPSHOT_VERSION_HEADER)
        self._hash_entry_list(hasher, sorted_entries)
        return hasher.hexdigest()

    def remove(self, task_id: str) -> WorkspaceInfo:
        """Safely remove a clean managed worktree (never force-removes or touches main)."""
        safe_id = validate_task_id(task_id)
        repo_root, main_wt = self._resolve_repo_root()
        worktrees_root, worktree_path, _meta_root, meta_path = self._managed_paths(
            repo_root, safe_id
        )
        resolved_wt = _assert_within_root(worktrees_root, worktree_path, label="worktree path")
        if resolved_wt == main_wt:
            raise WorkspaceError("Refusing to remove the repository's main worktree.")

        registered_paths = self._list_worktree_paths(repo_root)
        if not worktree_path.exists():
            raise WorkspaceError(f"Worktree does not exist: '{resolved_wt}'.")
        if resolved_wt not in registered_paths:
            raise WorkspaceError(
                f"Path '{resolved_wt}' is not a registered Git worktree; refusing removal."
            )

        wt_lines = self._status_lines(resolved_wt, include_ignored=True)
        if wt_lines:
            has_ignored = any(line.startswith("!! ") for line in wt_lines)
            has_dirty = any(not line.startswith("!! ") for line in wt_lines)
            if has_ignored and has_dirty:
                reason = "uncommitted, untracked, or ignored files/directories"
            elif has_ignored:
                reason = "ignored files/directories"
            else:
                reason = "uncommitted or untracked files"
            raise WorkspaceError(f"Worktree '{resolved_wt}' has {reason}; refusing removal.")

        meta = self._read_metadata(meta_path)
        expected_branch = f"{_BRANCH_PREFIX}{safe_id}"
        base_sha = meta.get("base_commit_sha") if isinstance(meta, dict) else None
        if not isinstance(base_sha, str):
            base_sha = None
        branch_created = bool(
            isinstance(meta, dict)
            and meta.get("branch_created") is True
            and meta.get("branch") == expected_branch
        )

        # Safe removal only: never pass --force / -f.
        self._run_git(["worktree", "remove", "--", str(resolved_wt)], cwd=repo_root)

        branch_deleted: bool | None = None
        note: str | None = None
        if branch_created and self._branch_exists(repo_root, expected_branch):
            # Safe delete only: never pass -D.
            del_proc = self._run_git(
                ["branch", "-d", "--", expected_branch],
                cwd=repo_root,
                allow_failure=True,
            )
            if del_proc.returncode == 0:
                branch_deleted = True
            else:
                branch_deleted = False
                note = (
                    f"Branch '{expected_branch}' was kept because safe delete refused: "
                    f"{redact_text((del_proc.stderr or del_proc.stdout).strip())}"
                )
        elif not branch_created:
            branch_deleted = False
            note = (
                f"Branch '{expected_branch}' was not deleted because ownership metadata "
                "did not confirm Kerno created it."
            )

        if meta_path.exists():
            meta_path.unlink()

        return WorkspaceInfo(
            task_id=safe_id,
            repo_root=str(repo_root),
            worktree_path=str(resolved_wt),
            branch=expected_branch,
            exists=False,
            registered=False,
            base_commit_sha=base_sha,
            head_commit_sha=None,
            branch_created=branch_created if meta is not None else None,
            clean=True,
            status_lines=[],
            removed=True,
            branch_deleted=branch_deleted,
            note=note,
        )

    def require_registered_worktree(
        self, task_id: str, *, operation: str
    ) -> tuple[str, Path, Path, str]:
        """Validate an existing registered task worktree without requiring it to be clean."""
        safe_id = validate_task_id(task_id)
        repo_root, main_wt = self._resolve_repo_root()
        worktrees_root, worktree_path, _meta_root, _meta_path = self._managed_paths(
            repo_root, safe_id
        )
        resolved_wt = _assert_within_root(worktrees_root, worktree_path, label="worktree path")
        if resolved_wt == main_wt:
            raise WorkspaceError(
                f"Refusing to run {operation} against the repository's main worktree."
            )

        registered_paths = self._list_worktree_paths(repo_root)
        if not worktree_path.exists() or resolved_wt not in registered_paths:
            raise WorkspaceError(
                f"Registered task worktree does not exist for task '{safe_id}': '{resolved_wt}'."
            )

        current_branch = self._run_git(
            ["rev-parse", "--abbrev-ref", "HEAD"], cwd=resolved_wt
        ).stdout.strip()
        return safe_id, repo_root, resolved_wt, current_branch

    def _require_clean_registered_worktree(
        self, task_id: str, *, operation: str
    ) -> tuple[str, Path, Path, str]:
        """Validate and return ``(safe_id, repo_root, resolved_wt, current_branch)``."""
        safe_id, repo_root, resolved_wt, current_branch = self.require_registered_worktree(
            task_id, operation=operation
        )
        dirty_lines = self._status_lines(resolved_wt)
        if dirty_lines:
            raise WorkspaceError(f"Worktree '{resolved_wt}' is not clean; refusing {operation}.")
        return safe_id, repo_root, resolved_wt, current_branch

    def apply_check(
        self,
        task_id: str,
        patch_path: Path | str,
        *,
        max_patch_bytes: int = MAX_PATCH_BYTES,
    ) -> PatchCheckResult:
        """Validate a local patch file with read-only ``git apply --check``."""
        safe_id, repo_root, resolved_wt, current_branch = self._require_clean_registered_worktree(
            task_id, operation="patch apply-check"
        )

        resolved_patch, patch_data = _read_patch_bytes(patch_path, max_bytes=max_patch_bytes)
        patch_sha256 = hashlib.sha256(patch_data).hexdigest()

        if not patch_data.strip():
            return PatchCheckResult(
                task_id=safe_id,
                repo_root=str(repo_root),
                worktree_path=str(resolved_wt),
                branch=current_branch,
                patch_path=str(resolved_patch),
                patch_bytes=len(patch_data),
                patch_sha256=patch_sha256,
                max_patch_bytes=max_patch_bytes,
                valid=False,
                applied=False,
                message="Patch is empty; no valid diff found (read-only; nothing was applied).",
                details=None,
            )

        proc = self._run_git_bytes(
            ["apply", "--check", "-"],
            cwd=resolved_wt,
            input_bytes=patch_data,
        )
        if proc.returncode == 0:
            return PatchCheckResult(
                task_id=safe_id,
                repo_root=str(repo_root),
                worktree_path=str(resolved_wt),
                branch=current_branch,
                patch_path=str(resolved_patch),
                patch_bytes=len(patch_data),
                patch_sha256=patch_sha256,
                max_patch_bytes=max_patch_bytes,
                valid=True,
                applied=False,
                message="Patch passed git apply --check (read-only; nothing was applied).",
                details=None,
            )

        raw_detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        detail = (
            redact_text(raw_detail) or f"git apply --check exited with status {proc.returncode}"
        )
        return PatchCheckResult(
            task_id=safe_id,
            repo_root=str(repo_root),
            worktree_path=str(resolved_wt),
            branch=current_branch,
            patch_path=str(resolved_patch),
            patch_bytes=len(patch_data),
            patch_sha256=patch_sha256,
            max_patch_bytes=max_patch_bytes,
            valid=False,
            applied=False,
            message="Patch failed git apply --check (read-only; nothing was applied).",
            details=detail,
        )

    def _inspect_patch_forbidden_modes(
        self,
        worktree_path: Path,
        patch_data: bytes,
    ) -> list[str]:
        """Use Git's parser with an isolated temp index/object dir to detect forbidden modes.

        Returns human-readable descriptions of any entries whose old or new mode is
        ``120000`` (symlink) or ``160000`` (submodule). Never mutates the worktree,
        the real Git index, the real Git object database, or repository config
        (including ``core.splitIndex=true`` repositories, by disabling split index
        per invocation).
        """
        obj_dir_raw = self._run_git(
            ["rev-parse", "--path-format=absolute", "--git-path", "objects"],
            cwd=worktree_path,
        ).stdout.strip()
        if not obj_dir_raw:
            raise WorkspaceError("Could not resolve repository Git object directory.")
        real_obj_dir = Path(obj_dir_raw)

        with tempfile.TemporaryDirectory(prefix="kerno-patch-check-") as scratch:
            scratch_path = Path(scratch)
            temp_index = scratch_path / "index"
            temp_objects = scratch_path / "objects"
            temp_objects.mkdir()

            existing_alts = os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES", "")
            alt_dirs = (
                f"{real_obj_dir}{os.pathsep}{existing_alts}" if existing_alts else str(real_obj_dir)
            )
            env = {
                **os.environ,
                "GIT_INDEX_FILE": str(temp_index),
                "GIT_OBJECT_DIRECTORY": str(temp_objects),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": alt_dirs,
            }

            read_proc = self._run_git_bytes(
                ["-c", "core.splitIndex=false", "read-tree", "HEAD"],
                cwd=worktree_path,
                input_bytes=b"",
                env=env,
            )
            if read_proc.returncode != 0:
                detail = redact_text(
                    (read_proc.stderr or read_proc.stdout).decode("utf-8", errors="replace").strip()
                )
                raise WorkspaceError(
                    "Failed to initialize temporary Git index for patch mode inspection: "
                    f"{detail or f'exit {read_proc.returncode}'}"
                )

            apply_proc = self._run_git_bytes(
                ["-c", "core.splitIndex=false", "apply", "--cached", "-"],
                cwd=worktree_path,
                input_bytes=patch_data,
                env=env,
            )
            if apply_proc.returncode != 0:
                detail = redact_text(
                    (apply_proc.stderr or apply_proc.stdout)
                    .decode("utf-8", errors="replace")
                    .strip()
                )
                raise WorkspaceError(
                    "Failed to parse patch in temporary Git index for mode inspection: "
                    f"{detail or f'exit {apply_proc.returncode}'}"
                )

            diff_proc = self._run_git_bytes(
                [
                    "-c",
                    "core.splitIndex=false",
                    "diff-index",
                    "--cached",
                    "--raw",
                    "-z",
                    "--no-renames",
                    "HEAD",
                ],
                cwd=worktree_path,
                input_bytes=b"",
                env=env,
            )
            if diff_proc.returncode != 0:
                detail = redact_text(
                    (diff_proc.stderr or diff_proc.stdout).decode("utf-8", errors="replace").strip()
                )
                raise WorkspaceError(
                    "Failed to inspect patch entry modes in temporary Git index: "
                    f"{detail or f'exit {diff_proc.returncode}'}"
                )

        return _parse_forbidden_modes_from_raw_diff(diff_proc.stdout)

    def apply(
        self,
        task_id: str,
        patch_path: Path | str,
        *,
        expected_sha256: str,
        max_patch_bytes: int = MAX_PATCH_BYTES,
    ) -> PatchApplyResult:
        """Apply a SHA-256-verified patch strictly inside a clean managed task worktree."""
        normalized_expected = _validate_sha256_digest(expected_sha256)
        safe_id, repo_root, resolved_wt, current_branch = self._require_clean_registered_worktree(
            task_id, operation="patch apply"
        )

        resolved_patch, patch_data = _read_patch_bytes(patch_path, max_bytes=max_patch_bytes)
        actual_sha256 = hashlib.sha256(patch_data).hexdigest()
        if not hmac.compare_digest(actual_sha256, normalized_expected):
            raise WorkspaceError(
                f"Patch SHA-256 mismatch: expected '{normalized_expected}', "
                f"got '{actual_sha256}'; refusing to apply."
            )

        if not patch_data.strip():
            return PatchApplyResult(
                task_id=safe_id,
                repo_root=str(repo_root),
                worktree_path=str(resolved_wt),
                branch=current_branch,
                patch_path=str(resolved_patch),
                patch_bytes=len(patch_data),
                patch_sha256=actual_sha256,
                expected_sha256=normalized_expected,
                max_patch_bytes=max_patch_bytes,
                checked=False,
                applied=False,
                status_lines=[],
                message="Patch is empty; no valid diff found (nothing was applied).",
                details=None,
            )

        # Re-verify the exact in-memory patch bytes immediately before applying.
        check_proc = self._run_git_bytes(
            ["apply", "--check", "-"],
            cwd=resolved_wt,
            input_bytes=patch_data,
        )
        if check_proc.returncode != 0:
            raw_detail = (
                (check_proc.stderr or check_proc.stdout).decode("utf-8", errors="replace").strip()
            )
            detail = (
                redact_text(raw_detail)
                or f"git apply --check exited with status {check_proc.returncode}"
            )
            return PatchApplyResult(
                task_id=safe_id,
                repo_root=str(repo_root),
                worktree_path=str(resolved_wt),
                branch=current_branch,
                patch_path=str(resolved_patch),
                patch_bytes=len(patch_data),
                patch_sha256=actual_sha256,
                expected_sha256=normalized_expected,
                max_patch_bytes=max_patch_bytes,
                checked=False,
                applied=False,
                status_lines=[],
                message="Patch failed git apply --check; nothing was applied.",
                details=detail,
            )

        forbidden_entries = self._inspect_patch_forbidden_modes(resolved_wt, patch_data)
        if forbidden_entries:
            detail = redact_text("; ".join(forbidden_entries))
            return PatchApplyResult(
                task_id=safe_id,
                repo_root=str(repo_root),
                worktree_path=str(resolved_wt),
                branch=current_branch,
                patch_path=str(resolved_patch),
                patch_bytes=len(patch_data),
                patch_sha256=actual_sha256,
                expected_sha256=normalized_expected,
                max_patch_bytes=max_patch_bytes,
                checked=False,
                applied=False,
                status_lines=[],
                message=(
                    "Patch touches forbidden Git entry mode(s) "
                    "(symlink 120000 / submodule 160000); nothing was applied."
                ),
                details=detail,
            )

        apply_proc = self._run_git_bytes(
            ["apply", "-"],
            cwd=resolved_wt,
            input_bytes=patch_data,
        )
        status_lines = self._status_lines(resolved_wt)
        if apply_proc.returncode != 0:
            raw_detail = (
                (apply_proc.stderr or apply_proc.stdout).decode("utf-8", errors="replace").strip()
            )
            detail = (
                redact_text(raw_detail) or f"git apply exited with status {apply_proc.returncode}"
            )
            return PatchApplyResult(
                task_id=safe_id,
                repo_root=str(repo_root),
                worktree_path=str(resolved_wt),
                branch=current_branch,
                patch_path=str(resolved_patch),
                patch_bytes=len(patch_data),
                patch_sha256=actual_sha256,
                expected_sha256=normalized_expected,
                max_patch_bytes=max_patch_bytes,
                checked=True,
                applied=False,
                status_lines=status_lines,
                message="Patch failed git apply.",
                details=detail,
            )

        return PatchApplyResult(
            task_id=safe_id,
            repo_root=str(repo_root),
            worktree_path=str(resolved_wt),
            branch=current_branch,
            patch_path=str(resolved_patch),
            patch_bytes=len(patch_data),
            patch_sha256=actual_sha256,
            expected_sha256=normalized_expected,
            max_patch_bytes=max_patch_bytes,
            checked=True,
            applied=True,
            status_lines=status_lines,
            message=(
                "Patch applied to the isolated task worktree (not committed, merged, or pushed)."
            ),
            details=None,
        )

    def revert_patch_check(
        self,
        task_id: str,
        patch_path: Path | str,
        *,
        expected_sha256: str,
        expected_worktree_fingerprint: str,
        max_patch_bytes: int = MAX_PATCH_BYTES,
    ) -> PatchRevertCheckResult:
        """Read-only check verifying an exact applied patch can be reversed safely."""
        normalized_expected = _validate_sha256_digest(expected_sha256)
        normalized_fp = _validate_sha256_digest(expected_worktree_fingerprint)
        snap = self.snapshot(task_id)
        if not hmac.compare_digest(snap.fingerprint, normalized_fp):
            raise WorkspaceError(
                f"Worktree content/state fingerprint '{snap.fingerprint}' does not match "
                f"expected applied-patch fingerprint '{normalized_fp}'; refusing to revert."
            )
        safe_id = snap.task_id
        repo_root = Path(snap.repo_root)
        resolved_wt = Path(snap.worktree_path)
        current_branch = snap.branch

        _resolved_patch, patch_data = _read_patch_bytes(patch_path, max_bytes=max_patch_bytes)
        actual_sha256 = hashlib.sha256(patch_data).hexdigest()
        if not hmac.compare_digest(actual_sha256, normalized_expected):
            raise WorkspaceError(
                f"Patch SHA-256 mismatch: expected '{normalized_expected}', "
                f"got '{actual_sha256}'; refusing to revert."
            )
        if not patch_data.strip():
            return PatchRevertCheckResult(
                task_id=safe_id,
                repo_root=str(repo_root),
                worktree_path=str(resolved_wt),
                branch=current_branch,
                patch_bytes=len(patch_data),
                patch_sha256=actual_sha256,
                expected_sha256=normalized_expected,
                valid=False,
                reverted=False,
                message="Patch is empty; nothing to reverse.",
                details=None,
            )

        check_proc = self._run_git_bytes(
            ["apply", "--reverse", "--check", "-"],
            cwd=resolved_wt,
            input_bytes=patch_data,
        )
        if check_proc.returncode != 0:
            raw_detail = (
                (check_proc.stderr or check_proc.stdout).decode("utf-8", errors="replace").strip()
            )
            detail = (
                redact_text(raw_detail)
                or f"git apply --reverse --check exited with status {check_proc.returncode}"
            )
            return PatchRevertCheckResult(
                task_id=safe_id,
                repo_root=str(repo_root),
                worktree_path=str(resolved_wt),
                branch=current_branch,
                patch_bytes=len(patch_data),
                patch_sha256=actual_sha256,
                expected_sha256=normalized_expected,
                valid=False,
                reverted=False,
                message="Patch failed git apply --reverse --check (read-only; nothing changed).",
                details=detail,
            )

        forbidden_entries = self._inspect_patch_forbidden_modes(resolved_wt, patch_data)
        if forbidden_entries:
            return PatchRevertCheckResult(
                task_id=safe_id,
                repo_root=str(repo_root),
                worktree_path=str(resolved_wt),
                branch=current_branch,
                patch_bytes=len(patch_data),
                patch_sha256=actual_sha256,
                expected_sha256=normalized_expected,
                valid=False,
                reverted=False,
                message=(
                    "Patch touches forbidden Git entry mode(s) "
                    "(symlink 120000 / submodule 160000); refusing to revert."
                ),
                details=redact_text("; ".join(forbidden_entries)),
            )

        return PatchRevertCheckResult(
            task_id=safe_id,
            repo_root=str(repo_root),
            worktree_path=str(resolved_wt),
            branch=current_branch,
            patch_bytes=len(patch_data),
            patch_sha256=actual_sha256,
            expected_sha256=normalized_expected,
            valid=True,
            reverted=False,
            message="Patch passed git apply --reverse --check (read-only; nothing changed).",
            details=None,
        )

    def revert_patch(
        self,
        task_id: str,
        patch_path: Path | str,
        *,
        expected_sha256: str,
        expected_worktree_fingerprint: str,
        expected_preserved_ignored_fingerprint: str,
        exclude_ignored_paths: frozenset[str] = frozenset(),
        max_patch_bytes: int = MAX_PATCH_BYTES,
    ) -> PatchRevertResult:
        """Reverse an exact SHA-256-verified patch without using ``reset --hard`` or ``clean``.

        Verifies the live worktree snapshot matches ``expected_worktree_fingerprint``
        immediately before running ``git apply --reverse -``, and confirms after
        reversal that the worktree is clean at the same branch/HEAD and that all
        pre-existing ignored entries outside ``exclude_ignored_paths`` are unchanged.
        """
        normalized_expected = _validate_sha256_digest(expected_sha256)
        normalized_fp = _validate_sha256_digest(expected_worktree_fingerprint)
        normalized_ignored_fp = _validate_sha256_digest(expected_preserved_ignored_fingerprint)
        snap_before = self.snapshot(task_id)
        if not hmac.compare_digest(snap_before.fingerprint, normalized_fp):
            raise WorkspaceError(
                f"Worktree content/state fingerprint '{snap_before.fingerprint}' does not match "
                f"expected applied-patch fingerprint '{normalized_fp}'; refusing to revert."
            )
        safe_id = snap_before.task_id
        repo_root = Path(snap_before.repo_root)
        resolved_wt = Path(snap_before.worktree_path)
        current_branch = snap_before.branch
        base_sha = snap_before.head_commit_sha

        _resolved_patch, patch_data = _read_patch_bytes(patch_path, max_bytes=max_patch_bytes)
        actual_sha256 = hashlib.sha256(patch_data).hexdigest()
        if not hmac.compare_digest(actual_sha256, normalized_expected):
            raise WorkspaceError(
                f"Patch SHA-256 mismatch: expected '{normalized_expected}', "
                f"got '{actual_sha256}'; refusing to revert."
            )

        ignored_before = self.ignored_fingerprint(safe_id, exclude_paths=exclude_ignored_paths)
        if not hmac.compare_digest(ignored_before, normalized_ignored_fp):
            raise WorkspaceError(
                "Pre-existing ignored files changed before patch reversal; refusing to revert."
            )

        check_proc = self._run_git_bytes(
            ["apply", "--reverse", "--check", "-"],
            cwd=resolved_wt,
            input_bytes=patch_data,
        )
        if check_proc.returncode != 0:
            raw_detail = (
                (check_proc.stderr or check_proc.stdout).decode("utf-8", errors="replace").strip()
            )
            detail = (
                redact_text(raw_detail)
                or f"git apply --reverse --check exited with status {check_proc.returncode}"
            )
            raise WorkspaceError(f"Patch failed git apply --reverse --check: {detail}")

        forbidden_entries = self._inspect_patch_forbidden_modes(resolved_wt, patch_data)
        if forbidden_entries:
            raise WorkspaceError(
                "Patch touches forbidden Git entry mode(s) (symlink 120000 / submodule 160000): "
                f"{redact_text('; '.join(forbidden_entries))}"
            )

        rev_proc = self._run_git_bytes(
            ["apply", "--reverse", "-"],
            cwd=resolved_wt,
            input_bytes=patch_data,
        )
        status_lines = self._status_lines(resolved_wt)
        if rev_proc.returncode != 0:
            raw_detail = (
                (rev_proc.stderr or rev_proc.stdout).decode("utf-8", errors="replace").strip()
            )
            detail = (
                redact_text(raw_detail)
                or f"git apply --reverse exited with status {rev_proc.returncode}"
            )
            raise WorkspaceError(f"Patch failed git apply --reverse: {detail}")

        snap_after = self.snapshot(safe_id)
        if snap_after.branch != current_branch or snap_after.head_commit_sha != base_sha:
            raise WorkspaceError(
                "Task worktree branch or HEAD changed unexpectedly during patch reversal."
            )
        if status_lines:
            raise WorkspaceError(
                "Task worktree is not clean after git apply --reverse; leaving contents intact "
                f"for inspection (status entries: {len(status_lines)})."
            )
        ignored_after = self.ignored_fingerprint(safe_id, exclude_paths=exclude_ignored_paths)
        if not hmac.compare_digest(ignored_after, normalized_ignored_fp):
            raise WorkspaceError(
                "Pre-existing ignored files changed unexpectedly during patch reversal; "
                "halting retry transition."
            )

        return PatchRevertResult(
            task_id=safe_id,
            repo_root=str(repo_root),
            worktree_path=str(resolved_wt),
            branch=current_branch,
            base_commit_sha=base_sha,
            patch_bytes=len(patch_data),
            patch_sha256=actual_sha256,
            expected_sha256=normalized_expected,
            reverted_worktree_fingerprint=snap_after.fingerprint,
            preserved_ignored_fingerprint=ignored_after,
            clean=True,
            checked=True,
            reverted=True,
            status_lines=status_lines,
            message=(
                "Applied patch reversed cleanly in the isolated task worktree "
                "(ignored files preserved; main untouched)."
            ),
            details=None,
        )

    def _read_regular_utf8_file(
        self,
        path: Path,
        *,
        max_redact_bytes: int = MAX_UNTRACKED_REDACT_READ_BYTES,
    ) -> tuple[str | None, str | None]:
        """Read a regular non-symlink non-binary UTF-8 file whole up to ``max_redact_bytes``."""
        try:
            lstat_info = os.lstat(path)
        except FileNotFoundError:
            return None, "missing"
        except OSError:
            return None, "unreadable"
        if not stat.S_ISREG(lstat_info.st_mode):
            return None, "non_regular"
        if lstat_info.st_size > max_redact_bytes:
            return None, "too_large_to_redact"
        flags = os.O_RDONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None, "missing"
        except OSError:
            return None, "unreadable"
        try:
            fstat_info = os.fstat(fd)
            if not stat.S_ISREG(fstat_info.st_mode) or not os.path.samestat(lstat_info, fstat_info):
                return None, "non_regular"
            if fstat_info.st_size > max_redact_bytes:
                return None, "too_large_to_redact"
            chunks: list[bytes] = []
            total = 0
            limit = max_redact_bytes + 1
            while total < limit:
                chunk = os.read(fd, min(_READ_CHUNK_BYTES, limit - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > max_redact_bytes:
                    return None, "too_large_to_redact"
            raw = b"".join(chunks)
        finally:
            os.close(fd)
        if b"\x00" in raw:
            return None, "binary"
        return raw.decode("utf-8", errors="replace"), None

    def _read_untracked_text_snippet(
        self,
        path: Path,
        *,
        max_redact_bytes: int = MAX_UNTRACKED_REDACT_READ_BYTES,
        env_secrets: _EnvSecretRules = _EMPTY_ENV_RULES,
    ) -> tuple[str | None, str | None]:
        """Read and fully redact a regular non-symlink non-binary UTF-8 untracked file.

        Returns ``(redacted_text, skip_reason)``. Files exceeding ``max_redact_bytes``
        are omitted rather than sliced before redaction so credentials split at a
        truncation boundary cannot evade ``redact_text()``.
        """
        raw_text, skip_reason = self._read_regular_utf8_file(
            path,
            max_redact_bytes=max_redact_bytes,
        )
        if raw_text is None:
            return None, skip_reason
        return _redact_with_env_values(raw_text, env_secrets), None

    def _collect_env_secrets(
        self,
        resolved_wt: Path,
    ) -> tuple[_EnvSecretRules, str | None]:
        """Collect redaction rules from tracked, untracked, and ignored ``.env`` files.

        Reads regular blobs from ``HEAD``, the Git index, and the live worktree (for paths
        tracked in the index, untracked ``.env`` / ``.env.*`` paths via
        ``git ls-files --others --exclude-standard -z``, and ignored ``.env`` / ``.env.*`` paths
        via ``git ls-files --others --ignored --exclude-standard -z`` scoped by pathspecs)
        strictly in memory — contents are never sent to the model. Fails closed by returning an
        omission reason if any ``.env`` source exceeds scan caps, is binary, is a
        symlink/non-regular file, or cannot be safely read.
        """
        blob_entries: dict[str, str] = {}
        index_env_paths: set[str] = set()
        others_env_paths: set[str] = set()
        env_paths_seen: set[str] = set()

        ls_tree_proc = self._run_git_bytes(
            ["--no-optional-locks", "ls-tree", "-r", "-z", "HEAD"],
            cwd=resolved_wt,
            input_bytes=b"",
        )
        if ls_tree_proc.returncode != 0:
            detail = redact_text(
                (ls_tree_proc.stderr or ls_tree_proc.stdout)
                .decode("utf-8", errors="replace")
                .strip()
            )
            raise WorkspaceError(
                f"Git ls-tree failed (exit {ls_tree_proc.returncode}): {detail or 'unknown error'}"
            )
        for rec in ls_tree_proc.stdout.split(b"\x00"):
            if not rec or b"\t" not in rec:
                continue
            meta_bytes, path_bytes = rec.split(b"\t", 1)
            meta_parts = meta_bytes.decode("ascii", errors="replace").split()
            if len(meta_parts) != 3:
                continue
            mode, obj_type, oid = meta_parts
            rel_posix = path_bytes.decode("utf-8", errors="replace")
            if _is_env_relpath(rel_posix):
                if mode not in {"100644", "100755"} or obj_type != "blob":
                    safe_rel, _ = _trim_utf8_redacted(rel_posix, MAX_REVIEW_DIFF_FILE_PATH_BYTES)
                    return (
                        _EMPTY_ENV_RULES,
                        f"sensitive .env file is non-regular or symlink: {safe_rel}",
                    )
                env_paths_seen.add(rel_posix)
                blob_entries.setdefault(oid, rel_posix)

        ls_index_proc = self._run_git_bytes(
            ["--no-optional-locks", "ls-files", "-s", "-z"],
            cwd=resolved_wt,
            input_bytes=b"",
        )
        if ls_index_proc.returncode != 0:
            detail = redact_text(
                (ls_index_proc.stderr or ls_index_proc.stdout)
                .decode("utf-8", errors="replace")
                .strip()
            )
            raise WorkspaceError(
                f"Git ls-files -s failed (exit {ls_index_proc.returncode}): "
                f"{detail or 'unknown error'}"
            )
        for rec in ls_index_proc.stdout.split(b"\x00"):
            if not rec or b"\t" not in rec:
                continue
            meta_bytes, path_bytes = rec.split(b"\t", 1)
            meta_parts = meta_bytes.decode("ascii", errors="replace").split()
            if len(meta_parts) != 3:
                continue
            mode, oid, _stage = meta_parts
            rel_posix = path_bytes.decode("utf-8", errors="replace")
            if _is_env_relpath(rel_posix):
                if mode not in {"100644", "100755"}:
                    safe_rel, _ = _trim_utf8_redacted(rel_posix, MAX_REVIEW_DIFF_FILE_PATH_BYTES)
                    return (
                        _EMPTY_ENV_RULES,
                        f"sensitive .env file is non-regular or symlink: {safe_rel}",
                    )
                env_paths_seen.add(rel_posix)
                index_env_paths.add(rel_posix)
                blob_entries.setdefault(oid, rel_posix)

        for ls_label, ls_args in (
            (
                "ls-files --others --exclude-standard",
                ["--no-optional-locks", "ls-files", "--others", "--exclude-standard", "-z"],
            ),
            (
                "ls-files --others --ignored --exclude-standard",
                [
                    "--no-optional-locks",
                    "ls-files",
                    "--others",
                    "--ignored",
                    "--exclude-standard",
                    "-z",
                    "--",
                    *_ENV_IGNORED_PATHSPECS,
                ],
            ),
        ):
            ls_proc = self._run_git_bytes(
                ls_args,
                cwd=resolved_wt,
                input_bytes=b"",
            )
            if ls_proc.returncode != 0:
                detail = redact_text(
                    (ls_proc.stderr or ls_proc.stdout).decode("utf-8", errors="replace").strip()
                )
                raise WorkspaceError(
                    f"Git {ls_label} failed (exit {ls_proc.returncode}): "
                    f"{detail or 'unknown error'}"
                )
            for rec in ls_proc.stdout.split(b"\x00"):
                if not rec:
                    continue
                rel_posix = rec.decode("utf-8", errors="replace")
                if _is_env_relpath(rel_posix):
                    env_paths_seen.add(rel_posix)
                    others_env_paths.add(rel_posix)

        if not env_paths_seen:
            return _EMPTY_ENV_RULES, None
        if len(env_paths_seen) > _MAX_ENV_SCAN_FILES:
            return _EMPTY_ENV_RULES, (
                f"sensitive .env file count exceeds safe redaction cap ({_MAX_ENV_SCAN_FILES})"
            )

        literal_values: set[str] = set()
        boundary_values: set[str] = set()
        short_values: set[str] = set()
        sensitive_keys: set[str] = set()
        total_bytes = 0

        for oid in sorted(blob_entries):
            rel_posix = blob_entries[oid]
            safe_rel, _ = _trim_utf8_redacted(rel_posix, MAX_REVIEW_DIFF_FILE_PATH_BYTES)
            size_proc = self._run_git_bytes(
                ["--no-optional-locks", "cat-file", "-s", oid],
                cwd=resolved_wt,
                input_bytes=b"",
            )
            if size_proc.returncode != 0:
                return _EMPTY_ENV_RULES, f"unable to inspect sensitive .env file size: {safe_rel}"
            try:
                blob_size = int(size_proc.stdout.decode("ascii", errors="strict").strip())
            except (UnicodeDecodeError, ValueError):
                return _EMPTY_ENV_RULES, f"invalid sensitive .env file size: {safe_rel}"
            if (
                blob_size > MAX_UNTRACKED_REDACT_READ_BYTES
                or total_bytes + blob_size > _MAX_ENV_TOTAL_BYTES
            ):
                return (
                    _EMPTY_ENV_RULES,
                    f"sensitive .env file exceeds safe redaction size cap: {safe_rel}",
                )

            blob_proc = self._run_git_bytes(
                ["--no-optional-locks", "cat-file", "blob", oid],
                cwd=resolved_wt,
                input_bytes=b"",
            )
            if blob_proc.returncode != 0:
                return _EMPTY_ENV_RULES, f"unable to read sensitive .env file: {safe_rel}"
            raw_blob = blob_proc.stdout
            if (
                len(raw_blob) > MAX_UNTRACKED_REDACT_READ_BYTES
                or total_bytes + len(raw_blob) > _MAX_ENV_TOTAL_BYTES
            ):
                return (
                    _EMPTY_ENV_RULES,
                    f"sensitive .env file exceeds safe redaction size cap: {safe_rel}",
                )
            total_bytes += len(raw_blob)
            if b"\x00" in raw_blob:
                return (
                    _EMPTY_ENV_RULES,
                    f"sensitive .env file is binary and cannot be safely scanned: {safe_rel}",
                )
            _extract_env_secret_rules(
                raw_blob.decode("utf-8", errors="replace"),
                literal_values=literal_values,
                boundary_values=boundary_values,
                short_values=short_values,
                sensitive_keys=sensitive_keys,
            )

        for rel_posix in sorted(index_env_paths | others_env_paths):
            safe_rel, _ = _trim_utf8_redacted(rel_posix, MAX_REVIEW_DIFF_FILE_PATH_BYTES)
            rel_parts = rel_posix.replace("\\", "/").split("/")
            if any(part in {"", ".", ".."} for part in rel_parts):
                return _EMPTY_ENV_RULES, f"sensitive .env file has unsafe path: {safe_rel}"
            remaining = _MAX_ENV_TOTAL_BYTES - total_bytes
            if remaining < 0:
                return (
                    _EMPTY_ENV_RULES,
                    f"sensitive .env file exceeds safe redaction size cap: {safe_rel}",
                )
            wt_cap = min(MAX_UNTRACKED_REDACT_READ_BYTES, remaining)
            raw_text, skip_reason = self._read_regular_utf8_file(
                resolved_wt.joinpath(*rel_parts),
                max_redact_bytes=wt_cap,
            )
            if raw_text is None:
                if skip_reason == "missing" and rel_posix in index_env_paths:
                    continue
                if skip_reason == "too_large_to_redact":
                    return (
                        _EMPTY_ENV_RULES,
                        f"sensitive .env file exceeds safe redaction size cap: {safe_rel}",
                    )
                if skip_reason == "binary":
                    return (
                        _EMPTY_ENV_RULES,
                        f"sensitive .env file is binary and cannot be safely scanned: {safe_rel}",
                    )
                if skip_reason == "non_regular":
                    return (
                        _EMPTY_ENV_RULES,
                        f"sensitive .env file is non-regular or symlink: {safe_rel}",
                    )
                return _EMPTY_ENV_RULES, f"unable to read sensitive .env file: {safe_rel}"
            total_bytes += len(raw_text.encode())
            _extract_env_secret_rules(
                raw_text,
                literal_values=literal_values,
                boundary_values=boundary_values,
                short_values=short_values,
                sensitive_keys=sensitive_keys,
            )

        return (
            _EnvSecretRules(
                literal_values=tuple(sorted(literal_values, key=lambda item: (-len(item), item))),
                boundary_values=tuple(sorted(boundary_values, key=lambda item: (-len(item), item))),
                short_values=frozenset(short_values),
                sensitive_keys=frozenset(sensitive_keys),
            ),
            None,
        )

    def diff(
        self,
        task_id: str,
        *,
        max_bytes: int = MAX_REVIEW_DIFF_BYTES,
    ) -> WorktreeDiff:
        """Capture a read-only, bounded, redacted diff against ``HEAD`` for Reviewer context.

        Disables external diff helpers and textconv filters (``--no-ext-diff --no-textconv``),
        excludes sensitive or unsafe tracked and untracked paths (``.git``, ``.env``, ``.env.*``
        case-insensitively at any depth, including renames/copies involving them), redacts values
        learned in memory from tracked, untracked, and ignored ``.env`` / ``.env.*`` files
        (including short and numeric values for sensitive key names) to catch copied secrets and
        low-similarity renames, reads untracked regular UTF-8 files whole (up to
        ``MAX_UNTRACKED_REDACT_READ_BYTES``) and runs redaction before any truncation (omitting
        files that exceed the safe redaction cap, binary files, and symlinks), and re-verifies
        the worktree fingerprint after collection so stale diffs fail closed.
        """
        if max_bytes <= 0 or max_bytes > MAX_REVIEW_DIFF_BYTES:
            raise WorkspaceError(
                f"max_bytes must be between 1 and {MAX_REVIEW_DIFF_BYTES} (got {max_bytes})."
            )
        snap = self.snapshot(task_id)
        resolved_wt = Path(snap.worktree_path)

        env_secrets, env_omission = self._collect_env_secrets(resolved_wt)
        if env_omission is not None:
            snap_after = self.snapshot(task_id)
            if (
                snap_after.branch != snap.branch
                or snap_after.head_commit_sha != snap.head_commit_sha
                or snap_after.fingerprint != snap.fingerprint
                or snap_after.ignored_policy != snap.ignored_policy
            ):
                raise WorkspaceError(
                    f"Task worktree for '{snap.task_id}' changed while collecting diff; "
                    "refusing to return stale diff."
                )
            omitted_text, _ = _trim_utf8_redacted(
                f"# Worktree diff omitted ({env_omission}).\n",
                max_bytes,
            )
            return WorktreeDiff(
                task_id=snap.task_id,
                branch=snap.branch,
                head_commit_sha=snap.head_commit_sha,
                worktree_fingerprint=snap.fingerprint,
                ignored_policy=snap.ignored_policy,
                diff_text=omitted_text,
                diff_bytes=len(omitted_text.encode()),
                truncated=True,
                untracked_files=[],
                untracked_truncated=False,
            )

        name_status_proc = self._run_git_bytes(
            [
                "--no-optional-locks",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--find-renames",
                "--name-status",
                "-z",
                "HEAD",
            ],
            cwd=resolved_wt,
            input_bytes=b"",
        )
        if name_status_proc.returncode != 0:
            detail = redact_text(
                (name_status_proc.stderr or name_status_proc.stdout)
                .decode("utf-8", errors="replace")
                .strip()
            )
            raise WorkspaceError(
                f"Git diff --name-status failed (exit {name_status_proc.returncode}): "
                f"{detail or 'unknown error'}"
            )

        sections: list[str] = []
        safe_tracked_paths: set[str] = set()
        ns_tokens = name_status_proc.stdout.split(b"\x00")
        if ns_tokens and ns_tokens[-1] == b"":
            ns_tokens.pop()
        idx = 0
        while idx < len(ns_tokens):
            status = ns_tokens[idx].decode("utf-8", errors="replace")
            idx += 1
            if not status:
                raise WorkspaceError("Malformed git diff --name-status output: empty status.")
            if status[0] in {"R", "C"}:
                if idx + 1 >= len(ns_tokens):
                    raise WorkspaceError(
                        "Malformed git diff --name-status output: truncated rename/copy entry."
                    )
                old_rel = ns_tokens[idx].decode("utf-8", errors="replace")
                new_rel = ns_tokens[idx + 1].decode("utf-8", errors="replace")
                idx += 2
                if _is_sensitive_or_unsafe_relpath(old_rel) or _is_sensitive_or_unsafe_relpath(
                    new_rel
                ):
                    safe_old, _ = _trim_utf8_redacted(
                        old_rel,
                        MAX_REVIEW_DIFF_FILE_PATH_BYTES,
                        env_secrets=env_secrets,
                    )
                    safe_new, _ = _trim_utf8_redacted(
                        new_rel,
                        MAX_REVIEW_DIFF_FILE_PATH_BYTES,
                        env_secrets=env_secrets,
                    )
                    prefix = "\n" if sections else ""
                    sections.append(
                        f"{prefix}# Tracked file skipped (sensitive or unsafe path): "
                        f"{safe_old} -> {safe_new}\n"
                    )
                else:
                    safe_tracked_paths.add(old_rel)
                    safe_tracked_paths.add(new_rel)
            else:
                if idx >= len(ns_tokens):
                    raise WorkspaceError(
                        "Malformed git diff --name-status output: truncated path entry."
                    )
                rel_posix = ns_tokens[idx].decode("utf-8", errors="replace")
                idx += 1
                if _is_sensitive_or_unsafe_relpath(rel_posix):
                    safe_rel, _ = _trim_utf8_redacted(
                        rel_posix,
                        MAX_REVIEW_DIFF_FILE_PATH_BYTES,
                        env_secrets=env_secrets,
                    )
                    prefix = "\n" if sections else ""
                    sections.append(
                        f"{prefix}# Tracked file skipped (sensitive or unsafe path): {safe_rel}\n"
                    )
                else:
                    safe_tracked_paths.add(rel_posix)

        tracked_batches: list[list[str]] = []
        current_batch: list[str] = []
        current_batch_bytes = 0
        max_pathspec_batch_bytes = 8_000
        for rel_posix in sorted(safe_tracked_paths):
            spec_bytes = len(f":(literal){rel_posix}".encode()) + 1
            if current_batch and current_batch_bytes + spec_bytes > max_pathspec_batch_bytes:
                tracked_batches.append(current_batch)
                current_batch = []
                current_batch_bytes = 0
            current_batch.append(rel_posix)
            current_batch_bytes += spec_bytes
        if current_batch:
            tracked_batches.append(current_batch)

        for batch in tracked_batches:
            diff_proc = self._run_git_bytes(
                [
                    "--no-optional-locks",
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-color",
                    "--find-renames",
                    "HEAD",
                    "--",
                    *(f":(literal){rel}" for rel in batch),
                ],
                cwd=resolved_wt,
                input_bytes=b"",
            )
            if diff_proc.returncode != 0:
                detail = redact_text(
                    (diff_proc.stderr or diff_proc.stdout).decode("utf-8", errors="replace").strip()
                )
                raise WorkspaceError(
                    f"Git diff failed (exit {diff_proc.returncode}): {detail or 'unknown error'}"
                )
            raw_tracked_diff = diff_proc.stdout.decode("utf-8", errors="replace")
            if raw_tracked_diff:
                sections.append(_redact_with_env_values(raw_tracked_diff, env_secrets))

        untracked_proc = self._run_git_bytes(
            [
                "--no-optional-locks",
                "ls-files",
                "--others",
                "--exclude-standard",
                "-z",
            ],
            cwd=resolved_wt,
            input_bytes=b"",
        )
        if untracked_proc.returncode != 0:
            detail = redact_text(
                (untracked_proc.stderr or untracked_proc.stdout)
                .decode("utf-8", errors="replace")
                .strip()
            )
            raise WorkspaceError(
                f"Git ls-files failed (exit {untracked_proc.returncode}): "
                f"{detail or 'unknown error'}"
            )

        untracked_raw = [
            rec.decode("utf-8", errors="replace")
            for rec in untracked_proc.stdout.split(b"\x00")
            if rec
        ]
        untracked_raw.sort()
        untracked_files: list[str] = []
        untracked_truncated = False
        untracked_bytes_used = 0
        current_bytes = sum(len(s.encode("utf-8")) for s in sections)
        any_truncated = current_bytes > max_bytes

        for rel_posix in untracked_raw:
            safe_rel, _ = _trim_utf8_redacted(
                rel_posix,
                MAX_REVIEW_DIFF_FILE_PATH_BYTES,
                env_secrets=env_secrets,
            )
            rel_bytes = len(safe_rel.encode("utf-8"))
            if (
                len(untracked_files) >= MAX_REVIEW_DIFF_FILES_COUNT
                or untracked_bytes_used + rel_bytes > MAX_REVIEW_DIFF_FILES_TOTAL_BYTES
            ):
                untracked_truncated = True
            else:
                untracked_files.append(safe_rel)
                untracked_bytes_used += rel_bytes

            if _is_sensitive_or_unsafe_relpath(rel_posix):
                header = f"\n# Untracked file skipped (sensitive or unsafe path): {safe_rel}\n"
                sections.append(header)
                continue

            if current_bytes >= max_bytes:
                any_truncated = True
                continue

            redacted_snippet, skip_reason = self._read_untracked_text_snippet(
                resolved_wt.joinpath(*rel_posix.split("/")),
                env_secrets=env_secrets,
            )
            if redacted_snippet is None:
                if skip_reason == "too_large_to_redact":
                    any_truncated = True
                    sections.append(
                        "\n# Untracked file omitted (exceeds safe redaction size cap): "
                        f"{safe_rel}\n"
                    )
                else:
                    sections.append(
                        f"\n# Untracked file skipped (binary or non-regular): {safe_rel}\n"
                    )
                continue

            body_lines = redacted_snippet.splitlines()
            if redacted_snippet.endswith("\n") and not body_lines:
                body_lines = [""]
            added_lines = "\n".join(f"+{line}" for line in body_lines)
            block = (
                f"diff --git a/{safe_rel} b/{safe_rel}\n"
                f"new file mode 100644\n"
                f"--- /dev/null\n"
                f"+++ b/{safe_rel}\n"
                f"{added_lines}\n"
            )
            sections.append(block)
            current_bytes += len(block.encode("utf-8"))

        snap_after = self.snapshot(task_id)
        if (
            snap_after.branch != snap.branch
            or snap_after.head_commit_sha != snap.head_commit_sha
            or snap_after.fingerprint != snap.fingerprint
            or snap_after.ignored_policy != snap.ignored_policy
        ):
            raise WorkspaceError(
                f"Task worktree for '{snap.task_id}' changed while collecting diff; "
                "refusing to return stale diff."
            )

        combined = "".join(sections)
        trimmed_text, text_truncated = _trim_utf8_redacted(
            combined,
            max_bytes,
            env_secrets=env_secrets,
        )
        final_bytes = len(trimmed_text.encode("utf-8"))
        return WorktreeDiff(
            task_id=snap.task_id,
            branch=snap.branch,
            head_commit_sha=snap.head_commit_sha,
            worktree_fingerprint=snap.fingerprint,
            ignored_policy=snap.ignored_policy,
            diff_text=trimmed_text,
            diff_bytes=final_bytes,
            truncated=any_truncated or text_truncated,
            untracked_files=untracked_files,
            untracked_truncated=untracked_truncated,
        )

    def build_env_secret_redactor(
        self,
        task_id: str,
    ) -> tuple[Callable[[str], str] | None, str | None]:
        """Build a fail-closed redactor callable for tracked, untracked, and ignored ``.env``.

        Reads ``.env`` / ``.env.*`` sources strictly in memory (using the same pathspec-scoped
        discovery and size/binary/symlink limits as ``diff()``), re-verifies the worktree
        snapshot afterward, and returns ``(redactor_fn, None)`` or ``(None, error_reason)``.
        """
        snap = self.snapshot(task_id)
        resolved_wt = Path(snap.worktree_path)
        env_rules, env_omission = self._collect_env_secrets(resolved_wt)
        snap_after = self.snapshot(task_id)
        if (
            snap_after.branch != snap.branch
            or snap_after.head_commit_sha != snap.head_commit_sha
            or snap_after.fingerprint != snap.fingerprint
            or snap_after.ignored_policy != snap.ignored_policy
        ):
            raise WorkspaceError(
                f"Task worktree for '{snap.task_id}' changed while scanning .env secrets; "
                "refusing to return stale secret rules."
            )
        if env_omission is not None:
            return None, env_omission

        def _redact(text: str) -> str:
            return _redact_with_env_values(text, env_rules)

        return _redact, None
