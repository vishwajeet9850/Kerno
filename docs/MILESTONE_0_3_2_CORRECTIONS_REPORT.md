# AUTOFOUNDRY — Milestone 0.3.2 Corrections Report

**Scope:** Targeted persistence-concurrency and interruption-hardening follow-up for independent GPT-6 audit findings **`AUD-020`**, **`AUD-021`**, and documentation of the **M1-A Provider Contract Preflight** without introducing real provider adapters, frontend code, Docker execution, new dependencies, or unrelated refactors.

---

## 1. Summary of Findings & Deliverables

| ID / Topic | Title | Severity | Status | Primary Modules / Docs |
| --- | --- | --- | --- | --- |
| `AUD-020` | Prevent Lost Updates to Task Projection Fields | High | Resolved (narrow workflow transition + mandatory complete-snapshot CAS) | `errors.py`, `storage/base.py`, `storage/sqlite.py`, `orchestrator.py`, `docs/ARCHITECTURE.md`, `docs/ROADMAP.md` |
| `AUD-021` | Roll Back SQLite Transactions on `BaseException` | Medium | Resolved (`_transaction()` rolls back & re-raises `BaseException` unmodified) | `storage/sqlite.py`, `docs/ARCHITECTURE.md`, `docs/adr/0003-...md` |
| `M1-A Preflight` | Provider Contract Preflight Requirements | Documentation | Documented (`request_id`, `provider_name`, `model_name`, `agent_result.role`) | `docs/ARCHITECTURE.md`, `docs/PROVIDER_INTEGRATIONS.md`, `docs/ROADMAP.md`, `docs/adr/0004-...md` |

---

## 2. AUD-020 — Prevent Lost Updates to Task Projection Fields

### Caller Inspection
Every caller of `update_task_and_append_event(s)` across the repository was audited:
1. `Orchestrator.transition_task()` (`src/autofoundry/orchestrator.py`) — modifies only workflow fields (`state`, `retry_count`, `updated_at`) and appends one transition/approval event.
2. `Orchestrator.record_agent_result()` (`src/autofoundry/orchestrator.py`) — modifies only workflow fields (`state`, `retry_count`, `updated_at`) when `apply_recommended_transition=True`, appending `[accepted_event, transition_event]`.
3. Test callers in `tests/unit/test_sqlite_store.py` (`test_missing_task_errors_on_update_and_append`, `test_append_event_if_task_matches_preserves_newer_task_fields_and_checks_retry`) and `tests/integration/test_audit_regressions.py` (`test_store_integrity_mismatch_rollback_and_corruption_handling`).

Previously, both orchestrator transition callers built a full `updated_task` copy from an older `TaskRecord` snapshot and wrote all columns (`title`, `description`, `max_retries`, `metadata_json`) back into SQLite even though only `expected_state` and `expected_retry_count` were guarded.

### Field Ownership & Persistence Design
1. **Workflow-Owned Fields (`state`, `retry_count`, `updated_at`):**
   - Added narrow `TaskEventStore.transition_task_and_append_events(task_id, *, expected_state, expected_retry_count, to_state, new_retry_count, updated_at, events)` to [base.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/base.py) and [sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py).
   - Executes inside a single `BEGIN IMMEDIATE` transaction updating **only** `(state, retry_count, updated_at)` where `task_id = ? AND state = ? AND retry_count = ?`, preserving concurrent commits to `title`, `description`, `max_retries`, and `metadata_json`, and appending all events atomically.
   - Reads and returns the merged authoritative `TaskRecord` inside the same transaction; verifies `retry_count <= max_retries` when incrementing retries in case `max_retries` was reduced concurrently (rolling back and raising `RetryLimitExceededError`).
   - Switched both `Orchestrator.transition_task()` and `Orchestrator.record_agent_result()` to use `transition_task_and_append_events(...)`.
2. **Editable Projection Fields (`title`, `description`, `max_retries`, `metadata` + `updated_at`):**
   - Protected `update_task_and_append_events` and `update_task_and_append_event` with **mandatory complete expected-snapshot CAS** (`expected_task: TaskRecord`).
   - SQL `WHERE` clause checks every sanitized projection column (`title`, `description`, `state`, `retry_count`, `max_retries`, `updated_at`, `metadata_json`), plus verifies `created_at` immutability and consistency with optional `expected_state` / `expected_retry_count`.
   - On conflict, raises `ConcurrentModificationError` with `changed_fields` (`src/autofoundry/errors.py`) identifying every diverged column and rolls back zero-event mutations cleanly.

