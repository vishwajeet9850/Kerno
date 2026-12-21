# AUTOFOUNDRY — Product Brief

> **Document Status:** Foundation Sprint (Milestone 0)  
> **Scope Note:** This document distinguishes between **Foundation Sprint (Implemented in Milestone 0)** capabilities and **Target Platform Vision (Proposed for Subsequent Milestones)**.

---

## 1. Executive Summary

**AUTOFOUNDRY** is an open-source, deterministic, multi-model autonomous AI software engineering platform designed to take a software product idea or engineering change from structured specification through implementation, independent cross-model review, and automated verification.

Unlike single-agent chat interfaces or ad-hoc CLI wrappers that rely on one model family to write, test, and grade its own work, AUTOFOUNDRY separates **orchestration**, **architecture**, **implementation**, **independent review**, and **empirical verification** into distinct planes managed by a deterministic Python control plane.

Long term, AUTOFOUNDRY is engineered to support:

1. **Local & Self-Hosted Developer Teams** running reproducible autonomous engineering pipelines with full audit logs and Git isolation.
2. **Commercial Cloud & Subscription Offerings** built on clean, legally compliant provider authentication, multi-tenant workspace isolation, usage accounting, and human-in-the-loop governance for consequential operations.

---

## 2. Problem Statement

Current AI coding workflows suffer from four structural failures when moving beyond isolated single-file edits:

1. **Self-Preference & Blind-Spot Bias:** When the same model designs, implements, and reviews its own code, architectural flaws and subtle defects routinely pass unchallenged.
2. **Non-Deterministic, Unrecoverable Execution:** Chat-driven or loop-heavy scripts lose state on crash, drift from requirements, loop indefinitely on failing tests, and lack structured audit trails.
3. **Weak Security & Isolation Boundaries:** Giving coding agents unguarded host filesystem or shell access exposes repositories to prompt injection, destructive Git operations, and credential leaks.
4. **Evidence-Free Progress Claims:** Agents frequently claim tests pass or requirements are met without verifiable execution outputs from independent verification tools.

AUTOFOUNDRY addresses these failures by enforcing **deterministic state transitions**, **structured inter-agent contracts**, **independent model-family review**, **append-only event persistence**, and **tool-verified execution evidence**.

---

## 3. Target Agent Organization (Vision)

AUTOFOUNDRY organizes autonomous software engineering around specialized roles coordinated by a deterministic Python orchestrator:

| Role | Default Model Affinity (Configurable) | Primary Responsibilities |
| --- | --- | --- |
| **Central Orchestrator** | Deterministic Python Engine (non-LLM) | Owns workflow state machine, task scheduling, retry limits, event log, persistent memory, cost/quota tracking, and safety gates. |
| **Agent 1 — Product Architect** | OpenAI / Codex family | Interprets product requirements, produces specifications and architecture plans, decomposes tasks, evaluates review findings, and directs next steps. |
| **Agent 2 — Primary Developer** | Google Gemini family | Implements features, edits files in isolated workspaces, executes permitted dev commands, debugs failures, and reports actual command/diff evidence. |
| **Agent 3 — Independent Reviewer** | Anthropic Claude family | Independently inspects source code and Git diffs, challenges architectural flaws, identifies security defects, and verifies fixes. |
| **Agent 4 — Verification Engine** | Deterministic Tool Runner + Test Harness | Runs test suites, builds, linters, type checks, and security scans; emits immutable verification records against acceptance criteria. |

Agents never coordinate through manually copied chat transcripts. Every handoff passes through **orchestrator-validated structured Pydantic messages** recorded in the persistent event log.

---

## 4. Core Product Principles

1. **Quality over speed:** Correctness, maintainability, and clean architecture outrank rapid feature accretion.
2. **Evidence over claims:** Only observed tool exit codes, logs, and diffs count as verification proof.
3. **Independent model review:** Implementation and review are decoupled across independent providers/models by default.
4. **Deterministic orchestration:** State transitions, retry limits, loop detection, and budget enforcement live in deterministic Python code, not LLM prompts.
5. **Strong security boundaries:** Untrusted inputs, isolated Git worktrees, restricted command execution, secret redaction, and explicit human approval for destructive/external actions.
6. **Persistent project context:** Every task state, decision, event, and artifact survives restarts cleanly.
7. **Provider-independent modularity:** No core orchestration code couples to OpenAI, Google, or Anthropic SDKs or proprietary subscription auth flows.
8. **Observable execution:** All state transitions and agent interactions are inspectable via structured event logs.
9. **Commercial-ready compliance:** Provider integrations use strictly authorized, officially documented authentication methods.
10. **Pragmatic simplicity:** Avoid premature distributed infrastructure (Kubernetes, microservices) until scale demands it.

---

## 5. Target Users & Deployment Modes

- **Open-Source Individual Engineers (Local / Self-Hosted):** Run tasks against local repositories using their own API keys, SQLite persistence, and Git worktree isolation.
- **Engineering Teams (Self-Hosted Server):** Shared FastAPI control plane, React web console, persistent project memory, PostgreSQL storage, and RBAC approval gates.
- **Commercial Cloud / Subscription Platform (Future):** Multi-tenant SaaS backed by isolated container/VM workspaces, metered billing or official linked-billing flows (e.g., Claude Platform OAuth where eligible), and enterprise audit trails.

---

## 6. Foundation Sprint vs. Future Scope

- **Foundation Sprint (Implemented in Milestone 0):**
  - Repository layout, engineering/security/architecture documentation, and ADRs.
  - Installable Python 3.12+ package (`autofoundry`) with CLI entry point.
  - Strict Pydantic v2 task, message, event, and agent-result schemas.
  - Deterministic workflow state machine rejecting invalid transitions and enforcing retry ceilings.
  - Append-only SQLite event log + state projection supporting full restart recovery.
  - Vendor-neutral `ProviderAdapter` interface + deterministic offline `MockProvider`.
  - Unit and integration tests + Ruff lint/format verification.
- **Explicitly Deferred to Subsequent Milestones (Proposed):**
  - Live OpenAI, Gemini, and Anthropic provider adapters.
  - Multi-agent Architect -> Developer -> Reviewer -> Verifier execution loop.
  - Git worktree lifecycle automation and Docker sandbox runner.
  - FastAPI HTTP/WebSocket server and React + TypeScript + Vite dashboard.
  - Persistent semantic project memory and PostgreSQL backend adapter.

---

## 7. Open-Source Licensing Recommendation

*(Decision pending maintainer confirmation before publishing)*: Recommend **Apache License 2.0** (provides explicit patent grant useful for enterprise adopters and commercial cloud extensions) or **MIT License** (maximum ecosystem simplicity, aligned with OpenHands SDK, Fusion, Consilium, and Shep). Do not commit a `LICENSE` file until maintainers explicitly confirm the preferred license.
