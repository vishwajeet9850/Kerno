# AUTOFOUNDRY — Milestone 0.1 Independent Engineering Audit

- **Audit Date:** 2026-12-16
- **Scope Inspected:** `src/autofoundry/`, `tests/`, `docs/`, `pyproject.toml`, `AGENTS.md`, `README.md`, `CONTRIBUTING.md`, `.env.example`, `.gitignore`, `scripts/verify_foundation.py`
- **Source Code Policy:** Preserved existing `src/autofoundry/` implementation untouched (audit-first); added deterministic regression/gap coverage in [test_audit_regressions.py](file:///d:/Projects/New%20folder/tests/integration/test_audit_regressions.py).

---

## 1. Executive Verdict: ~~Conditional Hold~~ -> Updated Post-M0.2: Ready for Milestone 1

**Original Audit Verdict (M0.1):** Not ready for live AI provider adapters until `AUD-001` through `AUD-005` were resolved.  
**Post-M0.2 Status Update:** All Milestone-1-blocking defects (`AUD-001`–`AUD-005`) and non-blocking hardening items (`AUD-006`–`AUD-010`) are **RESOLVED** and verified with zero remaining `xfail`s (see [MILESTONE_0_2_HARDENING_REPORT.md](./MILESTONE_0_2_HARDENING_REPORT.md)). `AUD-011` through `AUD-013` are **DEFERRED** by design and tracked in [ROADMAP.md](./ROADMAP.md) and ADRs `0003`–`0005`.

What is already sound in Milestone 0:
- Clean inward-only module separation (`cli` -> `orchestrator` -> `state_machine` / `models` / `storage.base` / `providers.base`) with zero vendor SDK coupling.
- Deterministic closed state graph in `WorkflowStateMachine`, including terminal immutability (`COMPLETED`, `FAILED`, `CANCELLED`).
- Frozen Pydantic v2 schema contracts with `extra="forbid"`.
- Zero committed secrets, clean `.gitignore`, clean `.env.example`, and passing offline foundation checks (`ruff`, `pytest`, `verify_foundation.py`).

Why Milestone 1 must wait for a short hardening pass (M0.2):
1. **Concurrency & Thread-Safety Races (`AUD-001`, `AUD-002`):** `Orchestrator.transition_task` has a read-validate-write TOCTOU race across connections, and `SQLiteTaskEventStore` enables `check_same_thread=False` with no lock—causing immediate multi-thread transaction failures and lost-update corruption once concurrent or async agent calls arrive.
2. **Untrusted Agent Control-Plane Gaps (`AUD-003`):** `Orchestrator` trusts `recommended_next_state` even when `AgentResult.status == ResultStatus.FAILED` (`VERIFYING` -> `COMPLETED` succeeds!) and allows non-human `execute_provider_step` calls to exit `AWAITING_APPROVAL`.
3. **Observability & Secret Hygiene Gaps (`AUD-004`, `AUD-005`):** Token usage (`response.usage`), `raw_response_id`, and provider errors are dropped/orphaned instead of persisted in `task_events`, and no secret-redaction filter exists yet before real API keys and HTTP exceptions enter Milestone 1.

---

## 2. Findings Register

> Legend: **Confirmed Defect** (reproduced in code/runtime), **Documentation Drift** (doc overstates or mismatches code), **Architectural Recommendation** (design gap for M1–M3 readiness).

### AUD-001 — TOCTOU Lost-Update Race in `Orchestrator.transition_task`
- **Status:** **RESOLVED (Milestone 0.2)** — Optimistic CAS (`expected_state`, `expected_retry_count`) + `ConcurrentModificationError` implemented and verified via `test_concurrent_transitions_reject_stale_worker_via_cas`.
- **Severity:** High
- **Type:** Confirmed Defect
- **Blocks Milestone 1:** **Yes**
- **Affected Files & Lines:**
  - [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py#L114-L151)
  - [sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py#L147-L185)
- **Technical Problem:** `transition_task` calls `self.get_task(task_id)` outside any transaction (`orchestrator.py:125`), validates the transition against that snapshot (`line 126`), and then executes `UPDATE tasks SET ... WHERE task_id = ?` inside `update_task_and_append_event` (`sqlite.py:155-177`) with **no `AND state = ? AND retry_count = ?` compare-and-swap (CAS) check**. Two concurrent workers reading `REVIEWING` both validate against the stale snapshot and both commit conflicting transitions (`REVIEWING -> VERIFYING` and `REVIEWING -> IMPLEMENTING`), breaking linear history and permitting concurrent retries to overwrite `retry_count` past `max_retries`.
- **Reproduction Evidence:**
  - Scratch Probe 2 (`threading.Barrier(2)` across two `SQLiteTaskEventStore` connections on one DB): both workers returned `OK` (`w2:OK->state=VERIFYING,retry=0`, `w1:OK->state=IMPLEMENTING,retry=1`), leaving final state `IMPLEMENTING` after `task_events` recorded `(REVIEWING -> VERIFYING)` followed immediately by `(REVIEWING -> IMPLEMENTING)`.
  - Captured in `tests/integration/test_audit_regressions.py::test_concurrent_transitions_must_not_create_divergent_history` (`XFAIL`).
- **Recommended Correction:** Enforce optimistic concurrency (`WHERE task_id = ? AND state = ? AND retry_count = ?`, raising `ConcurrentModificationError` if `cursor.rowcount == 0`) or run read + state-machine validation + update inside a single `BEGIN IMMEDIATE` store transaction.

---

### AUD-002 — Thread-Unsafe Shared SQLite Connection Despite `check_same_thread=False`
- **Status:** **RESOLVED (Milestone 0.2)** — `threading.RLock` and `PRAGMA busy_timeout = 5000` added; verified via 10-thread barrier stress test and exception rollback cleanup in `test_shared_sqlite_store_supports_concurrent_threads_and_cleans_exceptions`.
- **Severity:** High
- **Type:** Confirmed Defect
- **Blocks Milestone 1:** **Yes**
- **Affected Files & Lines:** [sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py#L71-L101)
- **Technical Problem:** `_connect()` creates a single `sqlite3.Connection` with `check_same_thread=False` (`sqlite.py:81`), permitting cross-thread usage, yet neither `_connect()`, `_transaction()`, nor read/write methods hold a `threading.Lock` / `RLock`. When two threads share one `SQLiteTaskEventStore` instance concurrently, Thread B issues `BEGIN IMMEDIATE` on the already-open transaction (`sqlite3.OperationalError: cannot start a transaction within a transaction`), and its exception handler runs `ROLLBACK` on the shared connection (`lines 98-100`), destroying Thread A's active transaction (`cannot commit - no transaction is active`). Additionally, `PRAGMA busy_timeout` is unset.
- **Reproduction Evidence:**
  - Scratch Probe 1 (4 threads calling `record_agent_result` on shared store): `Errors count=28` (`InterfaceError`, `TaskNotFoundError`).
  - Deterministic barrier test `tests/integration/test_audit_regressions.py::test_shared_sqlite_store_supports_concurrent_threads` (`XFAIL`): Thread 2 raises `PersistenceError: ... cannot start a transaction within a transaction` and Thread 1 raises `PersistenceError: ... cannot commit - no transaction is active`.
- **Recommended Correction:** Guard all connection creation, transaction blocks, and read queries in `SQLiteTaskEventStore` with a `threading.RLock` (or use thread-local connections), and configure `PRAGMA busy_timeout = 5000;`.

---

### AUD-003 — Untrusted `AgentResult` Can Complete Failed Tasks and Bypass `AWAITING_APPROVAL`
- **Status:** **RESOLVED (Milestone 0.2)** — Active-state provider execution guard, status/role recommendation validator, and explicit `approve_task`/`reject_task` human authorization implemented and verified.
- **Severity:** High
- **Type:** Confirmed Defect
- **Blocks Milestone 1:** **Yes**
- **Affected Files & Lines:**
  - [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py#L153-L202)
  - [state_machine.py](file:///d:/Projects/New%20folder/src/autofoundry/state_machine.py#L39-L45)
  - [models.py](file:///d:/Projects/New%20folder/src/autofoundry/models.py#L49-L50)
- **Technical Problem (Two Coupled Control-Plane Bypasses):**
  1. **Status-Transition Contradiction (`orchestrator.py:176-182`):** `record_agent_result(..., apply_recommended_transition=True)` applies `result.recommended_next_state` without inspecting `result.status`. In `VERIFYING`, an untrusted model returning `status=ResultStatus.FAILED` with `recommended_next_state=WorkflowState.COMPLETED` passes `ALLOWED_TRANSITIONS` (`VERIFYING -> COMPLETED`) and marks the failed task `COMPLETED`.
  2. **Human Approval Bypass (`orchestrator.py:197-202`):** `execute_provider_step` only blocks `TERMINAL_STATES` (`COMPLETED`, `FAILED`, `CANCELLED`). If a task is paused in `AWAITING_APPROVAL`, calling `execute_provider_step` with `AgentRole.ARCHITECT` lets `MockProvider` (or an LLM) recommend `WorkflowState.IMPLEMENTING` and transition out of `AWAITING_APPROVAL` with `actor="mock:mock-offline-v1"` instead of an authorized human actor. Meanwhile, `EventType.APPROVAL_GRANTED` and `EventType.APPROVAL_REJECTED` (`models.py:49-50`) are unused.
- **Reproduction Evidence:**
  - Scratch Probe 3: `Final state despite ResultStatus.FAILED: COMPLETED`.
  - Scratch Probe 4: `State after non-human provider step: IMPLEMENTING, actor=mock:mock-offline-v1`.
  - Captured in `test_failed_agent_result_must_not_complete_task` and `test_provider_step_must_not_bypass_awaiting_approval` (`XFAIL`).
- **Recommended Correction:**
  - Reject `execute_provider_step` whenever `task.state in (TERMINAL_STATES | {WorkflowState.PENDING, WorkflowState.AWAITING_APPROVAL})`.
  - Enforce deterministic status-vs-target validation in `Orchestrator` (e.g., `ResultStatus.FAILED` / `BLOCKED` cannot transition forward to `IMPLEMENTING`, `REVIEWING`, `VERIFYING`, or `COMPLETED`; transitioning to `COMPLETED` requires `AgentRole.VERIFIER` and `ResultStatus.SUCCESS`).
  - Add dedicated `Orchestrator.approve_task` / `reject_task` methods emitting `APPROVAL_GRANTED` / `APPROVAL_REJECTED` and restricting `AWAITING_APPROVAL` exits to human/authorized actors.

---

### AUD-004 — Provider Step Drops Token Usage / Response Metadata and Orphans Failure Events
- **Status:** **RESOLVED (Milestone 0.2)** — Persisted `TokenUsage`, `raw_response_id`, `latency_ms`, and `PROVIDER_FAILED` events; validated response `request_id`/`role`; added `get_task_token_usage`.
- **Severity:** Medium
- **Type:** Confirmed Defect
- **Blocks Milestone 1:** **Yes**
- **Affected Files & Lines:**
  - [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py#L204-L238)
  - [models.py](file:///d:/Projects/New%20folder/src/autofoundry/models.py#L118-L129)
  - [REQUIREMENTS.md](file:///d:/Projects/New%20folder/docs/REQUIREMENTS.md#L27)
- **Technical Problem:**
  1. `execute_provider_step` logs `PROVIDER_REQUESTED` (`lines 213-229`), executes `provider.execute(request)` (`line 231`), and passes only `response.agent_result` to `record_agent_result` (`lines 232-237`). `response.usage` (`input_tokens`, `output_tokens`), `response.raw_response_id`, and `response.request_id` are discarded and never stored in SQLite `task_events`.
  2. `execute_provider_step` never checks `response.request_id == request.request_id` or `response.agent_result.role == role`.
  3. When `provider.execute(request)` raises `ProviderError`, `provider.requested` stays orphaned in `task_events` with no paired failure event.
  4. `ProviderResponse` lacks latency/error metadata specified in `FR-022 [M0]`.
- **Reproduction Evidence:**
  - Scratch Probe 5: `Returned usage: {'input_tokens': 3, 'output_tokens': 4}`, while `agent.result_recorded` payload contained zero usage keys; after `ProviderError`, last event remained `provider.requested`.
  - Captured in `test_provider_step_persists_token_usage_in_event_log` (`XFAIL`).
- **Recommended Correction:** Record `usage`, `request_id`, `raw_response_id`, and `latency_ms` in the `agent.result_recorded` payload (or a `provider.responded` event); append a sanitized `provider.failed` event on `ProviderError`; validate `response.request_id == request.request_id` and `response.agent_result.role == role`.

---

### AUD-005 — Missing Secret Redaction Filter & Overstated `SECURITY.md` Claim
- **Status:** **RESOLVED (Milestone 0.2)** — Added `autofoundry.security` (`redact_text`, `redact_value`, `RedactingLogFilter`), `SecretStr` config fields, SQLite/error redaction, and `test_security.py`; synchronized `SECURITY.md`.
- **Severity:** Medium
- **Type:** Confirmed Defect & Documentation Drift
- **Blocks Milestone 1:** **Yes**
- **Affected Files & Lines:**
  - [SECURITY.md](file:///d:/Projects/New%20folder/docs/SECURITY.md#L38)
  - [config.py](file:///d:/Projects/New%20folder/src/autofoundry/config.py#L12-L42)
  - [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py#L164-L174)
- **Technical Problem:** `docs/SECURITY.md:38` checks off `[x] Environment-backed Settings model (autofoundry.config) with secret-safe representation (SecretStr or masked __repr__ / exclusion from serialized task events)` as implemented in Milestone 0. In reality, `config.py` has no secret attributes, no `SecretStr`, no masked `__repr__`, and `Orchestrator` serializes `metadata`, `payload`, and `AgentResult` verbatim into SQLite with zero secret redaction. While no secrets exist in M0 (`MockProvider`), adding real API keys in M1 without redaction creates immediate risk of secret leakage into `task_events` or `ProviderError` tracebacks.
- **Recommended Correction:** Correct `docs/SECURITY.md:38` now to state accurately that Milestone 0 holds no provider secrets and relies on host-only env exclusion, and implement regex/prefix secret redaction + `SecretStr` handling at the `Orchestrator`/`SQLiteTaskEventStore` boundary before enabling real M1 API adapters.

---

### AUD-006 — `SQLiteTaskEventStore` Permits Cross-Task Event Mismatches, Misclassifies Integrity Errors, and Leaks Corruption Exceptions
- **Status:** **RESOLVED (Milestone 0.2)** — Added `task_id` consistency validation, explicit task-existence check before `TaskAlreadyExistsError`, schema-version compatibility guard, and `PersistenceError` wrapping on reads.
- **Severity:** Medium
- **Type:** Confirmed Defect
- **Blocks Milestone 1:** No (recommended alongside M0.2 fixes)
- **Affected Files & Lines:** [sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py#L117-L240)
- **Technical Problem:**
  1. `create_task` catches any `sqlite3.IntegrityError` (`lines 142-143`) and raises `TaskAlreadyExistsError(task.task_id)` even when the failure was a duplicate `event_id` or a mismatched `initial_event.task_id` foreign-key error.
  2. `update_task_and_append_event` (`lines 147-185`) never asserts `event.task_id == task.task_id`, silently updating `task_a` while inserting the transition event under `task_b`.
  3. Read queries (`get_task`, `list_tasks`, `get_events` at `lines 205-239`) do not catch `sqlite3.Error`, `json.JSONDecodeError`, or `ValueError` from corrupted rows, allowing raw exceptions to escape past `AutoFoundryError` and crash CLI commands with tracebacks.
- **Reproduction Evidence:**
  - Scratch Probe 7: `create_task(task-c, event_for_nonexistent)` raised `TaskAlreadyExistsError: Task 'task-c' already exists.`; `update_task_and_append_event(task-a, event_for_task-b)` updated `task-a` to `PLANNING` while appending the event to `task-b`; malformed `metadata_json` raised raw `JSONDecodeError`.
  - Captured in `test_store_rejects_mismatched_task_and_event_ids` (`XFAIL`).
- **Recommended Correction:** Explicitly validate `event.task_id == task.task_id` before writes; inspect `SELECT 1 FROM tasks WHERE task_id = ?` or constraint details before raising `TaskAlreadyExistsError`; wrap read/deserialization errors in `PersistenceError`.

---

### AUD-007 — CLI Crashes With Traceback on Invalid Environment Variables; `TaskRecord.max_retries` Unbounded
- **Status:** **RESOLVED (Milestone 0.2)** — `Settings.from_env` raises `ConfigError` handled cleanly in `cli.main()`, `TaskRecord.max_retries` capped at `le=20`, and CLI `approve`/`reject` subcommands added.
- **Severity:** Medium
- **Type:** Confirmed Defect
- **Blocks Milestone 1:** No
- **Affected Files & Lines:**
  - [cli.py](file:///d:/Projects/New%20folder/src/autofoundry/cli.py#L146-L200)
  - [config.py](file:///d:/Projects/New%20folder/src/autofoundry/config.py#L31-L42)
  - [models.py](file:///d:/Projects/New%20folder/src/autofoundry/models.py#L141)
- **Technical Problem:** `cli.main()` invokes `Settings.from_env()` at `line 199` before entering any `try/except` block, so invalid values (e.g., `AUTOFOUNDRY_MAX_RETRIES="notanint"`, `AUTOFOUNDRY_ENV="staging"`) dump an unhandled Python traceback instead of a clean error message and exit code `1`. Separately, `Settings.max_retries` enforces `le=20`, whereas `TaskRecord.max_retries` (`models.py:141`) only enforces `ge=0`, allowing `--max-retries 999999` on CLI to undermine retry-ceiling safety.
- **Reproduction Evidence:**
  - Scratch Probe 6: `AUTOFOUNDRY_MAX_RETRIES=notanint` exited `1` with Python `Traceback ... ValueError: invalid literal for int() with base 10: 'notanint'`.
  - Captured in `test_cli_handles_invalid_env_without_traceback` (`XFAIL`).
- **Recommended Correction:** Wrap `Settings.from_env()` in `cli.py` error handling (raising an `AutoFoundryError` config subclass), and enforce a consistent upper bound (e.g., `le=20`) on `TaskRecord.max_retries`.

---

### AUD-008 — `run_mock_lifecycle` Spins Until `max_steps` on `recommended_next_state=None` and Hardcodes `max_steps=20`
- **Status:** **RESOLVED (Milestone 0.2)** — Immediate halt/pause on no-progress steps and policy-derived `step_limit = 4 + task.max_retries * 3`.
- **Severity:** Medium
- **Type:** Confirmed Defect
- **Blocks Milestone 1:** No
- **Affected Files & Lines:** [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py#L240-L288)
- **Technical Problem:** If a provider returns `recommended_next_state=None` (e.g., `ResultStatus.BLOCKED`), `task.state` does not advance, so the `while` loop (`lines 257-286`) repeatedly calls the provider until `steps >= max_steps` (20 times by default) before transitioning to `FAILED`. Furthermore, `max_steps=20` is decoupled from `max_retries`: a task with `max_retries=10` would hit `Step ceiling (20)` prematurely during legitimate retries.
- **Recommended Correction:** Break/transition cleanly to `FAILED` (or `AWAITING_APPROVAL` when blocked) immediately when a step emits no forward transition, and compute the default step ceiling from `max_retries` (e.g., `4 + task.max_retries * 3`).

---

### AUD-009 — Documentation Drift Between `docs/` and Milestone 0 Implementation
- **Status:** **RESOLVED (Milestone 0.2)** — Synchronized `ARCHITECTURE.md`, `REQUIREMENTS.md`, `SECURITY.md`, `QUALITY_STANDARDS.md`, `ROADMAP.md`, and ADRs `0003`–`0005`.
- **Severity:** Medium
- **Type:** Documentation Drift
- **Blocks Milestone 1:** No (fix before M1 kickoff)
- **Affected Files & Lines:**
  - [ARCHITECTURE.md](file:///d:/Projects/New%20folder/docs/ARCHITECTURE.md#L26) — lists `AgentMessage` under `autofoundry.models [Implemented in M0]`, whereas `AgentMessage` does not exist in `src/autofoundry/models.py` (correctly listed as M1 in `ROADMAP.md:30`).
  - [ARCHITECTURE.md](file:///d:/Projects/New%20folder/docs/ARCHITECTURE.md#L96) — describes "Optional integrity reconciliation" checking `tasks.state` against `task_events` under `4.2 Restart Recovery Flow [Implemented in M0]`, which is not implemented in `sqlite.py` or `orchestrator.py`.
  - [REQUIREMENTS.md](file:///d:/Projects/New%20folder/docs/REQUIREMENTS.md#L27) — `FR-022 [M0]` claims `ProviderResponse` captures latency and error metadata, which are not present in `models.py:118-129`.
  - [QUALITY_STANDARDS.md](file:///d:/Projects/New%20folder/docs/QUALITY_STANDARDS.md#L23) — states Ruff ignores only `S101` in `tests/`, whereas `pyproject.toml:79-80` also ignores `S603` in `tests/` and `S101` in `scripts/`.
- **Recommended Correction:** Re-tag unimplemented items (`AgentMessage`, integrity reconciliation, latency/error fields) as `[M1+]` in `ARCHITECTURE.md` / `REQUIREMENTS.md`, and sync `QUALITY_STANDARDS.md` with `pyproject.toml`.

---

### AUD-010 — Windows `Activate.ps1` Fails Under Default PowerShell Execution Policy
- **Status:** **RESOLVED (Milestone 0.2)** — Documented and verified direct `.venv\Scripts\*.exe` invocation across `README.md`, `CONTRIBUTING.md`, and `AGENTS.md`.
- **Severity:** Low
- **Type:** Confirmed UX Gap
- **Blocks Milestone 1:** No
- **Affected Files & Lines:**
  - [README.md](file:///d:/Projects/New%20folder/README.md#L30)
  - [CONTRIBUTING.md](file:///d:/Projects/New%20folder/CONTRIBUTING.md#L14)
- **Technical Problem & Reproduction:** Both files instruct Windows developers to run `.\.venv\Scripts\Activate.ps1`. Executing `powershell -NoProfile -Command ".\.venv\Scripts\Activate.ps1"` on this workstation fails with `RC=1` (`PSSecurityException` / `UnauthorizedAccess`) when script execution is restricted.
- **Recommended Correction:** Document direct `.\.venv\Scripts\python.exe` and `.\.venv\Scripts\autofoundry.exe` usage alongside `Activate.ps1` in `README.md`, `CONTRIBUTING.md`, and `AGENTS.md`.

---

### AUD-011 — `ProviderAdapter` Lacks Timeout, Async/Streaming, and Cancellation Contracts
- **Status:** **DEFERRED TO MILESTONE 1/3 (Tracked in `ROADMAP.md`, `ARCHITECTURE.md §5.3`, `ADR-0004`)** — `timeout_seconds` added to `ProviderRequest` in M0.2; async execution, streaming, and cancellation remain scheduled for M1/M3.
- **Severity:** Low
- **Type:** Architectural Recommendation
- **Blocks Milestone 1:** No (design before implementing real HTTP adapters in M1)
- **Affected Files & Lines:**
  - [providers/base.py](file:///d:/Projects/New%20folder/src/autofoundry/providers/base.py#L10-L27)
  - [models.py](file:///d:/Projects/New%20folder/src/autofoundry/models.py#L103-L129)
- **Technical Assessment:** `ProviderAdapter` cleanly decouples vendor SDKs, and `ProviderRequest`/`ProviderResponse` work cleanly for synchronous offline M0 calls. However, real HTTP LLM calls (M1) and FastAPI SSE/WebSocket UX (M3) require `timeout_seconds`, cancellation signals (`threading.Event` or async cancellation), structured-output schema hints, and latency/error metadata (`latency_ms`, retryable-vs-fatal error classification).

---

### AUD-012 — SQLite Append-Only Controls vs. Tamper-Proof Storage & Schema Migration Readiness
- **Status:** **DEFERRED TO MILESTONE 1/2 (Tracked in `ROADMAP.md`, `SECURITY.md`, `ADR-0003`)** — Incompatible-version guard (`<= 1`) added in M0.2; automated forward migration runner and UTC datetime normalization scheduled for M1, cryptographic event hash-chaining for M2.
- **Severity:** Low
- **Type:** Architectural Recommendation
- **Blocks Milestone 1:** No (required before M1/M2 schema changes)
- **Affected Files & Lines:** [sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py#L15-L58), [sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py#L103-L115)
- **Technical Assessment:**
  - **Application-Level vs. Tamper-Proof Storage:** `trg_task_events_no_update` and `trg_task_events_no_delete` are **application/DB-schema-level controls** preventing accidental `UPDATE`/`DELETE` statements. They are **not** tamper-proof: any process with filesystem write permissions to the `.db` file can execute `DROP TRIGGER`, edit SQLite pages directly, or replace the file undetected. Achieving tamper-evident auditability (for Milestone 2 `VerificationResult` records) requires hash-chaining (`prev_event_hash`, `event_hash`) or exporting digests to an external WORM store.
  - **Migration Readiness:** `schema_migrations` inserts `version=1` (`sqlite.py:108-113`), but `initialize()` never queries `MAX(version)`. Introducing `version=2` in M1/M2 requires an explicit forward migration runner and a version guard rejecting DBs created by newer schemas.
  - **Naive Timestamp Risk:** `TaskRecord.created_at` / `TaskEvent.created_at` (`models.py:142-160`) accept naive `datetime` objects without forcing UTC normalization, which could break ISO-string sorting in `list_tasks` (`sqlite.py:219`).

---

### AUD-013 — Untrusted Prompt Interpolation & Unbounded Payload Sizes (M1/M2 Hardening)
- **Status:** **DEFERRED TO MILESTONE 1/2 (Tracked in `ROADMAP.md`, `SECURITY.md`, `ADR-0005`)** — Harmless under offline `MockProvider`; untrusted-input prompt delimiting and payload size bounds required in M1 before live LLMs execute.
- **Severity:** Low
- **Type:** Architectural Recommendation
- **Blocks Milestone 1:** No (address during M1 prompt builder & M2 sandbox)
- **Affected Files & Lines:**
  - [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py#L270)
  - [models.py](file:///d:/Projects/New%20folder/src/autofoundry/models.py#L95-L100)
- **Technical Assessment:** `run_mock_lifecycle` interpolates `task.title` and `task.description` directly into `prompt` without untrusted-content delimiters (`<untrusted_input>`), and `AgentResult.artifacts`, `findings`, and `metadata` lack size/length limits. Safe for `MockProvider`, but real M1 LLM adapters and M2 file/shell execution must enforce prompt delimiting, payload bounds, and canonical worktree path validation before any tool executes.

---

## 3. Area-by-Area Audit Summary

| Area | Assessment | Key Strength | Primary Gap |
| --- | --- | --- | --- |
| **Workflow State Machine** | Solid graph, race-prone write path | Closed `ALLOWED_TRANSITIONS`, immutable terminals | TOCTOU lost-update race (`AUD-001`), missing status/authority guards (`AUD-003`) |
| **SQLite Persistence** | Clean WAL schema & single-thread ACID | Atomic `BEGIN IMMEDIATE` across `tasks` + `task_events` | Thread-unsafe shared connection (`AUD-002`), missing CAS & `task_id` checks (`AUD-006`) |
| **Provider Abstraction** | Clean vendor-neutral protocol | Zero vendor SDK coupling, clean `MockProvider` | Drops `TokenUsage`, orphans `PROVIDER_REQUESTED`, no timeout/async contract (`AUD-004`, `AUD-011`) |
| **Security** | Good secret hygiene on disk | Clean `.gitignore`, `.env.example`, `extra="forbid"` | No event/error secret redaction yet, overstated `SECURITY.md:38` (`AUD-005`) |
| **CLI & DX** | Crisp subcommands & JSON output | Clean `argparse` structure, non-zero domain error exit | Uncaught `Settings.from_env()` traceback (`AUD-007`), Windows `Activate.ps1` note (`AUD-010`) |
| **Testing Quality** | Strong unit baseline + restart CLI check | Subprocess restart recovery + SQLite trigger tests | Previously lacked concurrency, WAL unclosed reader, and `status`-bypass tests (added in `test_audit_regressions.py`) |
| **Documentation** | Thorough research & honest scope overall | Verified competitor/provider citations & clear M0–M4 split | 4 concrete M0 overclaims (`AUD-005`, `AUD-009`) |

---

## 4. Verification Execution Record

Commands executed on `2026-12-16` after adding [test_audit_regressions.py](file:///d:/Projects/New%20folder/tests/integration/test_audit_regressions.py):

| Command | Outcome | Exit Code |
| --- | --- | --- |
| `.\.venv\Scripts\ruff.exe check .` | `All checks passed!` | `0` |
| `.\.venv\Scripts\ruff.exe format --check .` | `46 files already formatted` | `0` |
| `.\.venv\Scripts\pytest.exe -v` | **`36 passed, 7 xfailed in 7.08s`** (`33` original + `3` new passing edge-case tests + `7` `strict=True` `xfail` defect reproductions) | `0` |
| `.\.venv\Scripts\python.exe scripts/verify_foundation.py` | `OK: Task 'verify-task-001' verified across restart -> state=COMPLETED, total_events=15` | `0` |
| `powershell -NoProfile -Command ".\.venv\Scripts\Activate.ps1"` | `PSSecurityException` (`UnauthorizedAccess` under restricted script policy) | `1` |

---

## 5. Recommended Milestone 0.2 Remediation Plan (Before Milestone 1)

Execute a focused **Milestone 0.2 hardening pass** before introducing real OpenAI, Gemini, or Anthropic adapters:

1. **Fix Concurrency & Atomicity (`AUD-001`, `AUD-002`, `AUD-006`):** Add `threading.RLock` + `PRAGMA busy_timeout = 5000` to `SQLiteTaskEventStore`, add optimistic CAS (`WHERE task_id = ? AND state = ? AND retry_count = ?`) to `update_task_and_append_event`, enforce `event.task_id == task.task_id`, wrap DB read errors in `PersistenceError`, and add schema-version checks.
2. **Harden Orchestrator Control Gates (`AUD-003`, `AUD-004`, `AUD-008`):** Reject provider execution in `PENDING`/`AWAITING_APPROVAL`, add `approve_task`/`reject_task`, validate `AgentResult.status` against `recommended_next_state` and `request.role`, persist `TokenUsage` + `raw_response_id` + `latency_ms` + `provider.failed` events, and stop `run_mock_lifecycle` cleanly on `None`/blocked steps.
3. **Add Secret Redaction & Fix CLI/Docs (`AUD-005`, `AUD-007`, `AUD-009`, `AUD-010`):** Add log/event secret redaction, move `Settings.from_env()` inside `cli.py` error handling, bound `TaskRecord.max_retries`, and remove the `@pytest.mark.xfail` markers in `test_audit_regressions.py` so all 43+ tests pass cleanly. Sync `ARCHITECTURE.md`, `SECURITY.md`, `REQUIREMENTS.md`, `QUALITY_STANDARDS.md`, `README.md`, and `CONTRIBUTING.md`.