### Concurrency Conflict Semantics
- **Concurrent editable-field edit + workflow transition:** Succeeds cleanly under disjoint ownership. Newer `title`, `description`, `max_retries`, and `metadata` survive the subsequent workflow transition, and events preserve linear `sequence_id` ordering.
- **Concurrent full-projection edits (`expected_task` CAS):** Strict first-writer-wins across the full `TaskRecord` snapshot. If *any* field changed between read and commit—even without a workflow `state`/`retry_count` change—the second writer fails cleanly with `ConcurrentModificationError(changed_fields=...)` and writes zero events.
- **Concurrent workflow transitions:** First-writer-wins on `(expected_state, expected_retry_count)`; stale transitions fail with `ConcurrentModificationError`.

### Regression Evidence (`AUD-020`)
- `tests/integration/test_audit_regressions.py::test_cross_store_workflow_transition_preserves_newer_title_and_metadata`: Two separate `SQLiteTaskEventStore` instances (`store_a`, `store_b`); Worker A reads `PLANNING` snapshot with old title/metadata, Worker B commits new `title` and `metadata`, Worker A completes `ARCHITECT` transition `PLANNING -> IMPLEMENTING`. Verifies final state `IMPLEMENTING`, preserved Worker B `title` and `metadata`, zero lost/duplicated events, exact token count (`75`), and raw `sqlite3` `tasks` / `task_events` table rows.
- `tests/integration/test_audit_regressions.py::test_cross_store_concurrent_full_projection_edits_detect_field_conflicts`: Barrier-synchronized race across two stores modifying `title`/`metadata` vs `description`/`max_retries` from the same `expected_task` snapshot; confirms exactly one winner, one `ConcurrentModificationError` with `changed_fields`, and clean SQLite state.
- `tests/unit/test_sqlite_store.py::test_full_projection_cas_and_narrow_transition_semantics`: Covers full-snapshot conflict detection, `created_at` immutability rejection, and retry-ceiling preservation under concurrent `max_retries` edits.

---

## 3. AUD-021 — Roll Back Transactions on `BaseException`

### Problem & Correction
`SQLiteTaskEventStore._transaction()` previously caught only `Exception`, leaving `conn.in_transaction == True` when `KeyboardInterrupt`, `SystemExit`, or `asyncio.CancelledError` occurred inside a transaction block. Subsequent database operations on that store then failed with SQLite active-transaction errors.

Updated `SQLiteTaskEventStore._transaction()` ([sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py)) to catch `BaseException`:
- If `conn.in_transaction` is true, executes `ROLLBACK;` (guarding only unexpected `sqlite3.Error` during unwind with a warning log so the original exception is never masked).
- Re-raises the exact original `KeyboardInterrupt`, `SystemExit`, `asyncio.CancelledError`, or application exception unmodified without converting interruptions/cancellations into `PersistenceError`.
- Existing operation-boundary mapping (`sqlite3.Error`, `TypeError`, `ValueError` -> `PersistenceError`, while preserving domain errors) remains intact because outer `except` blocks catch `Exception` subclasses, never `BaseException`.

### Regression Evidence (`AUD-021`)
- `tests/unit/test_sqlite_store.py::test_transaction_rolls_back_and_propagates_base_exceptions`: Injects `KeyboardInterrupt` and `asyncio.CancelledError` inside `store._transaction()` after an uncommitted SQL `UPDATE`, plus runs an async task cancelled mid-transaction (`asyncio.run(cancelled_coro())`). Verifies original exceptions propagate, `store._conn.in_transaction` is `False`, partial changes roll back, and subsequent transitions execute cleanly on the same store connection.
- `tests/integration/test_audit_regressions.py::test_store_recovers_cleanly_after_keyboard_interrupt_and_cancelled_error`: Injects `KeyboardInterrupt` and `asyncio.CancelledError` during `Orchestrator.transition_task()` mid-transaction after `UPDATE tasks`, confirms atomic rollback of task state and event log (`in_transaction == False`), and confirms subsequent orchestrator transitions persist cleanly.

---

## 4. M1-A Provider Contract Preflight

