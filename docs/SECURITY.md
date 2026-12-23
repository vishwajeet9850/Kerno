# KERNO — Security Architecture & Threat Model

> **Security Posture:** Security controls are designed into the platform from Milestone 0. No autonomous execution feature may ship without matching isolation and authorization guardrails.

---

## 1. Trust Boundaries

KERNO defines five explicit trust boundaries:

1. **TB-1 — Control Plane vs. External User Input:** Product prompts, CLI arguments, API payloads, and configuration files are validated strictly via Pydantic v2 models before entering state transitions.
2. **TB-2 — Control Plane vs. Repository & External Content (Untrusted Data):** Source files, `README`s, Git commit messages, issue comments, web fetches, and CI logs inside target repositories are **untrusted data** capable of carrying prompt injection payloads.
3. **TB-3 — Control Plane vs. Agent Outputs:** Structured JSON or text returned by any LLM provider is **untrusted input**; it can propose actions or state transitions, never execute arbitrary Python, shell commands, or state jumps directly.
4. **TB-4 — Control Plane vs. Execution Sandbox:** Agent file edits, builds, and tests run in isolated workspaces (Git worktrees + containers in M2+). Secrets (`OPENAI_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, DB credentials) reside strictly in the host control plane and **must never be injected into agent sandbox environment variables**.
5. **TB-5 — Autonomous Routine Execution vs. Consequential External Actions:** Routine coding, linting, and local tests run autonomously within workspace limits; production deployments, force-pushes, external API spend spikes, workspace deletions, and external network writes require explicit human authorization (`AWAITING_APPROVAL`).

---

## 2. Threat Model (STRIDE + Agentic AI Risks)

| Threat ID | Category | Threat Scenario | Impact | Control / Mitigation | Status |
| --- | --- | --- | --- | --- | --- |
| **TH-01** | Prompt Injection (Indirect) | Malicious instructions hidden in repo comments, test fixtures, or dependency READMEs hijack Developer/Reviewer agent behavior. | Unauthorized code edits, secret exfiltration, misleading review approval. | Separate system instructions from repository data using explicit untrusted-content delimiters; never expose secrets to workspace; independent cross-model Reviewer + deterministic non-LLM Verification Engine gate completion. | **Documented (M0); Enforced in M1/M2** |
| **TH-02** | Malformed / Adversarial Agent Output | LLM emits invalid workflow state, path-traversal filename (`../../.env`), or shell injection inside tool parameters. | State corruption, host file overwrite, RCE. | Strict Pydantic v2 schema validation; closed `ALLOWED_TRANSITIONS` state machine; path canonicalization anchored inside worktree root (`M2`); no `shell=True` execution. | **State Machine + Pydantic (M0); Sandbox Path Guards (M2)** |
| **TH-03** | Credential / Secret Exposure | API keys or tokens accidentally committed to Git, logged to `task_events`, or leaked in CLI tracebacks. | Financial loss, unauthorized model usage, account suspension. | Strict `.gitignore` (`.env`, `*.db`, secrets); `.env.example` template with empty placeholders; `SecretStr` credential slots in `Settings`; log/exception/SQLite redaction across `title`, `description`, `actor`, `metadata_json`, and `payload_json` (`kerno.security`). | **Implemented in M0 / M0.2–M0.3 (pattern-based defense-in-depth)** |
| **TH-04** | Infinite Loops & Cost Runaway | Developer & Reviewer bounce indefinitely on failing code, exhausting tokens and API budget. | Financial exhaustion, DoS on orchestrator. | Deterministic `retry_count < max_retries` ceiling enforced in Python state machine (`M0`); per-task token/USD budget ceiling + stagnation detector (`M1+`). | **`max_retries` State Guard (M0); Cost Caps (M1+)** |
| **TH-05** | Destructive Repo / Host Modification | Agent executes `rm -rf`, `git push --force`, or modifies files outside target repo. | Data loss on user workstation or remote main branch. | Pre-task Git checkpoints (`M2`); isolated Git worktrees (`M2`); restricted command allowlist + container sandbox (`M2`); mandatory `AWAITING_APPROVAL` human gate for destructive/external actions (`M0` state + `M2` enforcement). | **`AWAITING_APPROVAL` State (M0); Worktree/Docker Sandbox (M2)** |
| **TH-06** | Tampered / Fabricated Verification Claims | Developer agent claims "all tests passed" without running them or modifies tests to trivially pass. | Broken or vulnerable code shipped as verified. | Verification executes in a deterministic non-LLM Verification Engine (`M2`); `task_events` append-only log records exact command, exit code, and output digest; Reviewer inspects test diffs. | **Append-only Event Log (M0); Verification Engine (M2)** |
| **TH-07** | Provider ToS / OAuth Abuse | Third-party wrapper scrapes consumer OAuth tokens or pools subscription accounts. | Account bans, legal liability, inability to commercialize. | Only official API keys, cloud IAM/WIF, and sanctioned Platform OAuth flows permitted; consumer OAuth extraction strictly banned in architecture and code review. | **Policy + `ProviderAdapter` Boundary (M0)** |

---

## 3. Mandatory Security Controls Checklist

### Implemented in Milestone 0 & Milestone 0.2–0.3 Hardening
- [x] Secure `.gitignore` excluding `.env`, `.env.*` (except `.env.example`), SQLite database files (`*.db`, `*.sqlite*`), local `.venv/`, and credential files.
- [x] `.env.example` containing only documented placeholder variable names (zero real keys).
- [x] Environment-backed `Settings` model (`kerno.config`) with `pydantic.SecretStr` for optional provider credential slots (masked in `repr`, `str`, and JSON dumps) and `ConfigError` handling.
- [x] Secret-redaction layer (`kerno.security`: `redact_text`, `redact_value`, `RedactingLogFilter`) scrubbing known API key prefixes, HTTP Bearer/Basic credentials, URL userinfo passwords, and sensitive mapping keys across logs, exceptions, `tasks.title`, `tasks.description`, `tasks.metadata_json`, `task_events.actor`, and `task_events.payload_json`. *(Limitation: pattern-based detection cannot identify arbitrary high-entropy secrets or encoded/split strings; architectural isolation remains primary.)*
- [x] Deterministic state machine rejecting arbitrary jumps, infinite retry loops (`max_retries <= 20`), concurrent lost updates (optimistic CAS + `RLock`), stage-role mismatches (`PLANNING->ARCHITECT`, `IMPLEMENTING->DEVELOPER`, `REVIEWING->REVIEWER`, `VERIFYING->VERIFIER`), and contradictory `AgentResult` status/role transitions (recording rejected submissions as `AGENT_RESULT_REJECTED`).
- [x] Explicit `AWAITING_APPROVAL` gate enforced via `approve_task` / `reject_task` and `ApprovalAuthorizer` (`kerno.auth`), blocking `AgentResult` submissions (`AgentRole.HUMAN` rejected) and AI provider steps from exiting `AWAITING_APPROVAL`. *(Local CLI uses `TrustedLocalUserAuthorizer` under an explicit trusted-local-user assumption—see Section 4 below.)*
- [x] Application-level append-only SQLite event log (`task_events` with `PRAGMA foreign_keys=ON`, WAL mode, `BEFORE UPDATE`/`BEFORE DELETE` triggers). *(Note: SQLite triggers prevent accidental SQL mutation by the application, not out-of-band host filesystem tampering; cryptographic hash-chaining is planned for M2+.)*
- [x] Zero subprocess or network execution inside `MockProvider`.

### Required Before Milestone 1-B, Milestone 2 & Remote Multi-User Execution
- [ ] **[M1-B]** Untrusted-input prompt delimiting separating system instructions from user/repository text (`TB-1` / `TB-2`), bounded `AgentResult` payload sizes (`artifacts`, `findings`, `metadata`), output validation, and tool permission enforcement prior to unrestricted user-prompt execution.
- [x] **[M2 Slice 1]** Capture each task worktree's base commit SHA and create an isolated Git worktree with canonical managed-path checks; lifecycle metadata remains local JSON and is not yet correlated with `task_events`.
- [x] **[M2 Slices 2-3]** Validate and explicitly apply SHA-256-verified patches only inside a clean registered task worktree; no agent command execution or main-worktree writes.
- [ ] **[M2]** Docker non-root execution container with CPU/memory/PID/time limits and restricted outbound network policy.
- [ ] **[M2]** Command execution allowlist & shell AST analyzer (no `shell=True`, block `curl | sh`, block access to parent `.git/config` credentials).
- [ ] **[M2]** Automated CI secret scanning (`gitleaks`), Python SAST (`bandit` + `pip-audit`), and optional cryptographic event hash-chaining for tamper-evident verification records.
- [ ] **[M3+/Remote]** Replace `TrustedLocalUserAuthorizer` with an authenticated `ApprovalAuthorizer` (verifying cryptographic session tokens, OIDC assertions, or RBAC roles) before exposing approval APIs over HTTP or multi-user deployments.

---

## 4. Approval Trust Boundary & Human Authorization Matrix

### Local Trusted-User Assumption vs. Authenticated Authorization
- **Milestone 0 Local CLI Model (`TrustedLocalUserAuthorizer`):** Local CLI runs assume the user invoking the OS process is the trusted local operator. Checking caller-supplied actor labels (`"human"` or `"human:<id>"`) is **role-label separation**, **not authenticated authorization**: it prevents AI agents and automated orchestrator transitions from claiming human approval, and explicitly stamps `auth_method="trusted_local_cli_unauthenticated"` into audit events.
- **Required Boundary for Remote / Multi-User Execution (`ApprovalAuthorizer`):** Any HTTP backend (`apps/backend`) or multi-user deployment MUST inject an `ApprovalAuthorizer` implementation that validates `approval_token` / authenticated request principal identity and authorization policy before returning `AuthorizationResult(authorized=True)`.

| Operation Class | Routine Autonomy | Required Gate |
| --- | --- | --- |
| Read project files, run unit tests, run Ruff/linters inside isolated worktree | Autonomous | None (bounded by budget/timeouts) |
| Edit source files inside isolated task branch/worktree | Autonomous | Pre-task Git checkpoint + Reviewer check |
| Merge to protected/default branch, `git push --force`, delete branch/workspace | **Blocked without Human** | `AWAITING_APPROVAL` + `ApprovalAuthorizer` confirmation |
| Production deploy, package publish, external webhook/email, cloud infra mutation | **Blocked without Human** | `AWAITING_APPROVAL` + `ApprovalAuthorizer` confirmation |
| Exceed configured cost/retry threshold | **Halted** | Escalate to human or fail deterministically |
