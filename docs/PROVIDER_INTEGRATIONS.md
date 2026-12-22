# AUTOFOUNDRY — Provider Integration Feasibility & Compliance Matrix

> **Investigation Date:** December 2026  
> **Policy Rule:** AUTOFOUNDRY must NEVER extract consumer subscription OAuth tokens, circumvent usage caps, reverse-engineer private backend endpoints, build unauthorized OAuth proxies, or expose API keys in source code or logs.  
> **Current Implementation Status (Kerno — Milestone 1-A & 1-B In Progress):** Offline-verified adapters are implemented for `MockProvider`, `GeminiProvider`, `OpenAIProvider`, and `AnthropicProvider` behind the shared abortable HTTPS transport (`src/autofoundry/providers/_http.py`). Live Architect, Developer, and Reviewer calls succeeded with `gemini-3.5-flash-lite` (`responseJsonSchema` structured output); live OpenAI and Anthropic API checks, cloud IAM/ADC wiring, and streaming/async contracts remain pending.

---

## 1. Executive Summary

A critical architectural reality uncovered during research is the sharp legal and technical boundary between **Developer/Enterprise API authentication** and **Consumer/Subscription CLI OAuth authentication**:

- **Supported for Commercial & Multi-Tenant Platforms:** Official Developer API keys (BYOK or platform-billed), cloud IAM / Workload Identity Federation / Service Accounts (Vertex AI, Amazon Bedrock, Microsoft Foundry), and explicitly sanctioned third-party OAuth frameworks (such as **Claude Platform OAuth Linked Billing**).
- **Local User-Controlled Only (Strict Boundaries):** Running unmodified official CLIs (`codex`, `claude`, `gemini`) locally on a single user's workstation where the user signs in directly via the vendor's native flow—never extracting or proxying tokens.
- **Strictly Prohibited:** Extracting stored OAuth tokens from local caches (e.g., `~/.claude/.credentials.json`, `~/.codex/auth.json`) to power an external harness, pooling one subscription across multiple users, or hosting consumer login flows inside third-party SaaS apps.

---

## 2. Official Provider Documentation Findings

