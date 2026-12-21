# AUTOFOUNDRY — Milestone 0.3.3 Corrections Report

**Scope:** Targeted persistence field-ownership enforcement for **`AUD-022`**, closing the loophole that allowed `update_task_and_append_event(s)` to mutate workflow-owned columns (`state`, `retry_count`) or violate the `retry_count <= max_retries` invariant. No real provider adapters, frontend code, Docker execution, new dependencies, or unrelated refactors are included.

---

## 1. Summary of Findings & Deliverables

| ID | Title | Severity | Status | Primary Modules / Docs |
| --- | --- | --- | --- | --- |
| `AUD-022` | Enforce Strict Field Ownership & Retry-Budget Invariant in Projection Updates | High | Resolved | `storage/base.py`, `storage/sqlite.py`, `tests/unit/test_sqlite_store.py`, `tests/integration/test_audit_regressions.py`, `docs/ARCHITECTURE.md`, `docs/ROADMAP.md`, `docs/adr/0003-...md` |

---

## 2. AUD-022 — Field Ownership Matrix

| Field(s) | Ownership Class | Allowed Mutating Operation(s) | Enforcement Rule |
| --- | --- | --- | --- |
| `state`, `retry_count` | **Workflow-owned** | `transition_task_and_append_events` **only** | `update_task_and_append_events` rejects any change (`safe_task.state != safe_expected.state` or `safe_task.retry_count != safe_expected.retry_count`) with `PersistenceError` before executing `UPDATE tasks`. |
| `title`, `description`, `max_retries`, `metadata` | **Editable** | `update_task_and_append_events` (and `update_task_and_append_event`) | Requires full-snapshot `expected_task` CAS (`WHERE` checks every column; conflicts raise `ConcurrentModificationError` with `changed_fields`). SQL `SET` clause is narrowed to editable columns plus `updated_at`. |
| `task_id`, `created_at` | **Immutable** | None (creation only) | Any mismatch is rejected with `PersistenceError`. |
| `updated_at` | **Shared audit timestamp** | `transition_task_and_append_events` and `update_task_and_append_events` | Legitimately advanced by both operations to record the last modification time of the `tasks` projection. |

---

## 3. `updated_at` Ownership & Semantics

`updated_at` is explicitly defined as a **shared last-modified audit timestamp** rather than an exclusively workflow-owned or editable-only field:
- Workflow transitions (`transition_task_and_append_events`) advance `updated_at` alongside `(state, retry_count)`.
- Editable-field projection updates (`update_task_and_append_events`) advance `updated_at` alongside `(title, description, max_retries, metadata_json)`.
- In both cases, optimistic concurrency checks still include the expected snapshot so stale writers cannot overwrite newer timestamps or fields silently.

---

## 4. Retry-Budget Policy (`max_retries >= retry_count`)

- Editable-field updates that reduce `max_retries` below the current `retry_count` (`safe_task.max_retries < safe_expected.retry_count`) are rejected with `PersistenceError` before executing `UPDATE tasks`.
- Reducing `max_retries` down to `max_retries == retry_count` remains permitted because it preserves the invariant `retry_count <= max_retries`.
- Rejected edits execute zero task mutations and append zero events, leaving the task projection, event history, and `get_task_token_usage` accounting unchanged.

---

## 5. Persistence & Orchestrator Enforcement

- **`SQLiteTaskEventStore.update_task_and_append_events`** (which `update_task_and_append_event` delegates to):
  - Rejects `state` or `retry_count` mutations with `PersistenceError` prior to `UPDATE tasks`.
  - Rejects `safe_task.max_retries < safe_expected.retry_count` with `PersistenceError` prior to `UPDATE tasks`.
  - Narrows the `UPDATE tasks SET` clause to `(title, description, max_retries, updated_at, metadata_json)` while keeping full-snapshot CAS in the `WHERE` clause and preserving `created_at` immutability checks.
  - Preserves atomic task update and event insertion inside `BEGIN IMMEDIATE` and `BaseException` rollback.
- **`SQLiteTaskEventStore.transition_task_and_append_events`**: Remains the **only** persistence operation allowed to modify `state` and `retry_count`.
- **`Orchestrator` inspection (`src/autofoundry/orchestrator.py`, unchanged):**
  - `transition_task()`: calls `self._authorize_approval(...)` for `AWAITING_APPROVAL`, then `self._state_machine.validate_transition(task, to_state)` (line 180) before `self._store.transition_task_and_append_events(...)` (line 201).
  - `approve_task()` and `reject_task()`: validate state/target and delegate to `self.transition_task(...)`.
  - `record_agent_result()`: validates stage-role mapping and recommendation, calls `self._state_machine.validate_transition(task, result.recommended_next_state)` (line 300) before `self._store.transition_task_and_append_events(...)` (line 359); otherwise uses `append_event_if_task_matches(...)`.
  - `execute_provider_step()` and `run_mock_lifecycle()`: delegate all transitions to `record_agent_result()` / `transition_task()`.
  - Zero calls to `update_task_and_append_event(s)` exist in `orchestrator.py`.

