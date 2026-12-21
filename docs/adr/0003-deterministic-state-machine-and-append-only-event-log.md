# ADR-0003: Deterministic State Machine & Append-Only SQLite Event Log

- **Status:** Accepted
- **Date:** 2026-12-16
- **Milestone:** Milestone 0 (Foundation Sprint)

## Context

Autonomous LLM agents frequently stall, oscillate between edit and review cycles, claim progress without artifacts, or lose context when a process restarts. Orchestrating these workflows solely through prompt loops or mutable status flags produces non-reproducible bugs and weak auditability.

## Decision

1. **Finite Deterministic State Machine:** Define a closed enum `WorkflowState` (`PENDING`, `PLANNING`, `AWAITING_APPROVAL`, `IMPLEMENTING`, `REVIEWING`, `VERIFYING`, `COMPLETED`, `FAILED`, `CANCELLED`) and an explicit `ALLOWED_TRANSITIONS` mapping in Python (`autofoundry.state_machine`).
2. **Explicit Guard Validation:**
   - Any transition outside `ALLOWED_TRANSITIONS` raises `InvalidStateTransitionError`.
   - Terminal states (`COMPLETED`, `FAILED`, `CANCELLED`) allow zero outgoing transitions.
   - Re-entering `IMPLEMENTING` from `REVIEWING` or `VERIFYING` increments `retry_count` and is deterministically rejected with `RetryLimitExceededError` once `retry_count >= max_retries`.
3. **Append-Only Event Log + Projection:** Store both a `tasks` projection table and an append-only `task_events` table in SQLite (WAL mode, foreign keys ON), committing state updates and event inserts inside a single `BEGIN IMMEDIATE` transaction.
4. **Repository Abstraction (`TaskEventStore`):** Isolate SQLite specifics behind a Python `Protocol` so PostgreSQL support in Milestone 3 requires only a new adapter.

## Consequences

- **Positive:** Crash-safe persistence across restarts; unambiguous audit trail of who triggered every transition and why; infinite retry loops are structurally impossible at the control-plane level; offline unit/integration testing is completely deterministic.
- **Negative / Trade-offs:** Requires schema migration discipline once Milestone 1+ adds new event payload fields (mitigated via versioned schema metadata / additive JSON payloads and SQLite schema version tracking).

## Alternatives Rejected

- **LLM-decided next state transitions:** Rejected because prompts cannot enforce hard safety invariants or loop caps reliably.
- **Mutable task-status-only table without event log:** Rejected because it loses audit history, agent interaction provenance, and crash forensic evidence.

## Milestone 0.2–0.3.3 Hardening & Future Requirements (AUD-001, AUD-002, AUD-006, AUD-012, AUD-020–022)

- **Optimistic Concurrency & Thread Safety (M0.2 / M0.3.1 / M0.3.2):** Workflow transitions use narrow `TaskEventStore.transition_task_and_append_events` (`expected_state`, `expected_retry_count`) updating only `(state, retry_count, updated_at)`, general full-projection updates (`update_task_and_append_events`) enforce complete expected-snapshot CAS (`expected_task`), non-transition event appends on validated snapshots use `append_event_if_task_matches`, and `SQLiteTaskEventStore` protects shared connection operations with `threading.RLock`, `PRAGMA busy_timeout = 5000`, and `BaseException` transaction rollback (`KeyboardInterrupt`, `asyncio.CancelledError`).
- **Strict Field Ownership & Retry-Budget Policy (M0.3.3 / AUD-022):**
  - *Workflow-owned fields (`state`, `retry_count`):* Modifiable **only** via `transition_task_and_append_events`.
  - *Editable fields (`title`, `description`, `max_retries`, `metadata`):* Modifiable via `update_task_and_append_events` (narrowed `UPDATE SET` to editable columns + `updated_at`, full-snapshot `WHERE` CAS). Any attempt to modify `state` or `retry_count` through `update_task_and_append_events` is rejected with `PersistenceError` before executing SQL `UPDATE`.
  - *Immutable fields (`task_id`, `created_at`):* Never modifiable after creation; mismatches raise `PersistenceError`.
  - *Shared audit timestamp (`updated_at`):* Legitimately updated by both `transition_task_and_append_events` and `update_task_and_append_events` as the shared last-modified audit timestamp.
  - *Retry-budget invariant (`max_retries >= retry_count`):* Reducing `max_retries` below the current `retry_count` is rejected with `PersistenceError`.
- **Append-Only Scope Clarification:** SQLite `BEFORE UPDATE`/`BEFORE DELETE` triggers prevent accidental SQL mutations by application code; they are **not** tamper-proof against out-of-band filesystem writes or `DROP TRIGGER`. Tamper-evident cryptographic event hash-chaining (`prev_event_hash`) is deferred to Milestone 2 (`VerificationResult` provenance).
- **Schema Migrations & UTC Normalization (M1):** `schema_migrations` guards against incompatible newer schemas (`> 1`); an automated forward migration runner (v1 -> v2+) and strict UTC datetime normalization on `TaskRecord`/`TaskEvent` are required in Milestone 1 before adding cost/budget columns.
