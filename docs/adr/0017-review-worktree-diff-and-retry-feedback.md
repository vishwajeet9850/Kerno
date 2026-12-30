# ADR-0017: Bounded Worktree Diff Review & Current-Attempt Retry Feedback (M2 Slice 8)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Milestone:** Milestone 2, Slice 8

## Context

Prior slices added validated Developer patches (`workspace.patch_applied`, ADR-0015) and safe human-invoked verification retries (`workspace.patch_revert_requested` / `workspace.patch_reverted`, ADR-0016). However:

1. `Orchestrator.review_task()` only saw the approved plan and Developer proposal event — not the actual worktree diff.
2. `Orchestrator.develop_task()` did not include current-attempt Reviewer findings or the latest failed verification evidence when retrying in `IMPLEMENTING`.

## Decision

1. **Inward-only diff boundary (`src/kerno/workspace.py`, `src/kerno/models.py`, `src/kerno/cli.py`):**
   - `GitWorktreeManager.diff(task_id, max_bytes=MAX_REVIEW_DIFF_BYTES)` captures a read-only diff (`git --no-optional-locks diff --no-ext-diff --no-textconv --no-color --find-renames HEAD` limited via literal pathspecs after `--name-status -z` filtering) plus safe regular non-symlink UTF-8 untracked text files (skipping `.git`, `.env`, `.env.*` case-insensitively at any depth—including tracked renames/copies involving them—plus symlinks, binary files, and untracked files over the safe redaction size cap), learns redaction rules in memory from tracked `.env` / `.env.*` files (`HEAD`, index, and live worktree), untracked `.env` / `.env.*` files (`git ls-files --others --exclude-standard -z`), and ignored `.env` / `.env.*` files (`git ls-files --others --ignored --exclude-standard -z` scoped by pathspecs so ordinary ignored files are not enumerated or read), never sending their contents and failing closed by omitting the diff if any source exceeds scan limits, is binary/non-regular/symlink, or cannot be read, including short and numeric values for sensitive key names so copied secrets and low-similarity renames are redacted **before** UTF-8-safe byte truncation (`16_384` bytes), re-verifies the worktree fingerprint afterward, and omits host filesystem paths.
   - `WorktreeDiff.to_context()` returns a pure Pydantic v2 `WorktreeDiffContext` (`frozen=True, extra="forbid"`) passed from `kerno task review --repo` into `Orchestrator.review_task(worktree_diff=...)`.
   - `models.py` and `orchestrator.py` remain free of Git, subprocess, and workspace imports.

2. **Untrusted framing & byte-limit enforcement (`src/kerno/orchestrator.py`):**
   - All diff metadata, diff text, untracked file paths, Reviewer feedback, and verification excerpts are redacted and enclosed inside `<untrusted_input>` via `wrap_untrusted_input()` (escaping embedded wrapper tag variants).
   - `review_task()` without `worktree_diff` remains backward-compatible and proposal-only.
   - Both `develop_task()` and `review_task()` call `_preflight_request_limits()` before mutating workflow state or dispatching a provider request.

3. **Current-attempt-only retry feedback (`Orchestrator.get_current_retry_feedback()`):**
   - Returns `(reviewer_feedback_event, failed_verification_event)` strictly from the attempt immediately preceding the current `IMPLEMENTING` episode (bounded to `8_192` and `12_288` UTF-8 bytes respectively, with explicit truncation markers).
   - Includes a `REVIEWER` result only when accepted (`AGENT_RESULT_RECORDED`, `from_state=REVIEWING`) with `status in {"changes_requested", "blocked"}` or `status == "success"` with non-empty `findings`. Rejected or `FAILED` results clear prior feedback.
   - Includes only the latest failed/timed-out `VERIFICATION_RECORDED` (`actor="verifier:docker"`) from the preceding `VERIFYING` episode; a newer passing verification clears it.
   - Entering `REVIEWING`, re-planning (`PLANNING`), or approving a new plan clears stale feedback from earlier attempts.
   - On `REVIEWING -> IMPLEMENTING`, prior verification failures are cleared so Attempt 2 review feedback never drags along Attempt 1 verification failures.

4. **Security & non-goals:**
   - No automatic merges, pushes, shell execution, or auto-retries.
   - Real Docker execution is not claimed by offline mock-provider tests.
