# ADR-0005: Security Boundaries, Isolation Model & Human Approval Gates

- **Status:** Accepted
- **Date:** 2026-12-16
- **Milestone:** Milestone 0 (Foundation Sprint)

## Context

Autonomous coding agents execute in environments containing untrusted repository contents (vulnerable to indirect prompt injection) and have the potential to execute destructive filesystem, Git, or network operations.

## Decision

1. **Untrusted Data & Output Stance:** Treat both target repository contents and LLM provider outputs as **untrusted inputs**. All provider responses must deserialize into strict Pydantic v2 models before influencing workflow state.
2. **Credential Isolation:** Store provider keys solely via environment variables / host secret managers (`autofoundry.config`). Never commit `.env` files, never serialize secrets into SQLite `task_events`, and never pass host API keys into execution sandboxes (M2+).
3. **Execution Isolation & Pre-Task Checkpoints (M2+):** Run autonomous edits and commands inside dedicated per-task Git worktrees created after recording a pre-task Git checkpoint, backed by container sandboxing (Docker) where available.
4. **Human Authorization Gate (`AWAITING_APPROVAL`):** Build `AWAITING_APPROVAL` directly into the Milestone 0 workflow state machine so routine coding remains autonomous while destructive Git changes, production deployments, external publications, and budget overrides halt deterministically until human authorization is logged.

## Consequences

- **Positive:** Prevents silent destructive mutations and secret exfiltration; ensures every approval or rejection is audited in `task_events`.
- **Negative / Trade-offs:** Adds an explicit coordination step (`AWAITING_APPROVAL`) before high-impact releases/merges, and requires Docker (or a clearly documented local fallback restriction) on developer workstations when Milestone 2 lands.

## Alternatives Rejected

- **Full unconditional autonomy including merges/deployments:** Rejected as unsafe for real-world production codebases.
- **Prompt-only safety instructions ("please don't run rm -rf"):** Rejected because prompt instructions are probabilistic and bypassable via prompt injection.

## Milestone 0.2–0.3 Hardening & Future Requirements (AUD-003, AUD-005, AUD-013, AUD-014–017)

- **Approval Identity vs. Authorization (`AUD-014`):** `Orchestrator` delegates human-gate checks to `ApprovalAuthorizer` (`autofoundry.auth`). Local CLI deployments default to `TrustedLocalUserAuthorizer`, which enforces the **trusted-local-user** assumption (local operator label filtering, logged as `auth_method="trusted_local_cli_unauthenticated"`—explicitly *not* cryptographic authentication). Remote HTTP and multi-user deployments MUST inject an authenticated `ApprovalAuthorizer`. AI-generated `AgentResult` submissions with `AgentRole.HUMAN` or in `AWAITING_APPROVAL` are rejected.
- **Stage-Role Enforcement & Rejected Result Separation (`AUD-016`, `AUD-017`):** Active states enforce `PLANNING -> ARCHITECT`, `IMPLEMENTING -> DEVELOPER`, `REVIEWING -> REVIEWER`, and `VERIFYING -> VERIFIER` prior to provider execution and upon all external `record_agent_result` calls (even without recommended transitions). Invalid submissions log `EventType.AGENT_RESULT_REJECTED` with a rejection reason instead of `AGENT_RESULT_RECORDED`, while accepted transitions commit atomically with the task projection in one transaction.
- **Full-Field SQLite Redaction & Limitations (`AUD-005`, `AUD-015`):** `Settings` stores optional credentials as `pydantic.SecretStr`, and `autofoundry.security` scrubs API keys, HTTP credentials, URL userinfo, and sensitive keys across logs, errors, `tasks.title`, `tasks.description`, `tasks.metadata_json`, `task_events.actor`, and `task_events.payload_json` (while preserving non-secret identifiers and token counters). Pattern-based redaction is defense-in-depth and cannot detect arbitrary unformatted secrets.
- **Prompt Delimiting & Payload Size Bounds (`AUD-013`, M1-B):** Milestone 1-B will isolate untrusted user prompts and repository files behind explicit delimiters and enforce upper length/count bounds on `AgentResult` fields (`artifacts`, `findings`, `metadata`) before unrestricted user-prompt execution or M2 tool/sandbox execution.
