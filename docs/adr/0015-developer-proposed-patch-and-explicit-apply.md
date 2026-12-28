# ADR-0015: Developer Proposed Patch & Explicit Task-Correlated Apply (M2 Slice 7, Part 1)

- **Status:** Accepted
- **Date:** 2026-12-28
- **Milestone:** Milestone 2, Slice 7 (Part 1)

## Context

Prior to this slice, `Orchestrator.develop_task()` was strictly proposal-only (returning prose/artifact strings with no structured diff contract), and `GitWorktreeManager.apply()` was a standalone CLI operation uncorrelated with `task_events`. To move toward the Milestone 2 exit gate without granting agents shell/filesystem execution or prematurely adding retry resets or autonomous loops, Kerno needs a bounded, validated way for a `DEVELOPER` `AgentResult` to carry a unified diff and an explicit CLI command that validates, SHA-256-verifies, applies, and audits those exact patch bytes inside the task's registered worktree.

## Decision

1. **Pure Pydantic patch contract (`src/kerno/models.py`):**
   - Add `ProposedPatch` (`frozen=True, extra="forbid"`) with `format: Literal["unified_diff"] = "unified_diff"`, `unified_diff: str`, optional `sha256: str | None = None`, and `compute_sha256()` over exact UTF-8 bytes.
   - Add pure-Python `validate_unified_diff()` rejecting empty/NUL/oversized diffs (`MAX_RESULT_PATCH_BYTES = 65_536`, strictly below `MAX_PATCH_BYTES = 1_048_576`), binary patches, malformed or unbalanced hunks, and unsafe paths (`..`, absolute, drive-prefixed, backslashes, control chars, quoted headers, `.git`). Git symlink (`120000`) and submodule (`160000`) rejection remains authoritative in `GitWorktreeManager.apply()` (ADR-0011).
   - Add optional `proposed_patch: ProposedPatch | None = None` on `AgentResult`, restricted strictly to `AgentRole.DEVELOPER` (enforced in both Pydantic model validation and `validate_agent_result_limits()`).
   - Extend Gemini's flat inline `_AGENT_RESULT_RESPONSE_JSON_SCHEMA` with optional nullable `proposed_patch` (no `$defs`/`$ref`, not in `required`). `OpenAIProvider`, `AnthropicProvider`, `MockProvider`, and the `ProviderAdapter` protocol remain unchanged.
2. **Pre-redaction SHA-256 pinning (`src/kerno/orchestrator.py`):**
   - In `record_agent_result()`, pin `event_payload["proposed_patch"]["sha256"]` to the pre-redaction UTF-8 SHA-256 before `redact_value()` runs.
   - If a patch contains a detectable secret, SQLite and CLI stdout store only `[REDACTED]`, and applying fails closed on SHA-256 mismatch rather than writing `[REDACTED]` into source files.
3. **Explicit CLI-coordinated apply (`src/kerno/cli.py`, `src/kerno/orchestrator.py`):**
   - Keep `models.py` and `orchestrator.py` free of Git/workspace imports.
   - Add `Orchestrator.get_developer_patch_for_apply()` validating `IMPLEMENTING` state, non-agent requester actor, 64-hex `expected_sha256`, latest accepted `ResultStatus.SUCCESS` `DEVELOPER` event in the current `IMPLEMENTING` episode (rejecting stale/superseded or already-applied events), exact stored-vs-pinned-vs-expected digest equality, and `ProposedPatch` schema/size bounds.
   - Add `kerno task apply-patch <task_id> --repo PATH --expected-sha256 SHA256 [--event-id ID] [--actor LABEL]` which closes the DB lock, writes exact UTF-8 patch bytes to a temporary directory outside the repo, calls `GitWorktreeManager.apply_check()` and SHA-256-verified `GitWorktreeManager.apply()`, snapshots the resulting worktree, and persists an immutable non-transition `EventType.PATCH_APPLIED` (`"workspace.patch_applied"`) event via `Orchestrator.record_patch_applied()` with CAS (`expected_state == IMPLEMENTING`, `expected_retry_count`). On concurrent state drift after apply, it fails loudly and never discards worktree contents.
4. **Immutable audit event & integrity reconciliation (`src/kerno/models.py`, `src/kerno/orchestrator.py`):**
   - Add `EventType.PATCH_APPLIED` (`actor="workspace:git_apply"`) and `PatchAppliedPayload` (bounded, redacted, no host filesystem paths, schema remains v1).
   - Extend `check_task_integrity()` to validate `PATCH_APPLIED` state (`IMPLEMENTING -> IMPLEMENTING`), actor, schema/byte limits, duplicate-application prevention, and exact `source_event_id`, `source_request_id`, `patch_sha256`, and unredacted source diff digest match against the latest accepted `DEVELOPER` patch in the same `IMPLEMENTING` episode.

## Explicitly Deferred / Out of Scope

- Retry reset / rollback, automatic retries, Reviewer feedback wiring, diff-aware `review_task()`, merge/push behavior, autonomous shell/tool execution, and the M2 exit-gate acceptance test remain deferred.
- Older binaries without `EventType.PATCH_APPLIED` will reject SQLite DBs containing those events in `_row_to_event()` (same trade-off as ADR-0013).
