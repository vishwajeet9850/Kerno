# ADR-0009: Explicit SHA-256-Verified Patch Application (`workspace apply`, Milestone 2, Slice 3)

- **Status:** Accepted
- **Date:** 2026-12-23
- **Deciders:** Kerno Engineering

## Context

With isolated task worktrees (ADR-0007) and read-only patch validation (ADR-0008) in place, Kerno needs a narrow, auditable mechanism for explicitly applying a user-approved patch file inside a task worktree without touching the user's main checkout or executing any commands from the patch.

## Decision

1. **Explicit CLI and manager contract:** Add `GitWorktreeManager.apply(task_id, patch_path, *, expected_sha256, max_patch_bytes=MAX_PATCH_BYTES)` and `autofoundry workspace apply <task_id> --patch <path> --expected-sha256 <digest> [--repo PATH]`. Return a structured `PatchApplyResult` with `checked`, `applied`, `patch_bytes`, `patch_sha256`, `expected_sha256`, `status_lines`, `message`, and redacted `details`. Exit `0` when `applied=True`, and `1` otherwise or on refusal.
2. **Digest-bound bytes & TOCTOU safety:**
   - Require `expected_sha256` to be exactly 64 hexadecimal characters (normalized to lowercase).
   - Read the patch once using ADR-0008's `_read_patch_bytes()` guards (non-empty path, reject symlinks via `is_symlink()`/`lstat`/`O_NOFOLLOW`, reject non-regular files, `samestat` check, bounded `MAX_PATCH_BYTES = 1_048_576` read).
   - Compare the computed SHA-256 digest with `hmac.compare_digest()`; refuse with `WorkspaceError` on mismatch before invoking `git apply`.
   - Keep the verified bytes in memory and pass the exact same byte buffer to both `git apply --check -` and `git apply -` over `stdin` so concurrent edits to the patch file on disk cannot alter what is applied.
3. **Worktree preconditions:** Share `_require_clean_registered_worktree()` with `apply_check()` to require a validated task ID, an existing registered managed worktree under `.autofoundry/worktrees/<task_id>` (never the main checkout), no symlink components along managed paths, and a clean working tree (`git status --porcelain=v1 --untracked-files=all`).
4. **Check-then-apply with Git's safe path rules:**
   - Treat empty or whitespace-only patch content as not applied (`checked=False`, `applied=False`) without invoking `git`.
   - Re-run `git apply --check -` immediately before applying; if it fails, return `checked=False`, `applied=False` without running `git apply -`.
   - Execute only `["apply", "--check", "-"]` and `["apply", "-"]` with `cwd=worktree_path`, `shell=False`, explicit timeout, and redacted output decoding (`errors="replace"`).
   - Never pass `--unsafe-paths` or any LLM-supplied commands, flags, or paths.
5. **Explicitly out of scope for Slice 3:** Running tests or commands from patches, committing changes, merging, pushing, SQLite event correlation, and agent shell/tool access.

## Consequences

- **Positive:** Patches can be applied only inside the targeted clean task worktree and only when their exact bytes match the caller-supplied SHA-256 digest and pass `git apply --check` immediately beforehand. The main checkout stays untouched.
- **Limitation:** `workspace apply` verifies byte identity and Git patch safety rules (rejecting `../` traversal, absolute paths, and `.git` targets), but does not perform semantic code review, secret scanning of patch contents, or sandboxed test execution. It also does not automatically commit or correlate the apply action in `task_events` yet.
