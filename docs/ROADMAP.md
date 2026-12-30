# KERNO — Engineering Roadmap

> **Discipline:** Each milestone ships as a verified, testable increment. No milestone may skip security or verification gates to appear faster.

---

## Milestone 0 — Engineering Foundation *(Current Sprint)*

**Goal:** Establish repository structure, architecture/research/security documentation, and a minimal executable, offline-testable Python backend foundation.

- [x] Environment inspection & constraint discovery (Python 3.12.10, Git, Node.js; no Docker installed locally yet).
- [x] Competitive ecosystem research (Fusion, Consilium, OpenHands, Shep, Google Antigravity Teamwork).
- [x] Official provider authentication & ToS feasibility audit (OpenAI/Codex, Google Gemini/Vertex, Anthropic Claude).
- [x] Architecture, Requirements, Threat Model, Quality Standards, and ADR-0001..0005.
- [x] Repository layout, `pyproject.toml`, Ruff/Pytest config, `.env.example`, secure `.gitignore`.
- [x] Core `kerno` Python package: Pydantic v2 models, deterministic state machine, SQLite append-only event log, `ProviderAdapter` interface, offline `MockProvider`, `Orchestrator`, and CLI entry point.
- [x] Unit & integration tests proving state transitions, invalid-transition rejection, and restart state recovery.

**Exit Gate:** All unit/integration tests and Ruff lint/format checks pass cleanly; end-to-end foundation smoke check succeeds; Git changes inspected.

---

## Milestone 0.2 — Critical Foundation Hardening *(Current Sprint)*

**Goal:** Resolve all Milestone 0.1 audit findings (`AUD-001` through `AUD-010`) before adding real AI provider adapters.

- [x] Optimistic concurrency (`expected_state`, `expected_retry_count`) in `Orchestrator.transition_task` and `SQLiteTaskEventStore` (`AUD-001`).
- [x] Thread-safe `threading.RLock` + `PRAGMA busy_timeout = 5000` in `SQLiteTaskEventStore` (`AUD-002`).
- [x] Untrusted `AgentResult` status/role validation, active-state enforcement, and explicit `approve_task` / `reject_task` human gates (`AUD-003`).
- [x] Persistent `TokenUsage`, `raw_response_id`, `latency_ms`, and `PROVIDER_FAILED` event integrity + token aggregation helper (`AUD-004`).
- [x] Secret redaction (`kerno.security`) across logs, exceptions, `Settings` (`SecretStr`), and SQLite payloads (`AUD-005`).
- [x] SQLite task/event ID mismatch validation, accurate error mapping, schema-version guard, and safe read error wrapping (`AUD-006`).
- [x] `ConfigError` CLI handling for malformed env vars and bounded `TaskRecord.max_retries` (`AUD-007`).
- [x] No-progress termination and policy-derived step ceilings in `run_mock_lifecycle` (`AUD-008`).
- [x] Documentation synchronization and Windows direct-`.venv` DX fixes (`AUD-009`, `AUD-010`).

---

## Milestone 0.3 — Independent Audit Corrections

**Goal:** Address independent GPT-6 audit findings (`AUD-014` through `AUD-017`) and split Milestone 1 cleanly into provider plumbing (`M1-A`) and prompt/execution safety (`M1-B`).

- [x] Separate local operator identity from cryptographic authorization via `ApprovalAuthorizer` / `TrustedLocalUserAuthorizer`, log `auth_method`, and block AI `AgentResult` claims of `AgentRole.HUMAN` (`AUD-014`).
- [x] Sanitize all persisted SQLite fields (`title`, `description`, `actor`, `metadata_json`, `payload_json`), expand JSON/URL/Basic redaction patterns, reject secret tokens in identifiers, and document pattern-detection limits (`AUD-015`).
- [x] Validate `AgentResult` before acceptance, emit `AGENT_RESULT_REJECTED` on invalid submissions, and commit accepted result + transition atomically in one transaction (`AUD-016`).
- [x] Enforce strict stage-role mapping (`PLANNING->ARCHITECT`, `IMPLEMENTING->DEVELOPER`, `REVIEWING->REVIEWER`, `VERIFYING->VERIFIER`) before provider invocation and on all `record_agent_result` calls (`AUD-017`).

