# KERNO — Proposed System Architecture

> **Status:** Foundation Sprint (Milestone 0)  
> Sections explicitly mark what is **[Implemented in M0]** versus **[Target Architecture for M1+]**.

---

## 1. Architectural Thesis

KERNO separates autonomous software engineering into four strictly isolated planes:

1. **Deterministic Control Plane (Python 3.12+):** Owns task state machine, append-only event log, retry ceilings, budget tracking, scheduling, and approval gates. **Zero LLM decision logic executes state mutations directly.**
2. **Modular Provider Plane (`ProviderAdapter`):** Stateless, replaceable adapters translating normalized Pydantic requests into official provider API calls (or offline `MockProvider` responses).
3. **Isolated Execution Plane (`agent_runtime` & `verification`, M2+):** Executes file edits, Git operations, tests, linters, and security scans inside isolated Git worktrees and Docker containers, treating repository files and model outputs as untrusted data.
4. **Presentation & API Plane (`apps/backend`, `apps/frontend`, M3+):** FastAPI REST/SSE/WebSocket server and React + TypeScript + Vite console sitting strictly above the orchestrator use-case boundary.

Dependencies point **inward only** toward domain models and abstract ports, following Clean / Hexagonal Architecture principles.

---

## 2. Repository & Package Boundaries

To prevent premature packaging overhead during the Foundation Sprint while preserving clear future extraction seams (see [ADR-0002](./adr/0002-repository-layout-and-modular-monolith-start.md)):

- **`src/kerno/` [Implemented in M0 / Hardened in M0.2]:** Cohesive Python package containing internal subpackages aligned with future split targets:
  - `kerno.models` — Pydantic v2 domain schemas (`TaskRecord`, `WorkflowState`, `TaskEvent`, `AgentResult`, `ReviewFinding`, `TokenUsage`, `ProviderRequest`, `ProviderResponse`, `ProviderFailureMetadata`, `VerificationCheck`, `VerificationCheckEvidence`, `VerificationResultPayload`; `AgentMessage` is planned for M1).
  - `kerno.state_machine` — Pure deterministic workflow transition table and validation guards.
  - `kerno.auth` — Approval authorization boundary (`ApprovalAuthorizer`, `AuthorizationResult`, and local-CLI `TrustedLocalUserAuthorizer`).
  - `kerno.security` — Secret-redaction filters (`redact_text`, `redact_value`, `RedactingLogFilter`) protecting logs, exceptions, and all persisted SQLite text/JSON fields.
  - `kerno.storage` — `TaskEventStore` protocol and thread-safe `SQLiteTaskEventStore` implementation with optimistic CAS.
  - `kerno.providers` — `ProviderAdapter` protocol and deterministic `MockProvider`.
  - `kerno.orchestrator` — `Orchestrator` service coordinating tasks, human approvals, transitions, events, and provider calls.
  - `kerno.config` — Environment-backed `Settings` with `SecretStr` credential slots and `ConfigError` validation.
  - `kerno.verify` — Stateless Docker sandbox runner (`DockerVerifier`) executing fixed allowlisted checks (`pytest`, `ruff_check`, `ruff_format_check`) via `--entrypoint=python` without coupling `models` or `orchestrator` to Docker (`ADR-0012`, `ADR-0013`).
  - `kerno.cli` — CLI entry point (`kerno`).
- **`packages/` & `apps/` [Target Extraction Boundaries for M1+]:** Documented monorepo targets (`orchestrator`, `providers`, `agent_runtime`, `verification`, `project_memory`, `apps/backend`, `apps/frontend`) into which modules graduate only when an independent deployment boundary or dependency isolation requirement justifies separate distribution artifacts.

---

## 3. Deterministic Workflow State Machine [Implemented in M0]

Workflow progression is governed by an explicit, finite transition graph rather than free-form agent control loops:

```mermaid
stateDiagram-v2
    [*] --> PENDING: "create_task"
    PENDING --> PLANNING: "start_planning"
    PENDING --> CANCELLED: "cancel"

    PLANNING --> IMPLEMENTING: "plan_approved"
    PLANNING --> AWAITING_APPROVAL: "require_human_approval"
    PLANNING --> FAILED: "abort_unrecoverable"
    PLANNING --> CANCELLED: "cancel"

    AWAITING_APPROVAL --> IMPLEMENTING: "human_approved"
    AWAITING_APPROVAL --> PLANNING: "human_requested_revision"
    AWAITING_APPROVAL --> CANCELLED: "human_rejected"

    IMPLEMENTING --> REVIEWING: "submit_for_review"
    IMPLEMENTING --> AWAITING_APPROVAL: "sensitive_action_requested"
    IMPLEMENTING --> FAILED: "abort_unrecoverable"
    IMPLEMENTING --> CANCELLED: "cancel"

    REVIEWING --> VERIFYING: "review_passed"
    REVIEWING --> IMPLEMENTING: "review_changes_requested (retry_count < max_retries)"
    REVIEWING --> FAILED: "retry_budget_exhausted"
    REVIEWING --> CANCELLED: "cancel"

    VERIFYING --> COMPLETED: "verification_passed"
    VERIFYING --> IMPLEMENTING: "verification_failed (retry_count < max_retries)"
    VERIFYING --> FAILED: "retry_budget_exhausted"
    VERIFYING --> CANCELLED: "cancel"

    COMPLETED --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
```

