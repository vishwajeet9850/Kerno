# ADR-0004: Vendor-Neutral `ProviderAdapter` & Official Auth Compliance

- **Status:** Accepted
- **Date:** 2026-12-16
- **Milestone:** Milestone 0 (Foundation Sprint)

## Context

AUTOFOUNDRY is intended as both a serious open-source platform and a candidate commercial cloud/subscription offering, routing specialized roles across OpenAI/Codex, Google Gemini, and Anthropic Claude. Ecosystem research (specifically comparing Consilium, Fusion, OpenHands, and official vendor documentation) showed that wrapping consumer CLI subscription OAuth tokens inside third-party products violates provider Terms of Service (explicitly verified in Anthropic's Claude Code legal docs and reflected in OpenAI/Google commercial boundaries).

## Decision

1. **Abstract Provider Port (`ProviderAdapter`):** Define a vendor-neutral Python `Protocol` / base interface in `autofoundry.providers.base` accepting `ProviderRequest` and returning `ProviderResponse` (including normalized `AgentResult` and token usage). Zero vendor SDK types may enter `models`, `state_machine`, `storage`, or `orchestrator`.
2. **Offline `MockProvider` in Milestone 0:** Ship a deterministic `MockProvider` for offline development, CI verification, and CLI demonstrations without spending API credits.
3. **Strict Official-Auth-Only Policy for M1+:**
   - Primary supported paths: official Developer API keys (BYOK or org-billed), cloud IAM / ADC / Workload Identity Federation (Vertex AI, Amazon Bedrock, Microsoft Foundry, Anthropic WIF), and officially approved third-party OAuth mechanisms (e.g., Claude Platform OAuth Linked Billing).
   - Strictly forbidden: extracting consumer OAuth tokens (`~/.claude/.credentials.json`, `~/.codex/auth.json`), reverse-engineering private endpoints, pooling subscriptions across users, or modifying official CLIs to bypass auth.

## Consequences

- **Positive:** Any model or vendor can be swapped per role (`architect`, `developer`, `reviewer`) without rewriting orchestration; commercial cloud deployment stays legally compliant from day one; offline test suites cost \$0.
- **Negative / Trade-offs:** Users cannot subsidize a hosted multi-tenant AUTOFOUNDRY server with personal consumer ChatGPT Plus/Claude Pro/Gemini AI Pro subscriptions—they must bring API keys, cloud IAM credentials, or use supported platform billing. This trade-off is unavoidable and intentionally documented.

## Alternatives Rejected

- **Hardcoding `litellm` or vendor SDKs directly inside orchestrator:** Rejected to avoid tight coupling to any third-party routing library during the foundation sprint (adapters can wrap `httpx` or official SDKs cleanly behind `ProviderAdapter` in M1).
- **Subprocess wrapping local CLIs with extracted OAuth env tokens:** Rejected as non-compliant for commercial/server platforms and fragile cross-platform (notably failing natively on Windows in peer tools like Consilium).

## Milestone 0.2 Hardening & Future Requirements (AUD-004, AUD-011)

- **Usage, Correlation & Failure Persistence (M0.2) + M1-A Preflight:** `Orchestrator.execute_provider_step` currently validates `response.request_id == request.request_id` and `response.agent_result.role == request.role`, persists `TokenUsage`, `raw_response_id`, and `latency_ms` into `task_events`, emits paired `provider.failed` events on provider exceptions, and provides `get_task_token_usage(task_id)`. Before live adapters are enabled in Milestone 1-A, full provider contract preflight must additionally verify `response.provider_name == invoked_adapter.name` and `response.model_name == invoked_adapter.model_name`.
- **Future Async, Streaming & Budget Contracts (M1/M3):** `ProviderRequest` adds `timeout_seconds` in M0.2; Milestone 1+ will extend `ProviderAdapter` with asynchronous execution (`execute_async`), cancellation tokens, streaming event callbacks, and pre-flight token/USD budget checks backed by an externalized deployment pricing table (never hardcoded in core).
