# ADR-0014: Human Approval for Verified Workspace Changes (Milestone 2, Slice 6)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Deciders:** Kerno Engineering

## Context

Milestone 2 Slices 1–5 established isolated per-task Git worktrees (`kerno/<task_id>`), read-only patch checks, SHA-256-verified patch application (rejecting symlinks and submodules), non-root Docker verification (`pytest`, `ruff check`, `ruff format --check`), and immutable `VERIFICATION_RECORDED` evidence events in `VERIFYING`. Before Kerno ever executes merges, pushes, or destructive operations, a human operator needs an explicit, auditable approval/rejection gate tied to passing, non-stale verification evidence.

## Decision

1. **Minimal state-machine extension (`src/kerno/state_machine.py`):**
   - Allow `VERIFYING -> AWAITING_APPROVAL` to pause a verified task for human sign-off.
   - Allow `AWAITING_APPROVAL -> COMPLETED` strictly through `Orchestrator.approve_verified_changes()` (guarded in `transition_task()`, `approve_task()`, and `reject_task()`, which also cannot exit a verified-scoped `AWAITING_APPROVAL` pause).
   - Add optional keyword `consumes_retry: bool = False` on `WorkflowStateMachine.validate_transition()` so rejecting verified workspace changes back to `IMPLEMENTING` enforces `max_retries` and increments `retry_count` through the state machine without affecting plan approvals (`AWAITING_APPROVAL -> IMPLEMENTING` with `APPROVAL_GRANTED`).
2. **Explicit 2-step verified approval/rejection workflow (`src/kerno/orchestrator.py`):**
   - **`request_verified_approval(task_id, *, verification_event_id=None, actor="human", reason="", live_branch, live_head_commit, live_worktree_fingerprint)`:**
     - Requires `task.state == VERIFYING`.
     - Requires a valid `VERIFICATION_RECORDED` event (valid `VerificationResultPayload` within byte limits, `actor == "verifier:docker"`, `passed is True`, `timed_out is False`, non-empty `head_commit`, 64-hex `worktree_fingerprint`, and `worktree_ignored_policy == "included"`) that is the **latest** `VERIFICATION_RECORDED` event in the current `VERIFYING` episode.
     - Rejects missing, failed, timed-out, legacy (unfingerprinted), or stale verification (including a passing event superseded by a newer verification run in the same episode, a passing event from a prior `VERIFYING` cycle, or a mismatched `verification_event_id`).
     - Always requires live `worktree_branch`, `head_commit`, and `worktree_fingerprint` from `GitWorktreeManager.snapshot()` and verifies exact equality with the recorded verification event.
     - Atomically transitions `VERIFYING -> AWAITING_APPROVAL` via CAS (`transition_task_and_append_events`) with `approval_scope="verified_workspace_changes"`, `verification_event_id`, `verification_id`, `worktree_branch`, `head_commit`, `worktree_fingerprint`, and `worktree_ignored_policy` in the transition payload.
   - **`approve_verified_changes(task_id, *, verification_event_id=None, actor="human", reason="", approval_token=None, live_branch, live_head_commit, live_worktree_fingerprint)`:**
     - Requires `task.state == AWAITING_APPROVAL` entered via `approval_scope="verified_workspace_changes"`.
     - Enforces `ApprovalAuthorizer.authorize_approval()` (rejecting LLM, agent, and orchestrator actor labels).
     - Re-validates the pinned `VERIFICATION_RECORDED` event (still latest in the preceding `VERIFYING` episode, valid schema/limits, `actor="verifier:docker"`, `passed=True`, `timed_out=False`, matching fingerprint/ignored policy) and verifies the pinned approval-request metadata matches both the verification event and the live `GitWorktreeManager.snapshot()`.
     - Atomically transitions `AWAITING_APPROVAL -> COMPLETED` via CAS with `EventType.APPROVAL_GRANTED`, `principal_id`, `auth_method`, `approval_scope`, and pinned verification/snapshot metadata.
   - **`reject_verified_changes(task_id, *, actor="human", reason="", return_to_implementing=False, approval_token=None)`:**
     - Requires `task.state == AWAITING_APPROVAL` entered via `approval_scope="verified_workspace_changes"`.
     - Enforces `ApprovalAuthorizer.authorize_approval()`.
     - Atomically transitions via CAS with `EventType.APPROVAL_REJECTED` to `CANCELLED` (retry count unchanged) or to `IMPLEMENTING` (`consumes_retry=True`, bounded by `max_retries`).
     - Never modifies, removes, commits, merges, or pushes the task worktree or main checkout.
