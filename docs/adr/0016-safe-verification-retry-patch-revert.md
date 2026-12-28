# ADR-0016: Safe Human-Invoked Verification Retry & Exact Patch Revert (M2 Slice 7, Part 2)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Milestone:** Milestone 2, Slice 7 (Part 2)

## Context

After a Developer patch is applied (`workspace.patch_applied`, ADR-0015) and Docker verification fails (`verification.recorded`, ADR-0013), the task worktree remains dirty with the failed patch. Because `GitWorktreeManager.apply()` requires a clean registered worktree, accepting a replacement patch requires safely undoing the exact applied patch first — without using broad `git reset --hard` or `git clean`, without destroying pre-existing ignored files or user edits, without touching `main`, and while preserving failed patch and verification evidence immutably.

SQLite state updates and Git worktree mutations cannot participate in a single atomic transaction, so the operation order must make partial failures and concurrent state races explicit, detectable, and safely recoverable.

## Decision

1. **Undo strategy — exact `git apply --reverse` only:**
   - Reject `git reset --hard` and `git clean`.
   - Use `GitWorktreeManager.revert_patch_check()` and `revert_patch()`, feeding the exact SHA-256-verified UTF-8 patch bytes over `stdin` (`shell=False`, no `--unsafe-paths`) to `git apply --reverse --check -`, `_inspect_patch_forbidden_modes()` (rejecting `120000`/`160000`), and `git apply --reverse -`.
   - Require the live `GitWorktreeManager.snapshot()` (`ignored_policy="included"`) to match **both** `PATCH_APPLIED.worktree_fingerprint` and `VERIFICATION_RECORDED.worktree_fingerprint` immediately before reversal; refuse on any tracked, staged, untracked, ignored, branch, or `HEAD` drift.
   - Compute a domain-separated `ignored_fingerprint(exclude_paths=extract_unified_diff_paths(diff))` (`kerno-ignored-snapshot-v1`) covering all ignored entries not explicitly referenced by the patch, and assert equality before and after reversal to prove pre-existing ignored files and user data remain untouched.
   - Confirm post-reverse `branch == worktree_branch`, `HEAD == base_commit`, and `git status --porcelain=v1 --untracked-files=all` is empty (clean).

2. **Two-phase intent + atomic completion protocol (schema stays v1):**
   - **Pre-flight (read-only):** Verify `VERIFYING` state, non-agent actor, `retry_count < max_retries`, latest failed/timed-out `VERIFICATION_RECORDED` in the current `VERIFYING` episode, preceding `IMPLEMENTING` `PATCH_APPLIED` + unredacted `SUCCESS` `DEVELOPER` patch (with matching `source_event_id`, `source_request_id`, `patch_sha256`, `patch_bytes`), live snapshot equality, and `revert_patch_check()`.
   - **Phase 1 — Persist Intent (`workspace.patch_revert_requested`):** Append immutable non-transition event (`VERIFYING -> VERIFYING`, `actor="workspace:git_revert"`) via CAS (`append_event_if_task_matches`) pinning `patch_applied_event_id`, `source_event_id`, `verification_event_id`, `patch_sha256`, `expected_worktree_fingerprint`, and `expected_preserved_ignored_fingerprint`.
   - **Phase 2 — Reverse Worktree (outside SQLite lock):** Run `GitWorktreeManager.revert_patch()`.
   - **Phase 3 — Atomic Finalize + Retry Transition:** Single SQLite `BEGIN IMMEDIATE` CAS transaction (`transition_task_and_append_events`) appending `workspace.patch_reverted` (`VERIFYING -> VERIFYING`, `actor="workspace:git_revert"`) and `task.state_transitioned` (`VERIFYING -> IMPLEMENTING`, `retry_scope="verified_patch_retry"`, `retry_count + 1`).

3. **Partial-failure & race recovery:**
   - **Failure before Phase 1:** Zero SQLite or Git mutations.
   - **Crash/error after Phase 1, before Phase 2 completes:** SQLite remains `VERIFYING` with `retry_count` unchanged and open `PATCH_REVERT_REQUESTED`; worktree remains dirty at `expected_worktree_fingerprint`. Re-running `kerno task prepare-retry` resumes Phase 2 without duplicating the intent event.
   - **Crash/error after Phase 2, before Phase 3 commits (SQLite still `VERIFYING`):** Re-running `kerno task prepare-retry` sees the open `PATCH_REVERT_REQUESTED`, verifies the live worktree is clean at `(worktree_branch, base_commit)` with matching `expected_preserved_ignored_fingerprint`, skips re-running `git apply --reverse`, and commits Phase 3 atomically.
   - **Concurrent `retry_count`/`max_retries` drift in `VERIFYING`:** Phase 3 raises `ConcurrentModificationError` or `RetryLimitExceededError` (never exceeding `max_retries`). Re-running `prepare-retry` once budget allows finalizes Phase 3.
   - **Concurrent transition to `IMPLEMENTING`, `CANCELLED`, or `FAILED` during Phase 2:** Phase 3 raises `ConcurrentModificationError` (never double-incrementing `retry_count`). The worktree stays cleanly at `base_commit` with ignored files preserved, `PATCH_REVERT_REQUESTED` records the interrupted revert, and all failed patch/verification evidence remains immutable in SQLite.
   - **Unexpected drift during recovery (matches neither pre-revert nor clean post-revert with preserved ignored files):** Fails closed without modifying the worktree or SQLite.

4. **CLI & integrity coverage:**
   - Add `kerno task prepare-retry <task_id> --repo PATH [--verification-event-id ID] [--actor LABEL] [--reason TEXT]`.
   - Keep `models.py` and `orchestrator.py` independent of Git/workspace/Docker.
   - Block `transition_task()` from spoofing `retry_scope="verified_patch_retry"`.
   - Extend `check_task_integrity()` to validate `PATCH_REVERT_REQUESTED`, `PATCH_REVERTED`, duplicate-revert prevention, and `verified_patch_retry` transition linkage while treating an open `PATCH_REVERT_REQUESTED` (without `PATCH_REVERTED`) as a healthy interrupted-operation state.

## Explicitly Deferred / Out of Scope

- Automatic retries from LLM output, Reviewer feedback wiring, diff-aware `review_task()`, merge/push behavior, real-Docker execution in this local environment (no Docker installed locally), and the full M2 exit-gate acceptance test remain deferred.
- Older binaries without `EventType.PATCH_REVERT_REQUESTED` / `EventType.PATCH_REVERTED` will reject DBs containing those events in `_row_to_event()` (same trade-off as ADR-0013 and ADR-0015).
