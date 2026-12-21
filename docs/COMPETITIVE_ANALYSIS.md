# AUTOFOUNDRY — Competitive & Ecosystem Analysis

> **Methodology:** Every repository, license, language, and capability described below was directly inspected from official repositories and official documentation as of December 2026. Verified capabilities observed in public repositories/documentation are explicitly separated from AUTOFOUNDRY's proposed architecture.

---

## 1. Benchmark Projects Inspected

| Project | Official Source | License | Primary Stack | Core Positioning |
| --- | --- | --- | --- | --- |
| **Fusion** | [github.com/Runfusion/Fusion](https://github.com/Runfusion/Fusion) | MIT | TypeScript (`pnpm` workspace) | Multi-node "software factory" Kanban orchestrator across laptops, servers, and VMs. |
| **Consilium** | [github.com/TemurTurayev/consilium](https://github.com/TemurTurayev/consilium) | MIT | Rust (+ web/desktop UI) | Local CLI orchestrator letting subscribed CLIs (`claude`, `codex`, `agy`, `grok`) deliberate and cross-review. |
| **OpenHands** | [github.com/OpenHands/OpenHands](https://github.com/OpenHands/OpenHands) & [OpenHands/software-agent-sdk](https://github.com/OpenHands/software-agent-sdk) | MIT (Core & SDK); Polyform Free Trial (Enterprise layers) | TypeScript (Agent Canvas) + Python 3.12+ (SDK / Agent Server) | Self-hosted Agent Canvas control center + modular Python Software Agent SDK (`openhands-sdk`, `openhands-workspace`, `openhands-agent-server`). |
| **Shep** | [shep.bot](https://shep.bot/) / [github.com/shep-ai/shep](https://github.com/shep-ai/shep) | MIT | TypeScript (`pnpm` workspace, TypeSpec, Next.js, Electron) | Local-first parallel agent fleet orchestrator using Clean Architecture, SQLite, and Git worktrees. |
| **Google Antigravity Teamwork** | [antigravity.google/docs/teamwork](https://antigravity.google/docs/teamwork/) | Proprietary (Paid Antigravity Plans) | Integrated Antigravity App, CLI, & IDE Extensions | Long-horizon multi-agent software & research orchestration with adversarial verification gates and integrity modes. |

---

## 2. Detailed Evaluation Across 10 Dimensions

### 2.1 Agent Orchestration Architectures
- **Fusion (Verified):** Structured TypeScript monorepo (`packages/core`, `packages/engine`, `packages/dashboard`, `packages/cli`, `packages/plugin-sdk`). Engine manages missions, task lanes (`Planning`, `Todo`, `In Progress`, `In Review`, `Done`), `overseer` oversight levels (`off`, `observe`, `steer`, `autonomous`), and `recovery-reconciler` (`packages/engine/src/recovery-reconciler.ts`).
- **Consilium (Verified):** Rust core (`core/src/orchestrator/`) implements explicit workflow modes: `council.rs` (multi-agent debate + chairman synthesis), `conduct.rs` (conductor-worker delegation), `review.rs` (diff review), and `auto.rs` (full triage-to-verify pipeline), plus `stagnation.rs` and `resilience.rs`.
- **OpenHands (Verified):** Splits cleanly between `OpenHands/OpenHands` (Agent Canvas frontend) and `OpenHands/software-agent-sdk` (Python `openhands-sdk`, `openhands-tools`, `openhands-workspace`, `openhands-agent-server`). `Agent` + `Conversation` + `Event` + `Workspace` abstractions run locally or inside Docker/remote Agent Servers.
- **Shep (Verified):** Strict four-layer Clean Architecture (`tsp/` TypeSpec domain generation -> `domain/` -> `application/` use cases & ports -> `infrastructure/` SQLite/agent/GitHub adapters -> `src/presentation/` CLI, TUI, Web, Electron).
- **Antigravity Teamwork (Verified):** Two-phase architecture: Phase 1 scoping interview creates an approved prompt artifact; Phase 2 runs `Sentinel` (top coordinator) and `Project Orchestrator` (milestone manager rotating to fresh successors between milestones to avoid context bloat), delegating to `Explorers` (read-only) and `Workers` (write).
- **Lesson for AUTOFOUNDRY:** Adopt Shep's Clean Architecture / inward dependency rule + OpenHands SDK's typed Python event/conversation/sandbox separation + Antigravity Teamwork's explicit scoping-before-execution and milestone handoffs to combat context degradation.

### 2.2 Inter-Agent Communication
- **Fusion:** Engine task-store documents, workflow events (`workflow-events.ts`), and `plan-artifact-writeback.ts`.
- **Consilium:** Structured JSON extraction (`json_extract.rs`), role prompts, and anonymized peer-review payloads in `council` mode.
- **OpenHands:** Strongly typed Python `Event` stream over REST/WebSocket (`event_service.py`, `pub_sub.py`), plus `subagent` delegation and Agent Client Protocol (`agent-client-protocol`).
- **Shep:** Use-case orchestration over typed domain models generated from TypeSpec (`tsp/`).
- **Antigravity Teamwork:** Structured workspace artifacts (`Request artifact`, `Project plan artifact`, `Progress artifact`) plus exclusive file ownership and per-agent scratch directories.
- **Lesson for AUTOFOUNDRY:** Avoid free-form text relaying. Enforce Pydantic v2 structured message envelopes (`TaskAssignment`, `AgentResult`, `ReviewFinding`, `VerificationReport`) persisted in an append-only event log.

### 2.3 Provider Integrations
- **Fusion:** Supports API keys (OpenAI, Anthropic, Google/Gemini API, Vertex, OpenRouter, Ollama) and runtime plugins for CLIs/ACP (`fusion-plugin-claude-runtime`, `fusion-plugin-acp-runtime`, etc.). Notably, Fusion's README explicitly marks Gemini CLI / Antigravity CLI runtime entries deprecated/hidden while keeping Gemini API key and Vertex paths supported.
- **Consilium:** Explicitly designed around wrapping local user-signed-in CLIs (`claude`, `codex`, `agy`, `grok`) and reading `~/.consilium/secrets.env` (`CLAUDE_CODE_OAUTH_TOKEN`). **Critical compliance limitation:** This pattern works only for personal single-user local usage; embedding or proxying consumer subscription OAuth tokens in a commercial/hosted third-party platform violates provider terms (see [PROVIDER_INTEGRATIONS.md](./PROVIDER_INTEGRATIONS.md)).
- **OpenHands:** Uses `litellm` + native auth modules (`llm/auth/`) supporting API keys, AWS Bedrock (`boto3`), Google Vertex AI (`google-cloud-aiplatform`), and ACP agents (`acp_router.py`).
- **Shep:** Wraps local CLI binaries (`claude`, `codex`, `copilot`, `cursor-agent`, `gemini`, `kimi`, `cline`) behind `IAgentExecutorProvider`, plus a built-in mock (`--agent dev`).
- **Antigravity Teamwork:** Integrated natively inside Google Antigravity platform/paid plans.
- **Lesson for AUTOFOUNDRY:** Support first-class official API/cloud adapters (`OpenAI`, `Gemini API / Vertex AI`, `Anthropic Messages API / Bedrock / Vertex`) as primary commercial paths; treat local unmodified CLI execution strictly as an optional local-only mode without token extraction or proxying.

### 2.4 Model Routing
- **Fusion:** Configurable per-workflow/per-phase model lanes (`planner-lane-resolution.ts`, `Effective Settings` precedence: task override -> project workflow baseline -> global lane -> default).
- **Consilium:** Role-based routing (`consilium.config.json`) with ordered `fallbacks` ladders and `cross_family.rs` to force cross-vendor review.
- **OpenHands:** Named LLM profiles per conversation/agent/judge (`resolution_judge.py`).
- **Shep:** Per-feature/per-repo agent/model selection.
- **Antigravity Teamwork:** Automatic execution-path selection (`General`, `Iterative coding`, `Document Review`, `Math / Proof`) adjusting team roles and verification depth.
- **Lesson for AUTOFOUNDRY:** Implement Fusion-style per-role model routing (`architect`, `developer`, `reviewer`) paired with Consilium's `cross_family` invariant so `reviewer` cannot silently fall back to the same model family as `developer`.

### 2.5 Git Worktree Isolation
- **Fusion:** Dedicated `git worktree` per task (`fusion/{task-id}` branch, `worktree-base-refresh.ts`).
- **Consilium:** Operates on working repository with `safety/git.rs` and `confine.rs`; Windows native execution is unsupported (requires WSL).
- **OpenHands:** Runs tasks in local workspaces or isolated Docker/Kubernetes/cloud Agent Servers (`openhands-workspace`).
- **Shep:** Dedicated Git worktree per feature under `~/.shep/repos/...` sharing the main `.git` object store.
- **Antigravity Teamwork:** Dedicated project workspace (`~/teamwork_projects/{PROJECT_NAME}`), exclusive file ownership per worker, and per-agent scratch directories.
- **Lesson for AUTOFOUNDRY:** Combine Git worktree isolation (from Fusion/Shep) for low-overhead local parallelism with containerized sandboxes (from OpenHands) for untrusted code execution and future commercial multi-tenancy.

### 2.6 Independent Review Systems
- **Fusion:** Plan review feedback history, workflow review columns, and `fusion-plugin-quality`.
- **Consilium:** Explicit `review_diff` returning non-zero CI exit codes for critical findings, plus anonymized multi-model council peer review (`council.rs`).
- **OpenHands:** `openhands.sdk.critic` (`base.py`, `result.py`) and `resolution_judge.py`.
- **Shep:** PR review workflow + human merge gate ("you review the diff, hold the merge button").
- **Antigravity Teamwork:** Multi-tier adversarial verification: `Critic` (correctness & style), `Challenger` (adversarial stress tests & worst-case inputs), `Auditor` (integrity mode + real output verification), and `Success Auditor` (final E2E sign-off).
- **Lesson for AUTOFOUNDRY:** Adopt Antigravity Teamwork's adversarial `Critic` / `Challenger` / `Auditor` separation together with Consilium's cross-model-family enforcement.

### 2.7 Automated Verification
- **Fusion:** Self-healing git evidence (`self-healing-git-evidence.ts`), spec validation, and execution block classifiers.
- **Consilium:** Configurable `verify` test/build commands in `consilium.config.json` (`verify.rs`).
- **OpenHands:** Security analyzers (`_shell_ast.py` via `tree-sitter-bash`, `defense_in_depth`, `confirmation_policy.py`) + benchmark evaluation harnesses.
- **Shep:** Built-in CI watch + auto-fix retry loop (default 3 retries).
- **Antigravity Teamwork:** Three explicit **Integrity Modes** (`development`, `demo`, `benchmark`) where `Auditor` verifies test outputs against real execution logs rather than mocked passes.
- **Lesson for AUTOFOUNDRY:** Make verification a deterministic, non-LLM subsystem emitting immutable `VerificationResult` records containing command, exit code, stdout/stderr hash/excerpt, and duration.

### 2.8 Persistent Memory
- **Fusion:** PostgreSQL-default storage (migrated away from SQLite for multi-node sync), `packages/core/src/memory/`, `knowledge-graph/`.
- **Consilium:** Local session logs and transcripts (`sessions.rs`, `transcript.rs`).
- **OpenHands:** `project_memory.py`, `project_artifacts.py`, event/trajectory storage in `openhands-agent-server`.
- **Shep:** Local SQLite persistence (`~/.shep/`) and `mempalace.yaml`.
- **Antigravity Teamwork:** Artifact-driven handoffs (`Request`, `Project plan`, `Progress` artifacts) and milestone successor handoffs.
- **Lesson for AUTOFOUNDRY:** Start with SQLite (append-only event log + state projection) behind an abstract storage protocol so Milestone 3+ can introduce PostgreSQL and structured architectural memory cleanly without premature operational complexity.

### 2.9 Usage & Quota Management
- **Fusion:** `credential-instance-rotation.ts` and multi-node execution auditing.
- **Consilium:** `quota.rs` and `consilium quota` local rolling counters across subscriptions, plus fallback ladders when rate-limited.
- **OpenHands:** `project_usage.py`, `managed_llm_key.py`, cost accounting in `litellm`.
- **Shep:** Session metrics stored in SQLite.
- **Antigravity Teamwork:** Plan-gated availability with periodic progress updates and bounded milestones.
- **Lesson for AUTOFOUNDRY:** Track token counts, latency, retry counts, and estimated USD cost per event and task inside the orchestrator; enforce hard retry/cost ceilings deterministically before invoking providers.

### 2.10 User Experience
- **Fusion:** Browser Kanban dashboard + TUI + mobile PWA (`Capacitor`), token-authenticated local server.
- **Consilium:** CLI-first (`council`, `review`, `conduct`, `auto`, `doctor`, `wizard`) plus optional local web UI (`consilium serve`) with an offline `--demo` mode.
- **OpenHands:** Agent Canvas web UI + CLI + REST/WebSocket API + prebuilt automations.
- **Shep:** Zero-config `npx @shepai/cli` dashboard (`localhost:4050`), TUI (`shep tui`), CLI, optional spec YAML gates (`--no-fast`), and `--agent dev` offline mock mode.
- **Antigravity Teamwork:** Interactive Phase 1 scoping interview ("specify what, not how") followed by hands-off Phase 2 execution with live subagent/artifact progress tracking.
- **Lesson for AUTOFOUNDRY:** Deliver a crisp CLI first (including an offline mock mode and `doctor` diagnostics), add FastAPI + React/TS dashboard only after the core state machine and verification pipelines work, and adopt Teamwork's Phase 1 scoping approval UX before autonomous builds.

---

## 3. Legal & Technical Reuse Assessment

| Component / Project | License Compatibility | Technical Reuse Verdict | Rationale |
| --- | --- | --- | --- |
| **`OpenHands/software-agent-sdk`** (`openhands-sdk`, `openhands-workspace`) | **MIT** — Compatible with open-source & future commercial SaaS | **High candidate (M2+)** | Python 3.12+ and Pydantic v2 aligned. Particularly valuable patterns/libraries: Docker workspace isolation (`openhands-workspace`) and `tree-sitter-bash` shell AST risk analysis (`openhands.sdk.security`). Not needed in M0 to avoid dependency bloat. |
| **`Runfusion/Fusion`** | **MIT** | **Design reference only** | TypeScript/Node stack differs from AUTOFOUNDRY's Python backend; adopt its `Effective Settings` precedence and `worktree` isolation patterns cleanly in Python. |
| **`TemurTurayev/consilium`** | **MIT** | **Selective pattern reuse only** | Rust codebase and POSIX-centric assumptions (unsupported natively on Windows) prevent direct code reuse. Adopt its `cross_family` review enforcement and `stagnation` detection patterns. **Do NOT adopt** its consumer CLI OAuth token storage pattern for commercial platform use. |
| **`shep-ai/shep`** | **MIT** | **Design reference only** | TypeScript stack; adopt its strict Clean Architecture layering, TypeSpec/schema-first contract discipline, and built-in offline mock mode (`--agent dev` -> `MockProvider`). |
| **Google Antigravity Teamwork** | **Proprietary** | **Conceptual inspiration only (Zero code reuse)** | Adopt conceptual patterns documented publicly: two-phase scoping -> execution, `Critic`/`Challenger`/`Auditor` adversarial gates, integrity modes, and exclusive file ownership. |

---

## 4. Verified Capabilities vs. Proposed AUTOFOUNDRY Capabilities

- **Verified in Benchmark Research:**
  - Git worktree isolation for parallel tasks is proven in Fusion and Shep.
  - Cross-model-family diff review reduces single-model blind spots (Consilium `cross_family.rs`).
  - Adversarial verification roles (`Critic`, `Challenger`, `Auditor`) and Phase 1 scoping artifacts work effectively in Antigravity Teamwork.
  - Separating Python SDK/Agent Server from TypeScript UI via typed OpenAPI/event contracts scales cleanly (OpenHands).
- **Proposed for AUTOFOUNDRY (Not Yet Implemented Beyond M0):**
  - Full Python orchestration pipeline coordinating Architect (OpenAI), Developer (Gemini), Reviewer (Claude), and Verification Engine via deterministic state machine and SQLite -> PostgreSQL event log.
  - Commercial-compliant provider adapters with zero consumer OAuth token extraction.