---

## Milestone 0.3.1 — Independent Audit Follow-up

**Goal:** Close cross-store concurrency and pre-acceptance recommendation validation gaps (`AUD-018`, `AUD-019`) and specify the M1-A execution-lease boundary before real provider integrations.

- [x] Add `TaskEventStore.append_event_if_task_matches` inside SQLite `BEGIN IMMEDIATE` so non-transition accepted results, `AGENT_RESULT_REJECTED`, and pre-dispatch `PROVIDER_REQUESTED` verify `(state, retry_count)` atomically without overwriting newer task fields (`AUD-018`).
- [x] Unconditionally validate every non-null `recommended_next_state` before recording `AGENT_RESULT_RECORDED`, regardless of `apply_recommended_transition`, keeping `AGENT_RESULT_REJECTED` separate from accepted token accounting (`AUD-019`).
- [x] Verify cross-store concurrency blocking and raw SQLite ordering with deterministic tests, and design the M1-A execution-claim / lease fence for external provider dispatch (`AUD-018`).

---

## Milestone 0.3.2 — Persistence Concurrency & Interruption Hardening

**Goal:** Eliminate lost updates to editable task projection fields during workflow transitions (`AUD-020`), guarantee transaction rollback on `BaseException` (`AUD-021`), and specify M1-A provider contract preflight checks.

- [x] Add narrow `TaskEventStore.transition_task_and_append_events` updating only workflow-owned columns (`state`, `retry_count`, `updated_at`) while preserving concurrent edits to `title`, `description`, `max_retries`, and `metadata` (`AUD-020`).
- [x] Protect full-projection updates (`update_task_and_append_events`) with mandatory complete expected-snapshot CAS (`expected_task`) reporting conflicting `changed_fields` (`AUD-020`).
- [x] Catch `BaseException` in `SQLiteTaskEventStore._transaction()` so `KeyboardInterrupt`, `SystemExit`, and `asyncio.CancelledError` roll back active transactions and re-raise unmodified without poisoning the connection (`AUD-021`).
- [x] Document M1-A provider contract preflight checks (`response.request_id`, `response.provider_name`, `response.model_name`, `response.agent_result.role`).

---

## Milestone 0.3.3 — Strict Field Ownership Enforcement

**Goal:** Enforce strict separation between workflow-owned fields and editable projection fields in `SQLiteTaskEventStore` (`AUD-022`), preserving `retry_count <= max_retries` and documenting shared `updated_at` semantics.

- [x] Reject `state` and `retry_count` changes inside `update_task_and_append_events` (and `update_task_and_append_event`) with `PersistenceError` before executing `UPDATE tasks`, keeping `transition_task_and_append_events` as the sole mutator of workflow-owned fields (`AUD-022`).
- [x] Reject editable-field updates that reduce `max_retries < retry_count` with `PersistenceError`, preserving the invariant `retry_count <= max_retries` (`AUD-022`).
- [x] Narrow the SQL `UPDATE tasks SET` clause in `update_task_and_append_events` to editable columns plus `updated_at` while retaining full-snapshot CAS in the `WHERE` clause and `created_at` immutability checks (`AUD-022`).
- [x] Document strict AUD-022 field ownership, `updated_at` audit-timestamp semantics, and retry-budget policy across `docs/ARCHITECTURE.md`, `docs/ROADMAP.md`, `docs/adr/0003-...md`, and `docs/MILESTONE_0_3_3_CORRECTIONS_REPORT.md`.

---

## Milestone 1 — Real Provider Adapters & Controlled Prompt Execution *(M1-A & M1-B In Progress)*

> **Safety Gate:** Milestone 1 is divided into **M1-A** (adapter infrastructure) and **M1-B** (prompt & output safety). **Unrestricted autonomous user-prompt execution must NOT be enabled until all M1-B requirements are complete.**

