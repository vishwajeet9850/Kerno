# AUTOFOUNDRY — Milestone 0.2 Critical Foundation Hardening Report

- **Date:** 2026-12-16
- **Baseline Audit:** [MILESTONE_0_1_AUDIT.md](./MILESTONE_0_1_AUDIT.md)
- **Scope:** Resolve `AUD-001` through `AUD-010`, review and track `AUD-011` through `AUD-013`, convert all 7 `xfail` tests into passing regression tests, and preserve Milestone 0 boundaries (no real LLM provider adapters, no frontend, no distributed infrastructure).

---

## 1. Updated Milestone 1 Readiness Verdict

**Verdict: READY FOR MILESTONE 1**

All 5 Milestone-1-blocking findings (`AUD-001`–`AUD-005`) and all 5 non-blocking Milestone 0.2 findings (`AUD-006`–`AUD-010`) are **resolved** and verified by automated checks (`ruff check`, `ruff format --check`, `pytest` with **55 passed, 0 failed, 0 xfailed, 0 skipped**, and `verify_foundation.py`). No real provider adapters or speculative features were introduced.

---

## 2. Finding-by-Finding Remediation Record

### AUD-001 — TOCTOU Lost-Update Race in `Orchestrator.transition_task` *(Resolved)*
- **Root Cause:** `Orchestrator.transition_task` read `TaskRecord` outside any database transaction and called `UPDATE tasks ... WHERE task_id = ?` without verifying `state` and `retry_count` had not changed concurrently.
- **Changed Files:** [errors.py](file:///d:/Projects/New%20folder/src/autofoundry/errors.py), [storage/base.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/base.py), [storage/sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py), [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py), [\_\_init\_\_.py](file:///d:/Projects/New%20folder/src/autofoundry/__init__.py)
- **Technical Correction:** Added `ConcurrentModificationError`, extended `TaskEventStore.update_task_and_append_event` with `expected_state` and `expected_retry_count` optimistic CAS parameters, and executed static SQL `UPDATE tasks ... WHERE task_id = ? AND (? IS NULL OR state = ?) AND (? IS NULL OR retry_count = ?)` inside `BEGIN IMMEDIATE` prior to `_insert_event`. Stale concurrent writers fail atomically before inserting events.
- **Tests Verified:** `test_concurrent_transitions_reject_stale_worker_via_cas` (barrier-synchronized dual-connection race confirms 1 success, 1 `ConcurrentModificationError`, and linear history).

### AUD-002 — Thread-Unsafe Shared SQLite Connection *(Resolved)*
- **Root Cause:** `SQLiteTaskEventStore._connect()` used `check_same_thread=False` with an unguarded `sqlite3.Connection`, allowing interleaved `BEGIN IMMEDIATE` and `ROLLBACK` calls across threads.
- **Changed Files:** [storage/sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py)
- **Technical Correction:** Added a reentrant `threading.RLock` (`self._lock`) protecting connection initialization, transactions, reads, and `close()`, set `timeout=5.0` plus `PRAGMA busy_timeout = 5000`, and preserved clean `ROLLBACK` on exceptions.
- **Tests Verified:** `test_shared_sqlite_store_supports_concurrent_threads_and_cleans_exceptions` (6 concurrent writer threads + 4 concurrent reader threads behind `threading.Barrier(10)`, plus mid-transaction duplicate `event_id` rollback recovery).

### AUD-003 — Untrusted `AgentResult` & `AWAITING_APPROVAL` Bypass *(Resolved)*
- **Root Cause:** `record_agent_result` applied `recommended_next_state` without checking `result.status` or role authority, `execute_provider_step` permitted execution in `PENDING` and `AWAITING_APPROVAL`, and human approval methods were missing.
- **Changed Files:** [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py), [cli.py](file:///d:/Projects/New%20folder/src/autofoundry/cli.py)
- **Technical Correction:**
  - Restricted `execute_provider_step` to active execution states (`PLANNING`, `IMPLEMENTING`, `REVIEWING`, `VERIFYING`).
  - Added `_validate_agent_recommendation` enforcing status-to-target and role compatibility (`ResultStatus.FAILED` only targets `FAILED`; only `AgentRole.VERIFIER` with `ResultStatus.SUCCESS` from `VERIFYING` may reach `COMPLETED`; `ResultStatus.BLOCKED` cannot advance forward).
  - Enforced human actor requirement (`human` or `human:<id>`) to exit `AWAITING_APPROVAL` inside `transition_task`, and added `Orchestrator.approve_task` / `reject_task` (and CLI `task approve` / `task reject`) emitting `APPROVAL_GRANTED` / `APPROVAL_REJECTED`.
- **Tests Verified:** 6 parametrized `test_inconsistent_agent_recommendations_rejected` cases + `test_provider_step_blocked_outside_active_states_and_approval_requires_human`.

### AUD-004 — Provider Usage, Correlation & Failure Event Integrity *(Resolved)*
- **Root Cause:** `execute_provider_step` dropped `TokenUsage` and `raw_response_id`, skipped validating `response.request_id` and `response.agent_result.role`, lacked `latency_ms` / failure metadata, and left `PROVIDER_REQUESTED` orphaned when providers raised errors.
- **Changed Files:** [models.py](file:///d:/Projects/New%20folder/src/autofoundry/models.py), [providers/mock.py](file:///d:/Projects/New%20folder/src/autofoundry/providers/mock.py), [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py), [ARCHITECTURE.md](file:///d:/Projects/New%20folder/docs/ARCHITECTURE.md)
- **Technical Correction:**
  - Added `ProviderFailureMetadata`, `ProviderRequest.timeout_seconds`, `ProviderResponse.latency_ms`, `ProviderResponse.failure`, and `EventType.PROVIDER_FAILED`.
  - Validated `response.request_id == request.request_id` and `response.agent_result.role == role`.
  - Persisted `request_id`, `provider`, `model`, `raw_response_id`, `latency_ms`, and `usage` inside `AGENT_RESULT_RECORDED`, emitted paired `PROVIDER_FAILED` events on error, and added `Orchestrator.get_task_token_usage(task_id)`.
  - Defined future M1 token/cost enforcement in `ARCHITECTURE.md §5.3` using observed usage + an externalized deployment pricing table (no hardcoded pricing).
- **Tests Verified:** `test_provider_step_persists_token_usage_metadata_and_validates_response` and `test_provider_error_preserves_task_state_and_records_failure_event`.

### AUD-005 — Secret Redaction & Protected Settings *(Resolved)*
- **Root Cause:** `Settings` had no `SecretStr` credential slots, and logs, exceptions, and SQLite payloads lacked secret scrubbing, while `SECURITY.md` overstated M0 redaction coverage.
- **Changed Files:** [security.py](file:///d:/Projects/New%20folder/src/autofoundry/security.py), [config.py](file:///d:/Projects/New%20folder/src/autofoundry/config.py), [errors.py](file:///d:/Projects/New%20folder/src/autofoundry/errors.py), [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py), [storage/sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py), [cli.py](file:///d:/Projects/New%20folder/src/autofoundry/cli.py), [SECURITY.md](file:///d:/Projects/New%20folder/docs/SECURITY.md)
- **Technical Correction:** Added `autofoundry.security` (`redact_text`, `redact_value`, `RedactingLogFilter`, `configure_logging`) preserving token-counter keys (`input_tokens`, `output_tokens`) while scrubbing API key prefixes (`sk-`, `sk-ant-`, `AIza`, `AQ.`, `AQ-`, `gh*_`), bearer tokens, and sensitive mapping keys across logging, `ProviderError`/`ConfigError`, and SQLite persistence. Added `SecretStr` optional slots to `Settings`.
- **Tests Verified:** All 5 unit tests in [test_security.py](file:///d:/Projects/New%20folder/tests/unit/test_security.py) + `test_secrets_redacted_across_sqlite_persistence`.

### AUD-006 — SQLite Integrity & Exception Mapping *(Resolved)*
- **Root Cause:** `create_task` caught any `IntegrityError` as `TaskAlreadyExistsError`, `update_task_and_append_event` did not validate `event.task_id == task.task_id`, `schema_migrations` lacked version checks, and read paths exposed raw `sqlite3.Error`/`JSONDecodeError`.
- **Changed Files:** [storage/sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py)
- **Technical Correction:** Added `_assert_matching_task_id`, pre-insert existence check for `TaskAlreadyExistsError`, schema version guard rejecting `version > 1`, and `PersistenceError` wrapping on read/deserialization paths.
- **Tests Verified:** `test_store_integrity_mismatch_rollback_and_corruption_handling`.

### AUD-007 — Configuration & Retry Limits *(Resolved)*
- **Root Cause:** `Settings.from_env()` ran outside `cli.main()` error handling, raising raw tracebacks on malformed env vars, and `TaskRecord.max_retries` had no upper bound.
- **Changed Files:** [config.py](file:///d:/Projects/New%20folder/src/autofoundry/config.py), [models.py](file:///d:/Projects/New%20folder/src/autofoundry/models.py), [cli.py](file:///d:/Projects/New%20folder/src/autofoundry/cli.py)
- **Technical Correction:** Raised `ConfigError` from `Settings.from_env()`, wrapped startup inside `cli.main()` returning clean `Error:` + exit code `1`, and bounded `TaskRecord.max_retries` (`0 <= max_retries <= 20`).
- **Tests Verified:** `test_settings_from_env_invalid_values_raise_config_error` and `test_cli_handles_invalid_env_max_retries_and_approval_commands`.

### AUD-008 — `run_mock_lifecycle` No-Progress & Step Ceiling *(Resolved)*
- **Root Cause:** Returning `recommended_next_state=None` spun 20 times before failing, and `max_steps=20` was independent of `max_retries`.
- **Changed Files:** [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py)
- **Technical Correction:** Derived default `step_limit = 4 + (task.max_retries * 3)` and detected no-progress steps immediately (pausing in `AWAITING_APPROVAL` if `ResultStatus.BLOCKED`, otherwise failing cleanly on `TASK_FAILED`).
- **Tests Verified:** `test_run_mock_lifecycle_halts_on_no_progress_and_scales_with_retries`.

### AUD-009 & AUD-010 — Documentation Consistency & Windows DX *(Resolved)*
- **Changed Files:** [ARCHITECTURE.md](file:///d:/Projects/New%20folder/docs/ARCHITECTURE.md), [REQUIREMENTS.md](file:///d:/Projects/New%20folder/docs/REQUIREMENTS.md), [SECURITY.md](file:///d:/Projects/New%20folder/docs/SECURITY.md), [QUALITY_STANDARDS.md](file:///d:/Projects/New%20folder/docs/QUALITY_STANDARDS.md), [ROADMAP.md](file:///d:/Projects/New%20folder/docs/ROADMAP.md), [README.md](file:///d:/Projects/New%20folder/README.md), [CONTRIBUTING.md](file:///d:/Projects/New%20folder/CONTRIBUTING.md), [AGENTS.md](file:///d:/Projects/New%20folder/AGENTS.md), [ADR-0003](file:///d:/Projects/New%20folder/docs/adr/0003-deterministic-state-machine-and-append-only-event-log.md), [ADR-0004](file:///d:/Projects/New%20folder/docs/adr/0004-provider-abstraction-and-official-auth-only.md), [ADR-0005](file:///d:/Projects/New%20folder/docs/adr/0005-security-boundaries-and-human-approval-gates.md)
- **Technical Correction:** Removed unimplemented `[M0]` claims (`AgentMessage`, integrity reconciliation, overstated `Settings` claims), synced Ruff ignore documentation with `pyproject.toml`, documented direct `.venv\Scripts\*.exe` Windows execution without changing PowerShell execution policy, and updated [MILESTONE_0_1_AUDIT.md](./MILESTONE_0_1_AUDIT.md) statuses.

---

## 3. Disposition of AUD-011 Through AUD-013 (Reviewed & Tracked)

| ID | Topic | Immediate Fix? | Blocks Milestone? | Rationale & Where Documented |
| --- | --- | --- | --- | --- |
| **AUD-011** | Async `ProviderAdapter`, streaming, cancellation | Only `timeout_seconds` added on `ProviderRequest`; full async deferred | Blocks **M1/M3** async adapters & live SSE UI (not M0.2 CLI) | M0.2 CLI & `MockProvider` are synchronous by design; adding async/streaming prematurely adds unused complexity. Tracked in [ROADMAP.md](./ROADMAP.md), [ARCHITECTURE.md §5.3](./ARCHITECTURE.md), and [ADR-0004](./adr/0004-provider-abstraction-and-official-auth-only.md). |
| **AUD-012** | Schema migration runner, UTC normalization, tamper-evident hashing | Schema version guard `<= 1` added; forward migrations & UTC validator deferred to M1, hashing to M2 | Migration runner & UTC normalization required before **M1/M2** schema changes; hashing before **M2** `VerificationResult` | Current schema is v1 only and `utc_now()` emits UTC. Forward migration runner (`v1->v2+`) and UTC enforcement belong with the first schema bump; DB triggers are explicitly documented as non-tamper-proof in [SECURITY.md](./SECURITY.md), [ROADMAP.md](./ROADMAP.md), and [ADR-0003](./adr/0003-deterministic-state-machine-and-append-only-event-log.md). |
| **AUD-013** | Untrusted prompt delimiting & `AgentResult` payload size caps | Deferred | Blocks **M1** real LLM execution & **M2** tool/file sandboxes | `MockProvider` does not execute prompts or filesystem tools. Prompt delimiting (`<untrusted_input>`) and payload size bounds are tracked for M1 in [SECURITY.md](./SECURITY.md), [ROADMAP.md](./ROADMAP.md), and [ADR-0005](./adr/0005-security-boundaries-and-human-approval-gates.md). |

---

## 4. Verification Commands & Observed Results

Executed on `2026-12-16` after all Milestone 0.2 code, test, and documentation edits:

| Check | Command | Observed Result | Exit Code |
| --- | --- | --- | --- |
| Ruff Lint | `.\.venv\Scripts\ruff.exe check .` | `All checks passed!` | `0` |
| Ruff Format | `.\.venv\Scripts\ruff.exe format --check .` | `50 files already formatted` | `0` |
| Full Pytest Suite | `.\.venv\Scripts\pytest.exe -v` | **`55 passed in 1.42s`** (`0 failed`, `0 xfailed`, `0 skipped`) | `0` |
| Foundation Smoke Script | `.\.venv\Scripts\python.exe scripts/verify_foundation.py` | `OK: Task 'verify-task-001' verified across restart -> state=COMPLETED, total_events=15` | `0` |
| Windows Direct CLI | `.\.venv\Scripts\autofoundry.exe --db <temp.db> doctor`, `create`, `transition`, `approve`, `run-mock` | Clean execution reaching `state: COMPLETED` without changing PowerShell execution policy | `0` |

---

## 5. Remaining Known Limitations

1. Only offline `MockProvider` is implemented (real OpenAI, Gemini/Vertex, and Anthropic adapters begin in Milestone 1).
2. SQLite append-only triggers protect against accidental SQL mutation, not out-of-band filesystem edits (`AUD-012` hash-chaining deferred to Milestone 2).
3. No Git worktree isolation, Docker container runtime, FastAPI server, or React console exists yet (Milestones 2–3).