3. **Deterministic worktree snapshot & ignored-file policy (`src/kerno/workspace.py`, `src/kerno/verify.py`, `src/kerno/models.py`):**
   - `GitWorktreeManager.snapshot(task_id)` computes a read-only, domain-separated SHA-256 fingerprint (`kerno-worktree-snapshot-v1`) covering:
     - `branch` (named branch required; detached `HEAD` refused) and `head_commit_sha`.
     - Raw bytes of `git --no-optional-locks status --porcelain=v2 -z --untracked-files=all --ignored=matching` (capturing staged vs. unstaged state, index modes, renames, conflicts, untracked paths, and ignored paths).
     - Every filesystem entry inside the task worktree except the root-level `.git` gitdir pointer file (nested `.git` entries are included), sorted canonically without following symlinks: directory entries, symlink paths + raw link targets, and regular-file paths + POSIX executable bit (on POSIX; constant `win` tag on Windows while Git index mode changes are still caught by `porcelain=v2`) + byte size + streamed SHA-256 of raw file bytes (enforcing `O_NOFOLLOW`/`samestat` and failing closed on special files, symlinked root `.git`, >`50_000` entries, or >`512 MiB` total bytes).
   - **Ignored-file policy: `included` (`WORKTREE_IGNORED_POLICY = "included"`).**
     - `DockerVerifier.verify_suite()` bind-mounts the entire task worktree read-only at `/workspace`; Python and `pytest` can read pre-existing ignored files (for example `.env`, ignored `conftest.py`, local settings, or existing `__pycache__/*.pyc` files) regardless of `.gitignore`.
     - Because verification runs read-only with `PYTHONDONTWRITEBYTECODE=1`, `-p no:cacheprovider`, and `ruff --no-cache`, verification itself writes no cache files into the worktree.
     - Therefore, ignored files present and unchanged between verification and approval do **not** cause false staleness, while adding, modifying, deleting, or retargeting **any** ignored file (or hiding a tracked edit via `.gitignore` / `assume-unchanged`) invalidates verification and causes both `request-approval` and `approve-verified` to reject.
   - `DockerVerifier.verify_suite()` snapshots the worktree before and after running Docker and raises `WorkspaceError` without returning a result if the worktree changes during verification.
   - `VerificationResultPayload` keeps `worktree_fingerprint` and `worktree_ignored_policy` optional (`None` together) so legacy M2 Slice 5 events remain readable by `check_task_integrity()`, while Slice 6 `request_verified_approval()` and `approve_verified_changes()` fail closed if either field is missing.
4. **Integrity reconciliation (`check_task_integrity()`):**
   - Permit `APPROVAL_GRANTED` with `AWAITING_APPROVAL -> COMPLETED` only when `payload["approval_scope"] == "verified_workspace_changes"`, `verification_event_id` is a non-empty string, `worktree_fingerprint` is a 64-character lowercase hex SHA-256, and `worktree_ignored_policy == "included"`.
   - Permit `APPROVAL_REJECTED` with `AWAITING_APPROVAL -> IMPLEMENTING` only when `payload["approval_scope"] == "verified_workspace_changes"`, counting it as a retry transition (`derived_retry_count += 1`).
5. **CLI surface (`src/kerno/cli.py`):**
   - Add `kerno task request-approval` (`--repo` required), `kerno task approve-verified` (`--repo` required), and `kerno task reject-verified` (does not require `--repo`, so stale or broken tasks can always be rejected).
   - Keep `orchestrator.py` decoupled from `workspace.py` (inward-only dependencies): the CLI reads live worktree metadata via `GitWorktreeManager.snapshot()` and passes plain strings into `Orchestrator`.
6. **Security boundary:**
   - Continues using `TrustedLocalUserAuthorizer` (`trusted_local_cli_unauthenticated`) for local CLI invocations; this is actor-label separation, not cryptographic authentication.
   - No LLM output, command, or proposal can approve, reject, merge, push, or trigger destructive actions.

## Consequences

- **Positive:** Verified workspace changes require explicit human sign-off pinned to a passing, non-stale `VERIFICATION_RECORDED` event and an exact worktree content/state snapshot (tracked, staged, untracked, and ignored files, modes, and symlinks); mid-verification edits cannot yield a passing result; repeated and concurrent calls are blocked deterministically via state checks and SQLite CAS; rejection leaves both worktree and `main` untouched; schema remains v1.
- **Limitations (deferred):**
  - On Windows, NTFS does not preserve POSIX execute bits on untracked/ignored files; Git index mode changes (`100644 <-> 100755`) are still detected via `porcelain=v2`, while local non-Git `chmod` behavior applies on POSIX hosts.
  - Because `ignored_policy="included"` hashes all ignored entries, modifying an ignored cache/editor file inside the task worktree outside Kerno's read-only verifier invalidates verification (conservative fail-closed behavior; re-run verification to refresh evidence). Worktrees exceeding `50_000` entries or `512 MiB` fail closed during snapshotting.
  - Real user authentication/RBAC, HTTP API/UI approval endpoints, and guarded merge/push execution remain deferred to later milestones.