### Milestone 1-A — Official Provider Adapters, Auth & Connectivity *(Incomplete)*
- [x] Implement first official API adapter (`GeminiProvider` over HTTPS REST using `x-goog-api-key` header auth, same-origin HTTPS redirect restriction, strict nested response validation, and injectable offline transport).
- [x] Implement official OpenAI Responses API adapter (`OpenAIProvider` over `POST https://api.openai.com/v1/responses` using `Authorization: Bearer` header auth, shared abortable HTTPS transport, strict nested validation, and injectable offline transport).
- [x] Implement official Anthropic Messages API adapter (`AnthropicProvider` over `POST https://api.anthropic.com/v1/messages` using `x-api-key` and `anthropic-version: 2023-06-01` headers, shared abortable HTTPS transport, `refusal`/`stop_reason` validation, HTTP `529` overloaded retry, and injectable offline transport).
- [x] Add `kerno doctor --provider {mock,gemini,openai,anthropic} [--live]` separating config validation from read-only live connectivity checks (no user prompts or tools; live `gemini-3.5-flash-lite` Architect/Developer/Reviewer calls verified; **live OpenAI and Anthropic API checks not yet executed**).
- [x] Implement explicit missing-usage accounting (`usage: None`, `usage_missing: True`, `get_task_usage_summary()`), structured retryable-vs-fatal `ProviderError` subclasses, and bounded `RetryPolicy`.
- [x] Enforce full 4-field M1-A Provider Contract Preflight checks (`response.request_id == request.request_id`, `response.provider_name == invoked_adapter.name`, `response.model_name == invoked_adapter.model_name`, `response.agent_result.role == request.role`).
- [x] Implement real end-to-end in-flight HTTP cancellation via `CancellationToken`, `CancellableProviderAdapter`, non-blocking TCP `connect_ex`, non-blocking TLS `do_handshake()`, and `select.select` socket polling (`docs/adr/0006-synchronous-abortable-http-cancellation.md`; verified offline on Windows for stalled TLS handshake and in-flight response waits; `socket.getaddrinfo` DNS lookup remains synchronous).
- [ ] Implement official cloud IAM/ADC wiring and streaming/async contracts (`AUD-011`).
- [ ] Implement per-role model configuration & routing (`architect`, `developer`, `reviewer`) with `cross_family` validation (ensuring Reviewer family != Developer family).
- [ ] Add externalized deployment pricing catalog for cost estimation (no hardcoded pricing).
- [ ] Add forward SQLite schema migration runner (`schema_migrations` v1 -> v2+) with atomic task execution leases (`active_lease_id`, `lease_owner`, `lease_expires_at`) fencing `provider.execute()` and response persistence (`AUD-018`), plus UTC datetime normalization (`AUD-012`).
- [ ] Execute opt-in live `kerno doctor --provider {openai,anthropic} --live` checks once official API keys are supplied (live `gemini-3.5-flash-lite` Architect/Developer/Reviewer calls verified with `responseJsonSchema`).

