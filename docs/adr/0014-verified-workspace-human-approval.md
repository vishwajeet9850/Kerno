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
   - **`request_verified_approval(task_id, *, verification_event_id=None, actor="human", reason="", live_branch=None, live_head_commit=None)`:**
     - Requires `task.state == VERIFYING`.
     - Requires a valid `VERIFICATION_RECORDED` event (valid `VerificationResultPayload` within byte limits, `actor == "verifier:docker"`, `passed is True`, `timed_out is False`) that is the **latest** `VERIFICATION_RECORDED` event in the current `VERIFYING` episode.
     - Rejects missing, failed, timed-out, or stale verification (including a passing event superseded by a newer verification run in the same episode, a passing event from a prior `VERIFYING` cycle, or a mismatched `verification_event_id`).
     - When `live_branch` / `live_head_commit` are provided (e.g. via CLI `--repo`), verifies the task worktree still matches the verified `worktree_branch` and `head_commit`.
     - Atomically transitions `VERIFYING -> AWAITING_APPROVAL` via CAS (`transition_task_and_append_events`) with `approval_scope="verified_workspace_changes"`, `verification_event_id`, `verification_id`, `worktree_branch`, and `head_commit` in the transition payload.
   - **`approve_verified_changes(task_id, *, verification_event_id=None, actor="human", reason="", approval_token=None, live_branch=None, live_head_commit=None)`:**
     - Requires `task.state == AWAITING_APPROVAL` entered via `approval_scope="verified_workspace_changes"`.
     - Enforces `ApprovalAuthorizer.authorize_approval()` (rejecting LLM, agent, and orchestrator actor labels).
     - Re-validates the pinned `VERIFICATION_RECORDED` event (still latest in the preceding `VERIFYING` episode, valid schema/limits, `actor="verifier:docker"`, `passed=True`, `timed_out=False`) and optional live worktree branch/`HEAD`.
     - Atomically transitions `AWAITING_APPROVAL -> COMPLETED` via CAS with `EventType.APPROVAL_GRANTED`, `principal_id`, `auth_method`, `approval_scope`, and pinned verification metadata.
   - **`reject_verified_changes(task_id, *, actor="human", reason="", return_to_implementing=False, approval_token=None)`:**
     - Requires `task.state == AWAITING_APPROVAL` entered via `approval_scope="verified_workspace_changes"`.
     - Enforces `ApprovalAuthorizer.authorize_approval()`.
     - Atomically transitions via CAS with `EventType.APPROVAL_REJECTED` to `CANCELLED` (retry count unchanged) or to `IMPLEMENTING` (`consumes_retry=True`, bounded by `max_retries`).
     - Never modifies, removes, commits, merges, or pushes the task worktree or main checkout.
3. **Integrity reconciliation (`check_task_integrity()`):**
   - Permit `APPROVAL_GRANTED` with `AWAITING_APPROVAL -> COMPLETED` only when `payload["approval_scope"] == "verified_workspace_changes"` and `verification_event_id` is a non-empty string.
   - Permit `APPROVAL_REJECTED` with `AWAITING_APPROVAL -> IMPLEMENTING` only when `payload["approval_scope"] == "verified_workspace_changes"`, counting it as a retry transition (`derived_retry_count += 1`).
4. **CLI surface (`src/kerno/cli.py`):**
   - Add `kerno task request-approval`, `kerno task approve-verified`, and `kerno task reject-verified`.
   - Keep `orchestrator.py` decoupled from `workspace.py` (inward-only dependencies): the CLI reads optional live worktree metadata via `GitWorktreeManager.status()` when `--repo` is supplied (requiring a named branch and valid `HEAD`) and passes plain strings into `Orchestrator`.
5. **Security boundary:**
   - Continues using `TrustedLocalUserAuthorizer` (`trusted_local_cli_unauthenticated`) for local CLI invocations; this is actor-label separation, not cryptographic authentication.
   - No LLM output, command, or proposal can approve, reject, merge, push, or trigger destructive actions.

## Consequences

- **Positive:** Verified workspace changes require explicit human sign-off pinned to a passing, non-stale `VERIFICATION_RECORDED` event; repeated and concurrent calls are blocked deterministically via state checks and SQLite CAS; rejection leaves both worktree and `main` untouched; schema remains v1.
- **Limitations (deferred):**
  - Uncommitted file-content edits inside a dirty worktree after verification are not fingerprinted by `VerificationResultPayload` (only `worktree_branch` and `head_commit` are checked when `--repo` is supplied).
  - Real user authentication/RBAC, HTTP API/UI approval endpoints, and guarded merge/push execution remain deferred to later milestones.