Documented in [ARCHITECTURE.md](file:///d:/Projects/New%20folder/docs/ARCHITECTURE.md), [PROVIDER_INTEGRATIONS.md](file:///d:/Projects/New%20folder/docs/PROVIDER_INTEGRATIONS.md), [ROADMAP.md](file:///d:/Projects/New%20folder/docs/ROADMAP.md), and [ADR-0004](file:///d:/Projects/New%20folder/docs/adr/0004-provider-abstraction-and-official-auth-only.md): before enabling real provider adapters in Milestone 1-A, response preflight validation must verify all four invariants against the invoked adapter and request:
- `response.request_id == request.request_id` *(already enforced in `Orchestrator._validate_provider_response`)*
- `response.agent_result.role == request.role` *(already enforced in `Orchestrator._validate_provider_response`)*
- `response.provider_name == invoked_adapter.name` *(required M1-A addition)*
- `response.model_name == invoked_adapter.model_name` *(required M1-A addition)*

---

## 5. Exact Files Modified or Created in Milestone 0.3.2

- `src/autofoundry/errors.py` — Extended `ConcurrentModificationError` with optional `changed_fields` conflict detail.
- `src/autofoundry/storage/base.py` — Added `transition_task_and_append_events` protocol method and required `expected_task` CAS on `update_task_and_append_event(s)`.
- `src/autofoundry/storage/sqlite.py` — Implemented narrow `transition_task_and_append_events`, full expected-snapshot CAS in `update_task_and_append_events`, and `BaseException` rollback in `_transaction()`.
- `src/autofoundry/orchestrator.py` — Switched `transition_task()` and `record_agent_result()` to `transition_task_and_append_events(...)`.
- `tests/unit/test_sqlite_store.py` — Updated snapshot expectations and added `test_full_projection_cas_and_narrow_transition_semantics` and `test_transaction_rolls_back_and_propagates_base_exceptions`.
- `tests/integration/test_audit_regressions.py` — Updated `expected_task` test call and added `test_cross_store_workflow_transition_preserves_newer_title_and_metadata`, `test_cross_store_concurrent_full_projection_edits_detect_field_conflicts`, and `test_store_recovers_cleanly_after_keyboard_interrupt_and_cancelled_error`.
- `docs/ARCHITECTURE.md`, `docs/PROVIDER_INTEGRATIONS.md`, `docs/ROADMAP.md`, `docs/adr/0003-deterministic-state-machine-and-append-only-event-log.md`, `docs/adr/0004-provider-abstraction-and-official-auth-only.md` — Synchronized field ownership, interruption rollback, and M1-A preflight specifications.
- `docs/MILESTONE_0_3_2_CORRECTIONS_REPORT.md` — This corrections report.

---

## 6. Verification Results (Post-Final Edit)

- `.\.venv\Scripts\ruff.exe format --check .` -> exit code `0` (`54 files already formatted`)
- `.\.venv\Scripts\ruff.exe check .` -> exit code `0` (`All checks passed!`)
- `.\.venv\Scripts\pytest.exe -v` -> exit code `0` (`108 passed`, zero failures, zero skips, zero xfails)
- `.\.venv\Scripts\python.exe scripts/verify_foundation.py` -> exit code `0` (`OK: Task 'verify-task-001' verified across restart -> state=COMPLETED, total_events=15`)

---

## 7. Preserved Guarantees & Unresolved Limitations

All Milestone 0.2, 0.3, and 0.3.1 invariants remain preserved (`ApprovalAuthorizer`, full SQLite secret redaction, stage-role locking, unconditional pre-acceptance recommendation validation, `append_event_if_task_matches`, and append-only SQLite event triggers).

Remaining deferred items (unchanged scope):
1. **M1-A Provider Dispatch Lease & Adapter Identity Preflight:** Persisted execution leases (`active_lease_id` / `lease_expires_at` via schema `v2`) and completing `provider_name`/`model_name` response preflight checks remain scoped to Milestone 1-A.
2. **M1-A / M1-B Adapters & Guardrails:** Real provider adapters, `<untrusted_input>` prompt-injection delimiters, payload-size ceilings, forward migrations, UTC normalization, and remote auth remain scoped to Milestone 1-A / 1-B / M3+.
3. **Orchestrator Editable-Field API:** While `TaskEventStore` exposes `update_task_and_append_events(..., expected_task=...)` with full snapshot CAS, a dedicated `Orchestrator` task-editing API/CLI command is deferred until interactive task editing is added.