### Milestone 1-B — Prompt Execution, Injection Defenses & Runtime Guardrails *(Incomplete)*
- [x] Implement single-step user-facing planning CLI (`kerno task plan <task_id> --provider {mock,gemini,openai,anthropic} [--prompt TEXT]`) submitting one explicit-provider `ARCHITECT` planning request, validating and persisting the result, and pausing in `AWAITING_APPROVAL` for human `approve` / `reject` (offline-verified; no routing, loops, payload-size limits, or tools).
- [x] Implement single-step proposal-only Developer CLI (`kerno task develop <task_id> --provider {mock,gemini,openai,anthropic} [--prompt TEXT]`) requiring `IMPLEMENTING` state and a latest approved `ARCHITECT` plan event (`APPROVAL_GRANTED` from `AWAITING_APPROVAL -> IMPLEMENTING`), delimiting task and plan inside `<untrusted_input>`, persisting the validated `AgentResult` without applying changes or auto-advancing workflow state (offline-verified; no shell, filesystem, repo, or tool access).
- [x] Implement single-step proposal-only Reviewer CLI (`kerno task review <task_id> --provider {mock,gemini,openai,anthropic} [--prompt TEXT]`) requiring a valid approved `ARCHITECT` plan and a subsequent `ResultStatus.SUCCESS` `DEVELOPER` proposal, delimiting task, plan, and proposal inside `<untrusted_input>`, persisting one validated `REVIEWER` result (with structured `ReviewFinding` support) in `REVIEWING` without running tests, claiming code was applied/verified, or auto-advancing state (offline-verified; no shell, filesystem, repo, or tool access).
- [ ] Enable actual user-prompt execution for the structured `Architect -> Developer -> Reviewer` loop (`AgentMessage` handoffs) strictly under M1-B guardrails.
- [ ] Implement untrusted-input prompt-injection boundaries (`<untrusted_input>` delimiting separating system instructions from user prompts and repo content).
- [x] Enforce UTF-8 byte payload-size limits across `ProviderRequest` (`prompt`, `system_instruction`, `context_artifacts`, `metadata`) and `AgentResult` / `ReviewFinding` (`summary`, `artifacts`, `findings`, `metadata`, `AUD-013`) before provider dispatch and before persistence, rejecting oversized payloads explicitly without silent truncation or echoing raw oversized/secret values.
- [x] Implement read-only projection-vs-event-log integrity reconciliation (`check_task_integrity`, `check_store_integrity`, `kerno task integrity [TASK_ID]`) verifying `state`, `retry_count`, `created_at`, `updated_at`, retry bounds, event ordering, and transition chain continuity without mutating data or events (offline-verified).
- [ ] Enforce strict schema output validation and rejection logging (`AGENT_RESULT_REJECTED`) on real LLM outputs.
- [ ] Enforce tool permission boundaries (no host shell or un-sandboxed filesystem writes until Milestone 2).

**Exit Gate:** Deterministic offline mock suite + gated integration tests against official API endpoints pass; M1-B prompt/payload/output guardrails verified; zero secrets in logs/SQLite.

---

## Milestone 2 — Git Worktree Isolation, Docker Sandbox & Verification Engine

**Goal:** Enable safe autonomous code modification, test execution, and adversarial verification inside isolated workspaces.

