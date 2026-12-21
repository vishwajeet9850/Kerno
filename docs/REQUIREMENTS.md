# AUTOFOUNDRY — Technical Requirements

> **Scope Legend:**  
> - **[M0 — Implemented]** Delivered and verified in the Foundation Sprint (Milestone 0).  
> - **[M1+ — Proposed]** Planned for subsequent milestones per [ROADMAP.md](./ROADMAP.md).

---

## 1. Functional Requirements

### 1.1 Task & Workflow Orchestration
- **FR-001 [M0]:** The platform shall allow creating a structured engineering task with a unique identifier, title, description, maximum retry budget, and initial state (`PENDING`).
- **FR-002 [M0]:** All workflow lifecycle transitions shall pass through a deterministic state machine that explicitly enumerates allowed `(from_state, to_state)` pairs and rejects invalid transitions with a typed domain error.
- **FR-003 [M0]:** The orchestrator shall enforce deterministic retry limits (`0 <= retry_count <= max_retries <= 20`) and optimistic CAS concurrency checks to prevent infinite execution loops or conflicting state overwrites.
- **FR-004 [M1+]:** The orchestrator shall schedule multi-stage agent pipelines (`Architect -> Developer -> Reviewer -> Verification`) using structured `AgentMessage` task-assignment envelopes.
- **FR-005 [M0.2 / M1+]:** The orchestrator shall enforce human-in-the-loop approval pauses (`AWAITING_APPROVAL`) requiring explicit human `approve_task` / `reject_task` operations (`[M0.2]`) before destructive, externally consequential, or production-impacting actions execute (`[M2+]`).

### 1.2 Persistence & State Recovery
- **FR-010 [M0]:** Every task creation, state transition, provider invocation, and agent result shall be recorded as an immutable, ordered entry in an append-only event log backed by SQLite.
- **FR-011 [M0]:** Task state projections shall update atomically within the same database transaction as the corresponding event append so crashes cannot leave orphaned transitions.
- **FR-012 [M0]:** Restarting the application against an existing SQLite database shall deterministically reconstruct full task state and event history without in-memory state loss.
- **FR-013 [M2+]:** Persistence interfaces shall remain database-backend agnostic so a PostgreSQL repository adapter can replace SQLite without modifying orchestration logic.

### 1.3 Provider & Agent Runtime Abstraction
- **FR-020 [M0]:** Provider interactions shall pass through an abstract `ProviderAdapter` protocol decoupled from OpenAI, Google, Anthropic, or any third-party SDK.
- **FR-021 [M0]:** An offline `MockProvider` shall implement the `ProviderAdapter` contract, allowing end-to-end orchestration tests and CLI verification with zero external network calls or API credit expenditure.
- **FR-022 [M0 / M0.2]:** Provider requests and responses shall use strict Pydantic v2 models capturing `request_id`, provider/model identifiers, structured prompt/context payload, `timeout_seconds`, validated `AgentResult`, `TokenUsage`, `raw_response_id`, `latency_ms`, and `ProviderFailureMetadata`, persisted in the event ledger.
- **FR-023 [M1+]:** Production adapters shall support officially authorized authentication mechanisms only (API keys, cloud IAM/ADC/Workload Identity, or authorized platform OAuth) as defined in [PROVIDER_INTEGRATIONS.md](./PROVIDER_INTEGRATIONS.md), and support asynchronous/streaming execution and cancellation.

### 1.4 Verification, Memory & Surfaces
- **FR-030 [M0]:** A command-line interface (`autofoundry`) shall expose task creation, status inspection, event history inspection, valid/invalid transition validation, and mock-provider step execution.
- **FR-031 [M2+]:** An automated verification engine shall execute project tests, linters, type checks, and security scans in isolated workspaces and record immutable `VerificationResult` artifacts.
- **FR-032 [M2+]:** Git worktree isolation and pre-task Git checkpoints shall isolate concurrent or experimental code modifications from the user's primary branch.
- **FR-033 [M3+]:** A FastAPI backend and React/TypeScript/Vite web frontend shall expose real-time task progress, diffs, event timelines, cost tracking, and approval gates.

---

## 2. Non-Functional Requirements

### 2.1 Reliability & Determinism
- **NFR-001 [M0]:** State transitions must be strictly deterministic and atomic; partial state writes on error or interruption must roll back cleanly.
- **NFR-002 [M0]:** Core orchestration tests must execute deterministically offline with 100% pass rate and zero reliance on live external LLM responses.

### 2.2 Security & Compliance
- **NFR-010 [M0 / M0.2]:** No API keys, OAuth tokens, passwords, or `.env` files containing secrets may be committed to version control or emitted in logs, exceptions, or persisted SQLite events (`autofoundry.security` redaction + `SecretStr` configuration).
- **NFR-011 [M0+]:** All agent outputs and repository contents must be treated as untrusted input, validated against strict schemas (`AgentResult` role/status/transition consistency in M0.2), and delimited against prompt injection (`[M1+]`) before entering orchestration or sandbox execution (`[M2+]`).
- **NFR-012 [M1+]:** Provider integrations must strictly honor vendor Terms of Service (no consumer OAuth token extraction, subscription pooling, or private endpoint reverse-engineering).
- **NFR-013 [M2+]:** Code execution by autonomous agents must be confined to isolated workspaces/containers with explicit command allowlists and filesystem boundaries.

### 2.3 Maintainability & Portability
- **NFR-020 [M0]:** Target runtime is Python 3.12+ with strict static typing annotations, Ruff formatting/lint compliance, and clean module boundaries.
- **NFR-021 [M0]:** Cross-platform compatibility across Windows, Linux, and macOS for the core orchestrator and CLI (no hard dependency on POSIX-only shell tools in core Python code).
- **NFR-022 [M0]:** Minimal dependency footprint in Milestone 0; FastAPI, Docker SDKs, and frontend build dependencies are added only when their milestone begins.

### 2.4 Observability & Cost Control
- **NFR-030 [M0]:** Every event carries a UTC timestamp, monotonic/unique sequence ordering, task ID, event type, actor/role, and structured JSON payload.
- **NFR-031 [M1+]:** Observed token counts (`TokenUsage`), externally configured model cost estimates, and retry counts shall be tracked per task and enforced deterministically against configurable ceilings prior to provider dispatch.
