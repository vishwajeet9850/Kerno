# AUTOFOUNDRY — Milestone 0.3.1 Corrections Report

**Scope:** Targeted follow-up hardening for independent GPT-6 audit findings **`AUD-018`** and **`AUD-019`** without adding real provider integrations, frontend code, Docker runtime, or unrelated architectural changes.

---

## 1. Summary of Findings & Resolutions

| ID | Title | Severity | Status | Primary Modules |
| --- | --- | --- | --- | --- |
| `AUD-018` | Atomic Compare-and-Append for Agent Results (+ Dispatch Race Analysis) | High | Resolved (storage & orchestrator compare-and-append implemented; M1-A execution-lease design documented) | `storage/base.py`, `storage/sqlite.py`, `orchestrator.py`, `docs/ARCHITECTURE.md`, `docs/ROADMAP.md` |
| `AUD-019` | Validate Recommendations Before Acceptance | Medium | Resolved (unconditional pre-acceptance validation across `apply_recommended_transition=True/False`) | `orchestrator.py`, `docs/ARCHITECTURE.md` |

---

## 2. AUD-018 — Atomic Compare-and-Append for Agent Results

### Problem
`Orchestrator.record_agent_result()` validated stage-role alignment against an in-memory `TaskRecord` snapshot, then called unguarded `TaskEventStore.append_event()` when `apply_recommended_transition=False` (or when `recommended_next_state=None`) and when recording `AGENT_RESULT_REJECTED`. Similarly, `Orchestrator.execute_provider_step()` called unguarded `append_event()` for `PROVIDER_REQUESTED` and `PROVIDER_FAILED`.

Between snapshot validation and event insertion, another worker on a separate SQLite connection could advance `state` or increment `retry_count`. Without an atomic state/retry predicate on event insertion, a stale `PLANNING` result could be accepted after the task had already transitioned to `IMPLEMENTING`, or a rejected/failed event could carry stale `from_state`/`to_state` metadata.

### Implemented Correction
1. **Protocol Extension (`src/autofoundry/storage/base.py`):**
   - Added `TaskEventStore.append_event_if_task_matches(self, event: TaskEvent, *, expected_state: WorkflowState, expected_retry_count: int) -> TaskEvent`.
2. **SQLite `BEGIN IMMEDIATE` Implementation (`src/autofoundry/storage/sqlite.py`):**
   - Implemented `SQLiteTaskEventStore.append_event_if_task_matches` inside a single `BEGIN IMMEDIATE` transaction (`self._transaction()`).
   - Queries `SELECT state, retry_count FROM tasks WHERE task_id = ?`.
   - Raises `TaskNotFoundError` if the task row does not exist.
   - Raises `ConcurrentModificationError` if `(actual_state, actual_retry) != (expected_state.value, expected_retry_count)`.
   - Calls `self._insert_event(conn, event)` (preserving secret redaction across `actor` and `payload_json`, UUID duplicate protection, task-ID match checking, and append-only triggers).
   - **No Task Row Overwrite:** Does not execute `UPDATE tasks`, guaranteeing that newer non-state task attributes (`title`, `description`, `metadata`, `updated_at`) committed concurrently are preserved untouched.
3. **Orchestrator Enforcement (`src/autofoundry/orchestrator.py`):**
   - `record_agent_result()` now uses `append_event_if_task_matches(..., expected_state=task.state, expected_retry_count=task.retry_count)` for:
     - accepted agent results when no workflow transition is applied (`AGENT_RESULT_RECORDED`); and
     - rejected agent results (`AGENT_RESULT_REJECTED`), preventing misleading stale `from_state`/`to_state` entries from being persisted after a concurrent state transition.
   - Accepted agent results that *do* apply a valid transition continue using atomic `update_task_and_append_events(..., expected_state=task.state, expected_retry_count=task.retry_count)`.
   - `execute_provider_step()` uses `append_event_if_task_matches` before calling `provider.execute()` for `PROVIDER_REQUESTED`, blocking already-stale dispatches. On provider failure (`PROVIDER_FAILED`), it attempts `append_event_if_task_matches` first and, if `ConcurrentModificationError` occurs because another worker changed state while the external call was in flight, falls back to `append_event` with `from_state=None`, `to_state=None`, and `"dispatched_from_state": task.state.value` in payload so failure telemetry is preserved without false state-header claims.