### 2.1 OpenAI / Codex
- **Verified Official Sources:**
  - [Codex Authentication Docs (`learn.chatgpt.com/docs/auth`)](https://learn.chatgpt.com/docs/auth)
  - OpenAI Platform API (`api.openai.com`)
- **Official Authentication Paths:**
  1. **OpenAI Platform API Key (`OPENAI_API_KEY`):** Standard usage-based pay-per-token billing; follows API organization data retention/privacy settings (API traffic is not used to train models by default). Officially supported for headless runners, CI/CD, and third-party server backends. Also supported by Codex CLI via `printenv OPENAI_API_KEY | codex login --with-api-key`.
  2. **Sign in with ChatGPT (OAuth):** Intended for local interactive Codex Desktop/CLI/IDE and Codex Cloud under ChatGPT Plus/Pro/Team/Enterprise workspace RBAC and retention settings.
- **Commercial/Third-Party Feasibility & Limitations:**
  - **Direct OpenAI Responses API via API Key (BYOK or Platform Account):** **Fully feasible and recommended** for AUTOFOUNDRY Architect role.
  - **Codex CLI in Local Mode:** Feasible locally if user runs unmodified `codex` with their own `OPENAI_API_KEY` or interactive `codex login`.
  - **Embedding ChatGPT Subscription Auth in Commercial SaaS:** **Not assumed/Prohibited without explicit OpenAI partner/client authorization**; extracting `~/.codex/auth.json` tokens into AUTOFOUNDRY's backend proxy is strictly forbidden.

### 2.2 Google Gemini
- **Verified Official Sources:**
  - [Gemini API Key Docs (`ai.google.dev/gemini-api/docs/api-key`)](https://ai.google.dev/gemini-api/docs/api-key)
  - [Gemini CLI Authentication Docs (`geminicli.com/docs/get-started/authentication/`)](https://geminicli.com/docs/get-started/authentication/)
  - Google Cloud Vertex AI IAM (`roles/aiplatform.user`)
- **Official Authentication Paths:**
  1. **Google Cloud Vertex AI (ADC / Service Account / Workload Identity):** Enterprise-grade IAM credentials tied to a GCP project; covered by Google Cloud enterprise data privacy guarantees (customer prompts/code are not used to train foundation models) and regional data residency.
  2. **Gemini API Key / Google AI Studio Auth Keys (`GEMINI_API_KEY` / `AQ-...` service-account-bound keys):** Official developer key path (`x-goog-api-key` header). Note Google APIs & Gemini API Additional Terms: free-tier usage may be subject to human review/product improvement depending on plan, and apps serving users in EEA/UK/Switzerland require Paid Services.
  3. **Gemini CLI Personal/Workspace Google OAuth ("Login with Google"):** Interactive local developer CLI authentication mapped to individual Google AI Pro/Ultra or Gemini Code Assist quotas.
- **Commercial/Third-Party Feasibility & Limitations:**
  - **Vertex AI & Paid Gemini API Keys:** **Fully feasible and recommended** for AUTOFOUNDRY Primary Developer role (Vertex AI strongly preferred for commercial cloud / enterprise data governance).
  - **Wrapping Gemini CLI Personal OAuth in Server Backends:** **Unsupported / Prohibited** for multi-tenant headless server wrapping (note also Runfusion/Fusion deprecated its Gemini CLI/Antigravity OAuth integration while keeping Gemini API key and Vertex AI paths active).

### 2.3 Anthropic Claude
- **Verified Official Sources:**
  - [Claude Code Legal and Compliance (`code.claude.com/docs/en/legal-and-compliance`)](https://code.claude.com/docs/en/legal-and-compliance)
  - [Claude Platform Authentication (`platform.claude.com/docs/en/manage-claude/authentication`)](https://platform.claude.com/docs/en/manage-claude/authentication)
  - [Claude API Overview (`platform.claude.com/docs/en/api/overview`)](https://platform.claude.com/docs/en/api/overview)
- **Official Authentication Paths:**
  1. **Anthropic Developer API Key (`ANTHROPIC_API_KEY`):** Official Messages API (`https://api.anthropic.com/v1/messages`) credential via Claude Console (`platform.claude.com`).
  2. **Workload Identity Federation (WIF):** Official short-lived OIDC service-account tokens for CI/servers/clusters without static API keys.
  3. **3P Cloud Inference Providers:** Amazon Bedrock (`bedrock-mantle` / `bedrock-runtime`), Google Cloud Vertex AI, and Microsoft Foundry under existing commercial cloud agreements.
  4. **Claude Platform OAuth (Linked Billing, Beta):** Official OAuth flow (`auth.claude.com`, RFC 7523 `private_key_jwt`) allowing third-party products to let customer organizations authorize and pay for their own API usage directly.
  5. **Claude CLI (`ant auth login`) / Claude Code:** Official Anthropic CLI tools.
- **Explicit Legal Prohibitions Verified in `code.claude.com/docs/en/legal-and-compliance`:**
  - Consumer subscription OAuth tokens (Claude Free, Pro, Max, Ultra, Team, Enterprise) are intended **exclusively** for Claude Code and native Anthropic apps.
  - Third-party developers are **explicitly prohibited** from offering `Claude.ai` login inside their own applications, routing requests through Free/Pro/Max/Ultra subscription credentials on behalf of users, or collecting/storing/intermediating `Claude.ai` credentials or session tokens.
  - Even if hosting Claude Code inside a sandboxed product under Commercial Terms, the binary **must remain unmodified**, no built-in auth method may be disabled, and the host may **not resell or intermediate Claude usage** on end users' behalf.

---

## 3. Provider Integration Feasibility Matrix

| Provider & Path | Target AUTOFOUNDRY Role | Auth Mechanism | Local OSS Mode | Commercial / Multi-Tenant SaaS | Data Privacy / Training Default | Verdict |
| --- | --- | --- | --- | --- | --- | --- |
| **OpenAI Responses API** | Product Architect | `OPENAI_API_KEY` (BYOK or Platform Org) | Supported | **Supported** | Not used for training by default (API terms) | **PRIMARY (M1)** |
| **Azure OpenAI / Enterprise Gateway** | Product Architect | Azure Entra ID / Gateway Key | Supported | **Supported** | Enterprise isolation & SLA | **SUPPORTED (M3+)** |
| **OpenAI Codex CLI (Unmodified)** | Architect / Dev (Local optional) | User `codex login` or `OPENAI_API_KEY` | Supported (local user) | Not for backend token pooling | Follows ChatGPT vs API org | **LOCAL OPTIONAL ONLY** |
| **Google Vertex AI (Gemini)** | Primary Developer | GCP ADC / Service Account / WIF | Supported | **Supported** | Enterprise private (no model training) | **PRIMARY (M1)** |
| **Google Gemini API (AI Studio Paid)** | Primary Developer | `GEMINI_API_KEY` / Auth Key (`AQ-...`) | Supported | **Supported (Paid Tier)** | Paid tier excludes training; check EEA/UK rules | **PRIMARY (M1)** |
| **Gemini CLI Personal OAuth** | — | Browser OAuth cache | Local official CLI only | **Prohibited / Unsupported** | Consumer / Code Assist terms | **DO NOT EMBED** |
| **Anthropic Messages API** | Independent Reviewer | `ANTHROPIC_API_KEY` / WIF | Supported | **Supported** | Commercial API terms | **PRIMARY (M1)** |
| **Claude on Bedrock / Vertex / Foundry** | Independent Reviewer | AWS IAM / GCP IAM / Azure IAM | Supported | **Supported** | Cloud provider enterprise agreement | **SUPPORTED (M2+)** |
| **Claude Platform OAuth (Linked Billing)** | Independent Reviewer | `auth.claude.com` (`private_key_jwt`) | N/A | **Supported (Beta, approved app)** | Billed directly to user's Claude org | **FUTURE COMMERCIAL (M4)** |
| **Claude.ai Subscription OAuth Token Extraction** | — | Scraped `~/.claude` or `CLAUDE_CODE_OAUTH_TOKEN` | **Violates Terms for 3P apps** | **Strictly Prohibited** | N/A | **FORBIDDEN** |

---

## 4. Technical Design Consequences for AUTOFOUNDRY

1. **Pure Protocol Boundary (`ProviderAdapter`):**
   Core orchestration interacts only with `autofoundry.providers.base.ProviderAdapter`. Replacing OpenAI with Azure OpenAI, Gemini API with Vertex AI, or Anthropic Messages API with Amazon Bedrock requires zero changes to the state machine, event log, or task pipeline.
2. **BYOK + Encrypted Credential Vault (Future M1/M3):**
   In self-hosted and SaaS deployments, users supply their own official API keys (BYOK) or cloud IAM credentials—or link organizational billing via official flows like Claude Platform OAuth—stored encrypted at rest and never exposed to agent sandboxes.
3. **Offline `MockProvider` First (Implemented in M0):**
   All Milestone 0 orchestration, CLI, state transition, and restart-recovery tests execute deterministically against `MockProvider` without network access or API keys.
4. **Cross-Family Review Routing Policy:**
   Orchestrator configuration validates that the `reviewer` role binds to an independent provider/model family distinct from the `developer` role (unless explicitly overridden in offline mock/dev tests).

---

## 5. Phased Rollout Boundary: Milestone 1-A vs. Milestone 1-B

To ensure provider credentials and live LLM execution are never exposed to unguarded prompts or oversized/unvalidated outputs, Milestone 1 is strictly split into two gated phases:

### Milestone 1-A — Provider Infrastructure & Connectivity *(Kerno — In Progress)*
- Official provider adapters implementing `ProviderAdapter`, `CancellableProviderAdapter`, and `ProviderDiagnostics` behind the shared abortable HTTPS transport (`src/autofoundry/providers/_http.py`):
  - **Implemented (offline-verified):**
    - `GeminiProvider` (`generativelanguage.googleapis.com/v1beta`, `x-goog-api-key` header, default model `gemini-3.5-flash-lite`, `generationConfig.responseJsonSchema`)
    - `OpenAIProvider` (`POST https://api.openai.com/v1/responses`, `GET https://api.openai.com/v1/models/{model}`, `Authorization: Bearer` header, Responses API `output_text` & `usage` parsing)
    - `AnthropicProvider` (`POST https://api.anthropic.com/v1/messages`, `GET https://api.anthropic.com/v1/models/{model}`, `x-api-key` & `anthropic-version: 2023-06-01` headers, Messages API `content` `text` block, `stop_reason` / `refusal`, HTTP `529` overloaded retry, & `usage` parsing)
  - **Pending:** cloud IAM/ADC wiring and streaming/async contracts.
- Official authentication wiring (API keys via `SecretStr` settings; zero consumer OAuth token extraction).
- Per-role model configuration and `cross_family` routing validation *(pending)*.
- Opt-in live connectivity probes (`autofoundry doctor --provider {mock,gemini,openai,anthropic} [--live]`; live Gemini `gemini-3.5-flash-lite` Architect/Developer/Reviewer calls succeeded; live OpenAI and Anthropic API checks not yet executed).
- Observed `TokenUsage` tracking (explicit `usage=None` when omitted) and externalized cost accounting *(pricing catalog pending)*.
- Structured retryable vs. fatal provider error handling (`PROVIDER_FAILED` audit persistence) and bounded `RetryPolicy`.
- **Provider Contract Preflight Validation (Implemented):** Verifies on every provider response that `response.request_id == request.request_id`, `response.provider_name == invoked_adapter.name`, `response.model_name == invoked_adapter.model_name`, and `response.agent_result.role == request.role`.
- **Single-Step Planning CLI (Implemented, offline-verified):** `autofoundry task plan <task_id> --provider {mock,gemini,openai,anthropic} [--prompt TEXT]` submits exactly one `ARCHITECT` planning request to the explicitly selected provider, validates and persists the structured `AgentResult`, holds any `IMPLEMENTING` recommendation, and pauses in `AWAITING_APPROVAL` for explicit human `approve` / `reject` (no automatic routing, multi-step loops, code edits, or tools).

### Milestone 1-B — Controlled Prompt Execution & Security Guardrails
- Actual user-prompt execution through the multi-role orchestration loop.
- Prompt-injection boundaries (explicit delimiting separating trusted control instructions from untrusted user/repository content).
- Payload-size limits on requests, context artifacts, and `AgentResult` fields.
- Strict schema output validation and rejection logging (`AGENT_RESULT_REJECTED`) on real provider responses.
- Tool permission enforcement (blocking arbitrary shell or filesystem execution until Milestone 2 sandboxes are in place).

> **Mandatory Gate:** Unrestricted autonomous execution must **not** be enabled before all Milestone 1-B security requirements are implemented and verified.