### Key State Machine Guarantees
- **Closed Transition Set:** Any transition not explicitly defined in `ALLOWED_TRANSITIONS` raises `InvalidStateTransitionError`.
- **Terminal Immutability:** `COMPLETED`, `FAILED`, and `CANCELLED` have zero outgoing transitions.
- **Deterministic Retry Ceiling:** Transitions back to `IMPLEMENTING` from `REVIEWING` or `VERIFYING` atomically increment `retry_count` and are blocked once `retry_count >= max_retries` (forcing transition to `FAILED` instead of infinite loops). `TaskRecord.max_retries` is bounded (`0 <= max_retries <= 20`).
- **Optimistic Concurrency & Field Ownership (`AUD-001`, `AUD-018`, `AUD-020`, `AUD-022`):**
  - *Workflow-owned fields (`state`, `retry_count`):* Modifiable **only** via `TaskEventStore.transition_task_and_append_events(...)`. `Orchestrator.transition_task` and transitioning `record_agent_result` calls validate through `WorkflowStateMachine` and then update only `(state, retry_count, updated_at)` inside SQLite `BEGIN IMMEDIATE` when `(expected_state, expected_retry_count)` match—preserving concurrent updates to `title`, `description`, `max_retries`, and `metadata`.
  - *Editable projection fields (`title`, `description`, `max_retries`, `metadata`):* Modifiable via `TaskEventStore.update_task_and_append_events(...)` with **complete expected-snapshot CAS** (`expected_task: TaskRecord`). The SQL `UPDATE` narrows its `SET` clause to editable fields plus `updated_at`, while the `WHERE` clause guards all snapshot columns (raising `ConcurrentModificationError` with `changed_fields` on conflict). Any attempt to alter `state` or `retry_count` is rejected with `PersistenceError` before executing `UPDATE tasks`.
  - *Retry-budget invariant (`max_retries >= retry_count`):* Reducing `max_retries` below the current `retry_count` via `update_task_and_append_events(...)` is rejected with `PersistenceError`, preserving `retry_count <= max_retries`.
  - *Immutable fields (`task_id`, `created_at`):* Never modified by any persistence operation; mismatches are rejected with `PersistenceError`.
  - *Shared last-modified audit timestamp (`updated_at`):* Updated by both `transition_task_and_append_events` and `update_task_and_append_events` whenever either operation commits a change.
  - *Non-transition event appends:* Accepted non-transition agent results, `AGENT_RESULT_REJECTED`, pre-dispatch `PROVIDER_REQUESTED`, and `VERIFICATION_RECORDED` (`from_state == to_state == VERIFYING`, `actor="verifier:docker"`, M2 Slice 5 in progress) use `TaskEventStore.append_event_if_task_matches`, checking `(state, retry_count)` atomically without modifying the `tasks` row.
- **Mandatory Approval Pause & Authority Boundary:** Sensitive actions transition into `AWAITING_APPROVAL`, halting autonomous progression until `approve_task` or `reject_task` is authorized by the configured `ApprovalAuthorizer`. Local CLI defaults to `TrustedLocalUserAuthorizer` under a trusted-local-user assumption (unauthenticated operator label); remote/multi-user deployments must inject an authenticated `ApprovalAuthorizer`. AI-generated `AgentResult` submissions and non-human actors cannot exit `AWAITING_APPROVAL`.
- **Stage-Role Locking & Pre-Acceptance Validation:** Active states enforce strict `PLANNING -> ARCHITECT`, `IMPLEMENTING -> DEVELOPER`, `REVIEWING -> REVIEWER`, and `VERIFYING -> VERIFIER` role alignment prior to provider invocation and on all `record_agent_result` submissions. Every non-null `recommended_next_state` is validated against role/status rules and `WorkflowStateMachine` legality *before* `AGENT_RESULT_RECORDED` is emitted, regardless of `apply_recommended_transition`. Invalid submissions emit `AGENT_RESULT_REJECTED` (and never contribute to `AGENT_RESULT_RECORDED` token accounting).

---

## 4. Persistence & Crash Recovery Architecture

