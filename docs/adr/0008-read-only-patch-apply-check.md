# ADR-0008: Read-Only Patch Validation (`workspace apply-check`, Milestone 2, Slice 2)

- **Status:** Accepted
- **Date:** 2026-12-23
- **Deciders:** Kerno Engineering

## Context

Building on ADR-0007's isolated per-task Git worktree boundary, Kerno needs a safe way to check whether a proposed unified diff applies cleanly to a task worktree before any future slice introduces patch application or verification execution.

## Decision

1. **Read-only CLI and manager contract:** Add `GitWorktreeManager.apply_check(task_id, patch_path, *, max_patch_bytes=MAX_PATCH_BYTES)` and `autofoundry workspace apply-check <task_id> --patch <path> [--repo PATH]`. Return a structured `PatchCheckResult` with `applied=False`, `valid=True|False`, SHA-256 digest, byte count, and redacted diagnostic details. Exit `0` when valid and `1` when invalid or refused.
2. **Worktree preconditions:** Require a validated task ID, an existing registered managed worktree under `.autofoundry/worktrees/<task_id>` (never the main worktree), no symlink components along managed paths, and a clean working tree (`git status --porcelain=v1 --untracked-files=all`).
3. **Patch file read as data with strict guards:**
   - Reject empty paths, symlinks (`Path.is_symlink()` and `stat.S_ISLNK` on `lstat`, plus `O_NOFOLLOW` where available), and non-regular files (directories, FIFOs, devices).
   - Verify `os.path.samestat(lstat, fstat)` after opening to guard against replacement races between inspection and read.
   - Enforce a documented maximum size of `MAX_PATCH_BYTES = 1_048_576` bytes (1 MiB) using both stat checks and bounded chunked reads (`max_bytes + 1`).
   - Treat empty or whitespace-only patch content as invalid (`valid=False`) without invoking `git`.
4. **Safe Git invocation:**
   - Pass patch bytes strictly over standard input to `git apply --check -` with `cwd=worktree_path`, `shell=False`, explicit timeout, and redacted output decoding (`errors="replace"`).
   - Never pass `--unsafe-paths` or any LLM-generated commands, flags, or paths; rely on Git's built-in safe path checks (rejecting path traversal, absolute paths, and `.git` targets).
5. **Explicitly out of scope for Slice 2:** Applying patches, running tests or commands from patches, SQLite event correlation, merging, pushing, and agent shell/tool access.

## Consequences

- **Positive:** Valid and invalid patches can be checked safely without mutating the task worktree, branch, or main checkout, and without passing user-supplied patch paths directly as Git arguments.
- **Limitation:** `apply-check` validates patch applicability against the current clean worktree snapshot only; it does not evaluate semantic correctness, security of patch contents, or test outcomes. Symlink checks apply to the patch path itself rather than every OS parent directory (to avoid false positives on platforms where `/var` is a symlink).
