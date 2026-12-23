"""Isolated per-task Git worktree manager (Milestone 2, Slice 1).

Creates, inspects, and safely removes dedicated Git worktrees under
``<repo>/.autofoundry/worktrees/<task_id>`` on branch ``af/<task_id>``.

Scope boundaries:
- Uses explicit ``git`` subprocess argument lists with ``shell=False``.
- Never executes commands, flags, or paths supplied by an LLM.
- Never applies patches, runs dry-runs, merges, pushes, or force-removes.
- Never deletes branches that existed before creation or touches the main worktree.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from autofoundry.errors import WorkspaceError
from autofoundry.security import redact_text

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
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
_MANAGED_DIR_NAME = ".autofoundry"
_WORKTREES_SUBDIR = "worktrees"
_META_SUBDIR = "worktree-meta"
_BRANCH_PREFIX = "af/"
_GIT_TIMEOUT_SECONDS = 30.0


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
    """Manages isolated per-task Git worktrees under ``.autofoundry/worktrees/``."""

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
        """Create a clean isolated worktree and branch ``af/<task_id>`` from HEAD."""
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
                "is not ignored by Git (add '.autofoundry/' to .gitignore)."
            )
        if not self._is_git_ignored(repo_root, meta_path):
            raise WorkspaceError(
                f"Managed metadata path '{meta_path.relative_to(repo_root).as_posix()}' "
                "is not ignored by Git (add '.autofoundry/' to .gitignore)."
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