### 4.1 Event-Sourced Ledger + Projection [Implemented in M0 / Hardened in M0.2]
SQLite runs in **WAL mode** (`PRAGMA journal_mode=WAL`) with `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`, and a `threading.RLock` guarding shared connection operations. Every mutation executes inside a single `BEGIN IMMEDIATE` transaction whose context manager rolls back on **any** `BaseException` (including `KeyboardInterrupt`, `SystemExit`, and `asyncio.CancelledError`) and re-raises the original interruption/cancellation unmodified without wrapping it into `PersistenceError`. Mutations operate across two core tables:

1. **`tasks` (Current State Projection):** Stores `task_id`, `title`, `description`, `state`, `retry_count`, `max_retries`, `created_at`, `updated_at`, and redacted `metadata_json`. Enables O(1) indexed queries for current task status.
2. **`task_events` (Append-Only Event Log):** Stores `sequence_id` (monotonic integer PK), `event_id` (UUID), `task_id` (FK), `event_type`, `from_state`, `to_state`, `actor`, redacted `payload_json`, and `created_at`. SQLite triggers block SQL `UPDATE`/`DELETE` at the schema level (application/DB-level append-only enforcement; cryptographic tamper-evidence is deferred to M2+).

### 4.2 Restart Recovery Flow [Implemented in M0]
When KERNO restarts:
1. A new `Orchestrator` instance attaches to the SQLite database via `SQLiteTaskEventStore`.
2. `get_task(task_id)` and `get_events(task_id)` restore exact workflow state, retry counters, and complete structured agent/provider history (including persisted `TokenUsage`, `raw_response_id`, `latency_ms`, and `PROVIDER_FAILED` events).
3. *[Planned for M1+]* Projection-vs-event-log integrity reconciliation and forward SQLite schema migration execution (`schema_migrations` currently validates version compatibility `<= 1` and defers automated v1->v2 migrations to M1).

### 4.3 Future PostgreSQL Migration Path [M3+]
Because the orchestrator depends exclusively on the `TaskEventStore` protocol (`packages/orchestrator` port), introducing PostgreSQL requires implementing a `PostgresTaskEventStore` adapter using identical schema semantics and transactional boundaries without changing orchestration code.

---

## 5. Structured Inter-Agent Messaging & Provider Abstraction

### 5.1 Provider Interface [Implemented in M0 / Hardened in M0.2]
The orchestrator invokes models strictly through `ProviderAdapter`:
- Accepts a typed `ProviderRequest` (`request_id`, `task_id`, `role`, `system_instruction`, `prompt`, `context_artifacts`, `max_output_tokens`, `timeout_seconds`, `metadata`).
- Returns a typed `ProviderResponse` (`request_id`, `provider_name`, `model_name`, `agent_result`, `usage`, `raw_response_id`, `latency_ms`, `failure`).
- Enforces structured `AgentResult` output validation (`role`, `status`, `summary`, `artifacts`, `findings`, `recommended_next_state`, `confidence`) plus response `request_id` and `role` matching.
- **M1-A Provider Contract Preflight (Required before real adapters):** Every provider response must verify all four adapter-binding invariants before acceptance:
  - `response.request_id == request.request_id` *(enforced today)*
  - `response.agent_result.role == request.role` *(enforced today)*
  - `response.provider_name == invoked_adapter.name` *(required M1-A enforcement)*
  - `response.model_name == invoked_adapter.model_name` *(required M1-A enforcement)*
- Persists `usage`, `raw_response_id`, and `latency_ms` in `AGENT_RESULT_RECORDED` events, and pairs failed provider invocations with `PROVIDER_FAILED` events.

### 5.2 Multi-Model Pipeline (M1+ Target Flow)
1. **Product Architect (OpenAI / Codex adapter):** Receives sanitized goal -> outputs specification, task graph, and acceptance criteria.
2. **Primary Developer (Google Gemini adapter):** Works inside an isolated Git worktree after a pre-task Git checkpoint -> emits patch/file edits and self-check evidence.
3. **Independent Reviewer (Anthropic Claude adapter):** Receives git diff + specification (enforced different model family from Developer) -> outputs structured `ReviewFinding` list with severity and concrete line evidence.
4. **Verification Engine (Deterministic Python runner, M2 Slice 5 in progress):** Runs fixed allowlisted `pytest`, `ruff check`, and `ruff format --check` checks inside hardened non-root Docker containers (`kerno workspace verify --check/--fail-fast` and `kerno task verify`) and records immutable `VERIFICATION_RECORDED` events with bounded redacted excerpts (`ADR-0013`). Static analysis/security scanners (`mypy`/`pyright`, `Bandit`, `Gitleaks`) and cryptographic hash-chaining remain deferred.