---

## 6. Regression Tests (`AUD-022`)

Updated existing tests:
- `tests/unit/test_sqlite_store.py::test_append_event_if_task_matches_preserves_newer_task_fields_and_checks_retry` — switched `retry_count` update from `update_task_and_append_event` to `transition_task_and_append_events`.
- `tests/integration/test_audit_regressions.py::test_store_integrity_mismatch_rollback_and_corruption_handling` — updated mismatch case to edit `title="Updated A"` with `state=t1.state` so `task_id` mismatch is tested cleanly rather than shadowed by the state-ownership guard.

Added AUD-022 regression tests:
- `tests/unit/test_sqlite_store.py::test_update_task_and_append_events_enforces_field_ownership_and_retry_budget` — covers direct `PENDING -> COMPLETED` rejection on both `update_task_and_append_event(s)`, direct `retry_count` increments within and above `max_retries`, `max_retries < retry_count` rejection, and valid editable-field updates including `max_retries == retry_count`, `title`, `description`, `metadata`, and `updated_at`.
- `tests/integration/test_audit_regressions.py::test_aud022_full_projection_cannot_bypass_state_machine_approval_or_accounting` — covers direct `PENDING -> COMPLETED` rejection, direct `AWAITING_APPROVAL -> IMPLEMENTING` rejection without invoking `RecordingAuthorizer`, `retry_count` and `max_retries < retry_count` rejections, and unchanged projection, event history, and token accounting verified via `get_task_token_usage()` and raw `sqlite3` queries.
- Existing M0.3.2 cross-store concurrency tests passed cleanly unchanged.

---

## 7. Exact Files Modified or Created in Milestone 0.3.3

- `src/autofoundry/storage/base.py` — Updated docstrings on `update_task_and_append_event` and `update_task_and_append_events` reflecting strict AUD-022 field ownership and retry-budget rules.
- `src/autofoundry/storage/sqlite.py` — Enforced `state`/`retry_count` rejection, `max_retries >= retry_count` policy, and narrowed `UPDATE tasks SET` clause in `update_task_and_append_events`.
- `tests/unit/test_sqlite_store.py` — Updated existing retry-change test and added `test_update_task_and_append_events_enforces_field_ownership_and_retry_budget`.
- `tests/integration/test_audit_regressions.py` — Updated mismatch test and added `test_aud022_full_projection_cannot_bypass_state_machine_approval_or_accounting`.
- `docs/ARCHITECTURE.md` — Documented strict AUD-022 field ownership, `updated_at` semantics, and retry-budget invariant.
- `docs/ROADMAP.md` — Moved `*(Current Sprint)*` from Milestone 0.3.2 to Milestone 0.3.3 and recorded AUD-022 deliverables.
- `docs/adr/0003-deterministic-state-machine-and-append-only-event-log.md` — Added AUD-022 field ownership and retry-budget policy decisions.
- `docs/MILESTONE_0_3_3_CORRECTIONS_REPORT.md` — This corrections report.

---

## 8. Verification Results (Post-Final Edit)

- `.\.venv\Scripts\ruff.exe format --check .` -> exit code `0` (`55 files already formatted`)
- `.\.venv\Scripts\ruff.exe check .` -> exit code `0` (`All checks passed!`)
- `.\.venv\Scripts\pytest.exe -v` -> exit code `0` (`110 passed in 2.87s`, zero failures, zero skips, zero xfails)
- `.\.venv\Scripts\python.exe scripts/verify_foundation.py` -> exit code `0` (`OK: Task 'verify-task-001' verified across restart -> state=COMPLETED, total_events=15`)

---

## 9. Preserved Guarantees & Unresolved Limitations

All Milestone 0.2, 0.3, 0.3.1, and 0.3.2 invariants remain preserved (`ApprovalAuthorizer`, full SQLite secret redaction, stage-role locking, unconditional pre-acceptance recommendation validation, `append_event_if_task_matches`, narrow `transition_task_and_append_events`, full-snapshot `expected_task` CAS, `BaseException` rollback, and append-only SQLite event triggers).

Remaining deferred items (unchanged scope):
1. **M1-A Provider Dispatch Lease & Adapter Identity Preflight:** Persisted execution leases (`active_lease_id` / `lease_expires_at` via schema `v2`) and completing `provider_name`/`model_name` response preflight checks remain scoped to Milestone 1-A.
2. **M1-A / M1-B Adapters & Guardrails:** Real provider adapters, `<untrusted_input>` prompt-injection delimiters, payload-size ceilings, forward migrations, UTC normalization, and remote auth remain scoped to Milestone 1-A / 1-B / M3+.
3. **Orchestrator Editable-Field API:** While `TaskEventStore` exposes `update_task_and_append_events(..., expected_task=...)` with full snapshot CAS and strict ownership checks, a dedicated `Orchestrator` task-editing API/CLI command is deferred until interactive task editing is added.