- [x] Implement the standalone workspace manager for clean-checkout checks, per-task Git worktrees (`kerno/<task_id>`), base-commit checkpoints, status, and safe removal (M2 Slices 1-3; local metadata is not yet correlated with `task_events`).
- [x] Add read-only patch validation and explicit, SHA-256-verified patch application inside a clean task worktree (M2 Slices 2-3; no agent command execution).
- [x] Implement Docker container sandbox (`kerno workspace verify`, M2 Slice 4: non-root numeric `UID:GID` defaulting to `65534:65534`, `--entrypoint=python`, resource caps, `--network=none`, read-only rootfs with bounded writable `/tmp`, read-only task worktree mount only, zero host API keys, bounded redacted output, and required `.github/workflows/docker-verify.yml` real-Docker smoke test).
- [x] Implement deterministic `VerificationEngine` (M2 Slice 5) running fixed allowlisted `pytest`, `Ruff check`, and `Ruff format --check` checks inside the hardened non-root Docker sandbox (`kerno workspace verify --check/--fail-fast` and `kerno task verify`), persisting immutable `VERIFICATION_RECORDED` events (CAS-checked against `VERIFYING`, schema stays v1, no auto-transitions, no arbitrary commands; offline suite and real-Docker CI run `51830630403` passed).
- [ ] Deferred security & static-analysis checks: type checks (`mypy`/`pyright`), `Bandit`, and `Gitleaks` (not yet implemented).
- [ ] Optional cryptographic event hash-chaining for tamper-evident local provenance (`AUD-012`, deferred).
- [x] Implement CLI human approval/rejection flow for verified workspace changes (M2 Slice 6: `VERIFYING -> AWAITING_APPROVAL -> COMPLETED | CANCELLED | IMPLEMENTING` via `kerno task request-approval --repo`, `approve-verified --repo`, and `reject-verified`, requiring non-stale passing `VERIFICATION_RECORDED` evidence pinned to a SHA-256 worktree snapshot with `ignored_policy="included"`, mid-run drift rejection, `ApprovalAuthorizer`, retry limits, redaction, and CAS; rejection leaves worktree and `main` unchanged; never merges, pushes, or runs destructive actions).
- [x] Implement validated Developer `ProposedPatch` and explicit task-correlated patch application (M2 Slice 7 Part 1, ADR-0015: `EventType.PATCH_APPLIED`, `kerno task apply-patch --repo --expected-sha256` using read-only `apply_check()` and SHA-256-verified `apply()`, keeping `models` and `orchestrator` free of Git).
- [x] Implement safe human-invoked verification retry preparation and exact patch revert (M2 Slice 7 Part 2, ADR-0016: `PATCH_REVERT_REQUESTED` / `PATCH_REVERTED`, `kerno task prepare-retry --repo`, `git apply --reverse` only after live worktree fingerprint verification, preserving ignored files, `main`, and failed verification evidence, enforcing `max_retries` with CAS, crash-recoverable ordering).
- [x] Implement bounded read-only worktree diff review and current-attempt-only retry feedback (M2 Slice 8, ADR-0017: `WorktreeDiffContext`, optional `--repo` on `kerno task review`, `Orchestrator.get_current_retry_feedback()`, automatic bounded/redacted current-attempt Reviewer findings and latest failed verification injection into `develop_task()`, `<untrusted_input>` framing, tracked/untracked/ignored `.env` / `.env.*` exclusion and pathspec-scoped in-memory redaction including short/numeric sensitive keys before truncation, fail-closed omission on unscannable/oversized/binary/symlink `.env` files, and post-collection fingerprint verification; **offline-verified with mock providers only — does not claim real Docker execution, auto-retry, merge, push, or shell execution**).
- [ ] Run and pass the end-to-end M2 exit-gate acceptance test (isolated worktree edits -> failed verification -> Reviewer feedback & retry -> passing verification -> human approval, leaving `main` untouched and leaking zero secrets; `scripts/verify_m2_exit_gate.py` and `.github/workflows/docker-verify.yml` check added on branch using real Git worktrees, real Docker, and clearly labeled scripted `MockProvider` outputs — **not yet run against a live Docker daemon or CI**).
- [ ] HTTP API/UI approval endpoints and guarded merge, push, and destructive-operation execution (deferred; local CLI flow only in M2 Slice 6).
- [ ] Implement stagnation / oscillation detection in the orchestrator.

**Exit Gate:** Acceptance test proves an agent modifies code in an isolated worktree, fails verification, iterates with Reviewer feedback, passes verification, and awaits human approval without touching `main` or leaking secrets. *(Not yet met — full end-to-end acceptance workflow pending.)*

---

## Milestone 3 — FastAPI Control Plane, Persistent Memory & Web Console

**Goal:** Deliver a great developer UX and persistent cross-task project memory.

- [ ] Build `apps/backend` FastAPI server exposing REST + SSE/WebSocket APIs backed by the `Orchestrator` and `TaskEventStore`.
- [ ] Implement `packages/project_memory` storing architectural decisions, codebase maps, and learned failure patterns across tasks.
- [ ] Build `apps/frontend` (React + TypeScript + Vite) consuming generated OpenAPI client types: task board, live event timeline, diff & review viewer, cost dashboard, and approval controls.
- [ ] Add Playwright acceptance tests for critical UI workflows.
- [ ] Implement `PostgresTaskEventStore` adapter alongside SQLite so teams can run shared servers.

**Exit Gate:** Full-stack E2E Playwright + Pytest verification passes against both SQLite and PostgreSQL backends.

---

## Milestone 4 — Commercial Cloud & Enterprise Readiness

**Goal:** Prepare KERNO for multi-tenant hosted cloud and team subscriptions.

- [ ] Multi-tenant authentication, RBAC, workspace isolation, and encrypted per-tenant credential vault (BYOK + official linked billing such as Claude Platform OAuth where authorized).
- [ ] Remote ephemeral sandbox orchestration (cloud VMs / container pools).
- [ ] Usage metering, rate limiting, audit log exports, and compliance hardening (SOC2/ZDR-aligned provider configs).
- [ ] Production deployment templates and observability (OpenTelemetry traces/metrics).