### 5.3 Token Accounting, Budget Policy & Future Provider Extensions [M1+ Design]
- **Observed Token Aggregation (M0.2):** `Orchestrator.get_task_token_usage(task_id)` sums `input_tokens` and `output_tokens` across recorded `AGENT_RESULT_RECORDED` events without hardcoding vendor pricing.
- **Future Task Token & Cost Limits (M1+):** Before dispatching a real provider request, Milestone 1 will evaluate cumulative `TokenUsage` (via `get_task_token_usage`) and cumulative estimated USD cost (computed from a configurable, externalized provider-pricing table—never hardcoded into core logic) against per-task `max_total_tokens` / `max_cost_usd` ceilings. Reaching a ceiling will deterministically halt autonomous execution into `AWAITING_APPROVAL` or `FAILED` before calling an external API.
- **Async, Streaming, UTC & Payload Hardening (M1–M3):** Milestone 1+ will extend `ProviderAdapter` with async execution (`execute_async`), cancellation tokens, streaming progress callbacks, UTC datetime validation on all model timestamps, untrusted-input prompt delimiters, and bounded payload sizes (`artifacts`, `findings`, `metadata`).
- **Provider-Dispatch Race & M1-A Execution-Claim / Lease Boundary (`AUD-018`):** Checking stage alignment and calling `append_event_if_task_matches` for `PROVIDER_REQUESTED` before `provider.execute()` detects already-committed state changes prior to dispatch, **but does not make external provider execution atomic**, because outbound HTTP API calls cannot join a SQLite `BEGIN IMMEDIATE` transaction. Two concurrent workers can still pass pre-dispatch checks simultaneously or a task can transition mid-flight. Before enabling real paid API dispatch in Milestone 1-A, `schema_migrations` (`v2`) will introduce task execution leases (`active_lease_id`, `lease_owner`, `lease_expires_at`): `execute_provider_step()` will atomically claim the lease inside `BEGIN IMMEDIATE` alongside `PROVIDER_REQUESTED`, bound `request.timeout_seconds <= lease_ttl`, fence result recording against `(task_id, active_lease_id, expected_state, expected_retry_count)`, and release the lease on completion, failure, or cancellation.

---

## 6. Workspace Isolation & Execution Topology (M2+ Target)

```text
+-------------------------------------------------------------------+
| HOST CONTROL PLANE (Python Orchestrator + FastAPI + SQLite/PG)    |
|  - Holds API credentials (never mounted inside agent sandboxes)   |
|  - Owns Git repository metadata & creates pre-task Git checkpoints |
+---------------------------------+---------------------------------+
                                  | Structured JSON / Tool Intents
                                  v
+-------------------------------------------------------------------+
| ISOLATED EXECUTION SANDBOX (Git Worktree + Docker Container)      |
|  - Mounted workspace: .worktrees/<task_id> on branch kerno/<task_id> |
|  - Restricted filesystem & non-root user                          |
|  - Default-deny outbound network (allowlist package proxies only) |
|  - Command allowlist + timeout + resource limits                  |
+-------------------------------------------------------------------+
```

**Critical Security Invariant:** Provider API keys remain inside the host control plane (or dedicated secret proxy) and are **never injected into the agent's untrusted workspace environment** where generated code or prompt-injected scripts could exfiltrate them.

---

## 7. Selected Technology Stack Rationale

| Layer | Technology | Rationale |
| --- | --- | --- |
| **Core Language** | Python 3.12+ | Dominant AI/SDK ecosystem, clean typing (`Self`, `Protocol`, `StrEnum`), fast iteration, strong subprocess/async support. |
| **Schemas & Validation** | Pydantic v2 | Strict validation of untrusted agent outputs, JSON schema generation, fast Rust-backed serialization (`pydantic-core`). |
| **Persistence (Initial)** | SQLite (WAL) | Zero external setup for local-first developer adoption, transactional ACID guarantees, clean migration seam to PostgreSQL. |
| **HTTP API (M1/M3)** | FastAPI | Native Pydantic v2 integration, OpenAPI contract generation for TypeScript clients, SSE/WebSocket support. |
| **Frontend (M3+)** | React + TypeScript + Vite | Strong typing from OpenAPI schemas, fast local dev server, proven web control-center ergonomics. |
| **Isolation (M2+)** | Git Worktrees + Docker | Git worktrees isolate parallel branches cleanly; Docker provides filesystem, process, resource, and network sandboxing. |
| **Quality & Security** | Pytest, Ruff, Bandit, Playwright | Fast unified linting/formatting (Ruff), thorough unit/integration/E2E testing (Pytest + Playwright), static security checks. |

Kubernetes, distributed message brokers (Kafka/RabbitMQ), and microservices are **explicitly excluded** until single-node modular architecture hits real multi-tenant throughput limits.
