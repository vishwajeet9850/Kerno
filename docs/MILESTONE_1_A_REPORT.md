# AUTOFOUNDRY — Milestone 1-A Report (Targeted Correction Pass)

**Status:** **Incomplete / In Progress** (synchronous `urllib.request.urlopen` cannot cancel in-flight HTTP calls; live Gemini API connectivity has not been tested; additional M1-A deliverables remain pending).

**Scope:** M1-A provider connectivity foundation plus targeted review corrections addressing redirect API-key leakage, malformed nested Gemini response shapes, and honest cancellation semantics. No arbitrary user-prompt execution, shell/filesystem tools, autonomous agent loops, M1-B prompt-injection work, or new dependencies were introduced.

---

## 1. Review Findings Addressed

### Finding 1 — Block Cross-Origin Redirects (`x-goog-api-key` Protection)
- **Problem:** `urllib.request.urlopen()` follows HTTP redirects by default and preserves custom headers such as `x-goog-api-key`, allowing a redirect to another origin or an HTTP downgrade to receive the API key.
- **Change (`src/autofoundry/providers/gemini.py`):**
  - Added `_origin()` normalizing `(scheme, hostname, port)` (defaulting `https -> 443`, `http -> 80`).
  - Added `_SameOriginHTTPSRedirectHandler(urllib.request.HTTPRedirectHandler)` which resolves the redirect URL and raises `_DisallowedRedirectError` (subclass of `ProviderResponseError`, `retryable=False`) if the target scheme is not `https` or the origin differs from the request origin.
  - Updated `_default_transport()` to validate `https://` origin and use `urllib.request.build_opener(_SameOriginHTTPSRedirectHandler(...))` instead of default `urlopen()`.
- **Regression Tests (`tests/unit/test_gemini_provider.py`):**
  - `test_default_transport_blocks_disallowed_redirects_without_forwarding_key` verifies cross-origin HTTPS (`https://evil.example/capture`), scheme downgrade (`http://...`), and port change (`...:8443`) redirects are blocked after exactly one request, raising `ProviderResponseError` (`retryable=False`) with zero key leakage.
  - `test_same_origin_https_redirect_is_allowed` verifies redirects staying on the exact same HTTPS origin remain permitted.

### Finding 2 — Strict Nested Gemini Response Shape Validation
- **Problem:** `GeminiProvider.execute()` accessed `first.get("content", {}).get("parts")` and `parts[0].get("text")`, which could raise `AttributeError` when nested JSON fields were `null`, strings, lists, or integers.
- **Change (`src/autofoundry/providers/gemini.py`):**
  - Explicitly validates every layer (`payload` dict, `candidates` non-empty list, `candidates[0]` dict, `content` dict, `parts` non-empty list, `parts[0]` dict, `parts[0]["text"]` str), raising typed `ProviderResponseError` (`retryable=False`) on any malformed shape.
- **Regression Test (`tests/unit/test_gemini_provider.py`):**
  - `test_execute_malformed_nested_response_shapes_raise_provider_response_error` (19 parametrized malformed payloads covering invalid JSON, non-dict root, bad `candidates`, bad `content`, bad `parts`, and bad `text` values) confirms every case raises `ProviderResponseError` with `retryable=False`.

### Finding 3 — Honest Cancellation Semantics (Unresolved Gap)
- **Gap:** `ProviderAdapter.execute()` and `GeminiProvider`'s default `urllib.request` transport are **synchronous and blocking**. Catching `asyncio.CancelledError` and `KeyboardInterrupt` in `Orchestrator.execute_provider_step()` and `GeminiProvider._send()` handles exceptions raised synchronously/injected by test doubles, **not** true cancellation of an in-flight `urlopen` socket read.
- **Decision:** Rather than introducing a broad async provider/orchestrator redesign or new HTTP client dependency inside this narrow correction pass, synchronous `execute()` is retained, M1-A is marked **incomplete** in [ROADMAP.md](file:///d:/Projects/New%20folder/docs/ROADMAP.md), and the required follow-up is documented explicitly below.

---

## 2. Files Changed in This Correction Pass

- `src/autofoundry/providers/gemini.py` — Added `_DisallowedRedirectError`, `_origin()`, `_SameOriginHTTPSRedirectHandler`, opener-based `_default_transport()`, honest cancellation docstring note, and strict nested validation of `candidates` / `content` / `parts` / `text`.
- `tests/unit/test_gemini_provider.py` — Added offline regression tests for cross-origin/downgrade/port-change redirects, same-origin redirect acceptance, and 19 malformed nested response shapes.
- `docs/ROADMAP.md` — Updated M1-A status honestly to incomplete/in-progress, checking off only completed items and keeping live cancellation, live Gemini check, other adapters, routing, pricing, and schema v2 leases unchecked.
- `docs/MILESTONE_1_A_REPORT.md` — This report.

*(All prior M0.2–M0.3.3 foundations, including M0.3.3 field-ownership enforcement, and earlier M1-A files remain intact.)*

---

## 3. Verification Commands & Observed Results

*(Executed after the final edit, offline with zero real credentials)*

- `.\.venv\Scripts\ruff.exe check .` -> `All checks passed!` (exit `0`)
- `.\.venv\Scripts\ruff.exe format --check .` -> `59 files already formatted` (exit `0`)
- `.\.venv\Scripts\pytest.exe` -> `162 passed in 3.75s` (exit `0`, zero failures, zero skips, zero xfails)
- `.\.venv\Scripts\python.exe scripts/verify_foundation.py` -> `OK: Task 'verify-task-001' verified across restart -> state=COMPLETED, total_events=15` (exit `0`)

**Live Gemini API check performed:** **No** (no `GEMINI_API_KEY` supplied; all tests used offline mock/fake transports and synthetic placeholder strings).

---

## 4. Remaining M1-A Gaps & Follow-Up

1. **True In-Flight HTTP Cancellation (`AUD-011`):** Requires either an async adapter/orchestrator contract (`execute_async` backed by an async HTTP client such as `httpx` with `asyncio.Task` cancellation) or an abortable socket/connection handle shared between orchestrator and transport.
2. **Live Gemini Connectivity Verification:** Run `.\.venv\Scripts\autofoundry.exe doctor --provider gemini --live` once an official `GEMINI_API_KEY` is provided.
3. **Remaining Adapters & Routing:** `OpenAIProvider`, `AnthropicProvider`, cloud IAM/ADC wiring, per-role `cross_family` routing validation, and streaming contracts.
4. **Budget & Migration Plumbing:** Externalized pricing catalog, `schema_migrations` (`v1 -> v2+`) with execution-claim leases (`active_lease_id`, `lease_owner`, `lease_expires_at` per `AUD-018`), and UTC datetime normalization (`AUD-012`).