### Verification Evidence (Cross-Store Concurrency & Raw SQLite Inspection)
- `tests/unit/test_sqlite_store.py::test_append_event_if_task_matches_preserves_newer_task_fields_and_checks_retry`: verifies event insertion succeeds when state and retry match, raises `ConcurrentModificationError` on retry/state mismatch, and leaves newer `tasks` fields (`title`, `description`, `metadata`, `updated_at`) unmodified.
- `tests/integration/test_audit_regressions.py::test_cross_store_concurrency_blocks_stale_agent_result_in_planning`: spawns two separate `SQLiteTaskEventStore` + `Orchestrator` instances using `threading.Barrier` / `threading.Event` synchronization; proves that after Worker B transitions the task from `PLANNING` to `IMPLEMENTING`, Worker A's validated `PLANNING`/`ARCHITECT` non-transition result raises `ConcurrentModificationError`, adds zero events, and leaves raw SQLite `tasks` and `task_events` tables intact.
- `tests/integration/test_audit_regressions.py::test_cross_store_concurrency_blocks_stale_rejected_event_from_and_to_states`: proves with two separate stores that an invalid `PLANNING` result blocked concurrently by `PLANNING -> IMPLEMENTING` raises `ConcurrentModificationError` rather than writing a stale `AGENT_RESULT_REJECTED` event.

---

## 3. Provider-Dispatch Concurrency Analysis & M1-A Execution-Claim / Lease Design

Checking stage alignment and calling `append_event_if_task_matches` for `PROVIDER_REQUESTED` before `provider.execute(request)` prevents dispatching from an *already-stale* snapshot, **but does not make external provider execution atomic**:
- Outbound HTTP API calls cannot participate in a SQLite `BEGIN IMMEDIATE` transaction.
- Between committing `PROVIDER_REQUESTED` and completing `provider.execute()`, two workers can concurrently read/pass dispatch checks (causing duplicate paid API calls), or a concurrent worker/operator can advance or cancel the task mid-flight before the response arrives.

**Proposed M1-A Execution-Claim / Lease Boundary (`docs/ARCHITECTURE.md`, `docs/ROADMAP.md`):**
1. Add task lease columns (`active_lease_id`, `lease_owner`, `lease_expires_at`) via the M1-A forward `schema_migrations` (`v1 -> v2`) runner.
2. Acquire the lease atomically inside the same `BEGIN IMMEDIATE` transaction that logs `PROVIDER_REQUESTED`, succeeding only when `state` matches the expected active stage and `(active_lease_id IS NULL OR lease_expires_at < utc_now())`.
3. Bound `request.timeout_seconds <= lease_ttl` so stalled or crashed workers relinquish claims predictably without splitting active ownership.
4. Fence completion/failure persistence against `(task_id, active_lease_id, expected_state, expected_retry_count)` and release the lease atomically upon result acceptance, provider failure, cancellation, or timeout expiration.

---

## 4. AUD-019 — Validate Recommendations Before Acceptance

### Problem
Previously, `Orchestrator.record_agent_result()` only executed `_validate_agent_recommendation(task, result)` and `_state_machine.validate_transition(task, result.recommended_next_state)` when `apply_recommended_transition=True`. Submitting an invalid `recommended_next_state` (such as `ARCHITECT` recommending `COMPLETED` from `PLANNING`, wrong-status transitions, or retry-ceiling violations) with `apply_recommended_transition=False` still emitted `AGENT_RESULT_RECORDED` and added the submission's `TokenUsage` to `get_task_token_usage()`.

### Implemented Correction
1. **Unconditional Validation (`src/autofoundry/orchestrator.py`):**
   - Removed `apply_recommended_transition` from the validation guard in `record_agent_result()`.
   - Whenever `result.recommended_next_state is not None`, both `_validate_agent_recommendation(task, result)` (role/status compatibility) and `_state_machine.validate_transition(task, result.recommended_next_state)` (workflow legality and retry ceiling) execute unconditionally *before* any acceptance decision.
   - Invalid recommendations raise the underlying validation error (`InvalidStateTransitionError` or `RetryLimitExceededError`) after atomically recording `AGENT_RESULT_REJECTED` (if the snapshot still matches). Neither `AGENT_RESULT_RECORDED` nor accepted `TokenUsage` is ever recorded for invalid recommendations.
   - `apply_recommended_transition` now governs strictly whether a **validated** recommendation also transitions `tasks.state` (`update_task_and_append_events`) or records only an accepted `AGENT_RESULT_RECORDED` event (`append_event_if_task_matches`).
2. **Design Choice vs. Separate Raw-Suggestion Event:**
   - Retained strict rejection (`AGENT_RESULT_REJECTED`) rather than introducing a separate "unvalidated suggestion" event type so `AGENT_RESULT_RECORDED` maintains a clean invariant: every recorded agent result satisfies role, status, and workflow legality constraints, while rejected submissions retain diagnostic audit details (`rejection_reason`, `recommended_next_state`, sanitized summary/metadata) inside `AGENT_RESULT_REJECTED`.

### Verification Evidence
- `tests/integration/test_audit_regressions.py::test_invalid_recommendations_rejected_for_both_apply_flags`: 8 parametrized test cases covering both `apply_recommended_transition=True` and `apply_recommended_transition=False` across:
  - `PLANNING` + `ARCHITECT` + `SUCCESS` -> `COMPLETED` (`InvalidStateTransitionError`)
  - `PLANNING` + `ARCHITECT` + `SUCCESS` -> `VERIFYING` (`InvalidStateTransitionError`)
  - `REVIEWING` + `REVIEWER` + `SUCCESS` -> `IMPLEMENTING` (`InvalidStateTransitionError`)
  - `REVIEWING` + `REVIEWER` + `CHANGES_REQUESTED` -> `IMPLEMENTING` at `retry_count == max_retries` (`RetryLimitExceededError`)
  Verifies zero `AGENT_RESULT_RECORDED` events, exact `AGENT_RESULT_REJECTED` emission, unchanged task state, and `get_task_token_usage()` remaining zero (`0` input, `0` output).
- `tests/integration/test_audit_regressions.py::test_valid_recommendation_with_apply_false_records_accepted_without_transition`: verifies valid `ARCHITECT` recommendation `PLANNING -> IMPLEMENTING` with `apply_recommended_transition=False` records `AGENT_RESULT_RECORDED`, leaves `tasks.state == PLANNING`, updates token usage, and preserves monotonic `sequence_id` ordering in raw SQLite `task_events`.

---

## 5. Exact Files Modified or Created in Milestone 0.3.1

- `src/autofoundry/storage/base.py` — Added `append_event_if_task_matches` to `TaskEventStore` protocol.
- `src/autofoundry/storage/sqlite.py` — Implemented atomic `BEGIN IMMEDIATE` `append_event_if_task_matches` without modifying the `tasks` row.
- `src/autofoundry/orchestrator.py` — Wired `append_event_if_task_matches` into non-transition accepted results, rejected results, and pre-dispatch/failure logging; validated all non-null `recommended_next_state` unconditionally before acceptance.
- `tests/unit/test_sqlite_store.py` — Added unit regression test `test_append_event_if_task_matches_preserves_newer_task_fields_and_checks_retry`.
- `tests/integration/test_audit_regressions.py` — Added deterministic cross-store concurrency tests (`test_cross_store_concurrency_blocks_stale_agent_result_in_planning`, `test_cross_store_concurrency_blocks_stale_rejected_event_from_and_to_states`), 8 parametrized `AUD-019` rejection tests, and raw SQLite table/ordering checks.
- `docs/ARCHITECTURE.md` — Documented `append_event_if_task_matches`, unconditional recommendation validation, and the M1-A execution-claim / lease architecture.
- `docs/ROADMAP.md` — Added Milestone 0.3.1 tracking and M1-A execution-lease deliverable.
- `docs/MILESTONE_0_3_1_CORRECTIONS_REPORT.md` — This corrections report.

---

## 6. Preserved Invariants & Regression Verification Results

All Milestone 0.2 and Milestone 0.3 invariants remain preserved:
- `ApprovalAuthorizer` / `TrustedLocalUserAuthorizer` boundary and blocking of `AgentRole.HUMAN` in `AgentResult`
- Pattern-based secret redaction at the SQLite persistence boundary and logging filter
- CAS state transitions (`update_task_and_append_events`) with atomic accepted-result + transition commit
- Strict active stage-role mapping (`PLANNING->ARCHITECT`, `IMPLEMENTING->DEVELOPER`, `REVIEWING->REVIEWER`, `VERIFYING->VERIFIER`)
- SQLite append-only event triggers blocking `UPDATE`/`DELETE` on `task_events`
- Provider-independent architecture and strict `M1-A` / `M1-B` safety gate

### Executed Verification Commands (Post-Edit)
- `.\.venv\Scripts\ruff.exe format --check .` -> exit code `0` (`53 files already formatted`)
- `.\.venv\Scripts\ruff.exe check .` -> exit code `0` (`All checks passed!`)
- `.\.venv\Scripts\pytest.exe -v` -> exit code `0` (`103 passed`, zero failures, zero skips, zero xfails)
- `.\.venv\Scripts\python.exe scripts/verify_foundation.py` -> exit code `0` (`OK: Task 'verify-task-001' verified across restart -> state=COMPLETED, total_events=15`)

---

## 7. Unresolved / Deferred Limitations

1. **External Dispatch Serialization (`M1-A`):** Until `schema_migrations` (`v2`) introduces `active_lease_id` / `lease_expires_at`, concurrent workers invoking `execute_provider_step()` on the same SQLite database can both pass pre-dispatch checks and initiate overlapping outbound API calls before committing completion (the second writer is fenced at state/event persistence, not before the external HTTP request).
2. **Local Approval Trust Boundary (`M3+` / `M4`):** CLI approvals still use `TrustedLocalUserAuthorizer`; real user authentication and cryptographic RBAC are deferred until control-plane API authentication.
3. **Real Providers & Prompt Safety (`M1-A` / `M1-B`):** Live vendor adapters, `<untrusted_input>` delimiting, payload-size enforcement, async/streaming adapters, forward SQLite migrations, and UTC normalization remain scoped to Milestone 1-A and 1-B.
4. **Secret Redaction Coverage:** Pattern-based detection cannot identify arbitrary unprefixed high-entropy secrets outside configured key prefixes and assignment/URI/header forms.
