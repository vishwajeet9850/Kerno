# Kerno — Milestone 1-A Report

*(Package identifier, imports, database paths, and historical M0 reports remain `autofoundry` in this phase.)*

**Status:** **Incomplete / In Progress** (real end-to-end in-flight HTTP cancellation is now implemented and verified offline; live Gemini API connectivity has not been tested; additional M1-A deliverables remain pending).

**Scope:** M1-A provider connectivity foundation, redirect API-key protection, strict nested Gemini response validation, and real socket-level cancellation via `CancellationToken` + `CancellableProviderAdapter` ([ADR-0006](adr/0006-synchronous-abortable-http-cancellation.md)). No arbitrary user-prompt execution, shell/filesystem tools, autonomous agent loops, M1-B prompt-injection work, or new dependencies were introduced.

---

## 1. Review Findings Addressed

### Finding 1 — Block Cross-Origin Redirects (`x-goog-api-key` Protection)
- **Problem:** The initial `urllib.request.urlopen()` transport followed HTTP redirects by default and could preserve custom headers such as `x-goog-api-key` across an origin change.
- **Change (`src/autofoundry/providers/gemini.py`):**
  - Added `_origin()` normalizing `(scheme, hostname, port)` (defaulting `https -> 443`, `http -> 80`).
  - Replaced the urllib transport with `http.client.HTTPSConnection`. `_default_transport()` requires an HTTPS initial URL and manually follows only redirects that remain on the exact same HTTPS origin.
  - A redirect to another host, HTTP, or another port raises `_DisallowedRedirectError` (a non-retryable `ProviderResponseError`) before a request is sent to that destination.
- **Regression Tests (`tests/unit/test_gemini_provider.py`):**
  - `test_default_transport_blocks_disallowed_redirects_without_forwarding_key` verifies cross-origin HTTPS (`https://evil.example/capture`), scheme downgrade (`http://...`), and port change (`...:8443`) redirects are blocked after exactly one request, raising `ProviderResponseError` (`retryable=False`) with zero key leakage.
  - `test_same_origin_https_redirect_is_allowed` verifies redirects staying on the exact same HTTPS origin remain permitted.

### Finding 2 — Strict Nested Gemini Response Shape Validation
- **Problem:** `GeminiProvider.execute()` accessed `first.get("content", {}).get("parts")` and `parts[0].get("text")`, which could raise `AttributeError` when nested JSON fields were `null`, strings, lists, or integers.
- **Change (`src/autofoundry/providers/gemini.py`):**
  - Explicitly validates every layer (`payload` dict, `candidates` non-empty list, `candidates[0]` dict, `content` dict, `parts` non-empty list, `parts[0]` dict, `parts[0]["text"]` str), raising typed `ProviderResponseError` (`retryable=False`) on any malformed shape.
- **Regression Test (`tests/unit/test_gemini_provider.py`):**
  - `test_execute_malformed_nested_response_shapes_raise_provider_response_error` (19 parametrized malformed payloads covering invalid JSON, non-dict root, bad `candidates`, bad `content`, bad `parts`, and bad `text` values) confirms every case raises `ProviderResponseError` with `retryable=False`.

### Finding 3 — Real End-to-End In-Flight HTTP Cancellation
- **Prior Gap:** `urllib.request.urlopen()` was blocking and could not abort an in-flight socket read when cancelled.
- **Decision & Implementation ([ADR-0006](adr/0006-synchronous-abortable-http-cancellation.md)):**
  - Added thread-safe `CancellationToken` (`cancel()`, `is_cancelled`, `wait()`, `register()` returning `unregister()`) and optional `CancellableProviderAdapter` (`execute_cancellable`) in `src/autofoundry/providers/base.py`, keeping `ProviderAdapter.execute()` backward-compatible.
  - Replaced `urllib.request.urlopen()` in `src/autofoundry/providers/gemini.py` with abortable `http.client.HTTPSConnection` and same-origin HTTPS redirect validation.
  - Added `_connect_tcp_cancellable()` (non-blocking `connect_ex()` + `select.select` polling) and `_tls_handshake_cancellable()` (`wrap_socket(..., do_handshake_on_connect=False)` + non-blocking `do_handshake()` loop handling `SSLWantReadError` / `SSLWantWriteError` via `select.select`) so `HTTPSConnection` connection setup and TLS handshake cancel promptly on the calling thread without detached worker threads (`M1A-CANCEL-001`).
  - Added `_AbortHandle` to retain the live OS socket across `http.client` state transitions. It enables cross-thread socket shutdown after TCP/TLS setup; during non-blocking connect and TLS handshake, the worker thread polls the token and closes its own socket. This avoids invalidating a Windows socket handle while OpenSSL is inside `do_handshake()`.
  - Paired socket shutdown during request I/O with short-slice `select.select` (`0.05s`) readability polling respecting `ssl.SSLSocket.pending()` and the total deadline. This ensures prompt cancellation on Windows Winsock where `shutdown(SHUT_RDWR)` does not reliably wake an already-blocked loopback `recv_into`.
  - Guarded `select.select` against `OSError` / `ValueError` during concurrent socket close so cancellation always maps cleanly to `ProviderCancelledError`.
  - Updated `Orchestrator.execute_provider_step(..., cancel_token=...)` to check pre-cancelled tokens (`attempts=0`), invoke `execute_cancellable`, wake immediately during retry backoff via `cancel_token.wait()`, treat `ProviderCancelledError` as non-retryable, emit one `PROVIDER_FAILED` event, preserve task state and token accounting, and leave SQLite healthy.
  - Relaxed `ProviderFailureMetadata.attempts` minimum from `1` to `0` in `src/autofoundry/models.py` so pre-dispatch cancellations record `attempts=0` honestly.
- **Regression Tests:**
  - `tests/unit/test_gemini_provider.py::test_default_https_transport_cancels_stalled_tls_handshake_promptly` (`M1A-CANCEL-001`): uses the real default `HTTPSConnection` factory against a raw TCP listener that accepts and stalls the TLS handshake; proves prompt cancellation (`< 2.0s`), `ProviderCancelledError` (`retryable=False`), zero secret leakage, and no background worker thread left alive.
  - `tests/unit/test_gemini_provider.py::test_default_transport_cancels_inflight_real_tcp_socket_promptly`: starts a real local `ThreadingHTTPServer` blocking `POST` responses for 10s, cancels via `CancellationToken` while the request is in flight, and proves termination in `< 2.0s` with `ProviderCancelledError` (`retryable=False`).
  - `tests/integration/test_m1a_provider_foundation.py::test_end_to_end_inflight_gemini_cancellation_and_store_health`: end-to-end orchestrator + `GeminiProvider` + local hanging TCP HTTP server; proves prompt cancellation, `request_count == 1` (no retry), one `PROVIDER_FAILED` event (`error_code="cancelled"`, `retryable=False`, `attempts=1`), unchanged `PLANNING` state, zero `AGENT_RESULT_RECORDED` / zero tokens, and healthy subsequent SQLite transitions.
  - `tests/integration/test_m1a_provider_foundation.py::test_pre_cancelled_token_skips_dispatch_and_records_zero_attempts`: proves pre-cancelled tokens skip adapter execution completely and emit one `PROVIDER_FAILED` with `attempts=0`.

---

## 2. Files Changed in This Pass

- `src/autofoundry/models.py` — Relaxed `ProviderFailureMetadata.attempts` constraint to `ge=0` for pre-dispatch cancellations.
- `src/autofoundry/providers/base.py` — Added `CancellationToken` and `CancellableProviderAdapter`.
- `src/autofoundry/providers/gemini.py` — Replaced `urllib.request.urlopen()` with abortable `http.client.HTTPSConnection`, same-origin HTTPS redirect validation, `_AbortHandle`, `_wait_for_readable` `select` polling, and `execute_cancellable()`.
- `src/autofoundry/orchestrator.py` — Added optional `cancel_token` parameter to `execute_provider_step()`, pre-dispatch check, `CancellableProviderAdapter` dispatch, and interruptible retry backoff.
- `src/autofoundry/providers/__init__.py` & `src/autofoundry/__init__.py` — Exported `CancellationToken` and `CancellableProviderAdapter`.
- `tests/unit/test_gemini_provider.py` — Updated redirect tests for `http.client` transport and added real loopback TCP socket cancellation test.
- `tests/integration/test_m1a_provider_foundation.py` — Added end-to-end in-flight socket cancellation and pre-cancelled token integration tests.
- `docs/adr/0006-synchronous-abortable-http-cancellation.md` — New ADR recording the cancellation design.
- `docs/ROADMAP.md` — Checked off in-flight HTTP cancellation while keeping M1-A incomplete for remaining deliverables.
- `docs/MILESTONE_1_A_REPORT.md` — Updated Kerno M1-A report.

*(All prior M0.2–M0.3.3 foundations, including M0.3.3 field-ownership enforcement, remain intact.)*

---

## 3. Verification Commands & Observed Results

*(Executed after the final edit, offline with zero real credentials)*

- `.\.venv\Scripts\ruff.exe check .` -> `All checks passed!` (exit `0`)
- `.\.venv\Scripts\ruff.exe format --check .` -> `60 files already formatted` (exit `0`)
- `.\.venv\Scripts\pytest.exe` -> `166 passed` (exit `0`, zero failures, zero skips, zero xfails)
- `.\.venv\Scripts\python.exe scripts/verify_foundation.py` -> `OK: Task 'verify-task-001' verified across restart -> state=COMPLETED, total_events=15` (exit `0`)
- `test_default_https_transport_cancels_stalled_tls_handshake_promptly` -> passed in five consecutive focused runs after the cancellation race fix.

**Live Gemini API check performed:** **No** (no `GEMINI_API_KEY` supplied; all tests used offline mock/fake transports or a local loopback `127.0.0.1` HTTP server and synthetic placeholder strings).

---

## 4. Remaining M1-A Gaps & Follow-Up

1. **Synchronous DNS Lookup:** `socket.getaddrinfo()` remains a blocking OS resolver call and cannot be interrupted mid-DNS-lookup without an external async DNS resolver.
2. **Live Gemini Connectivity Verification:** Run `.\.venv\Scripts\autofoundry.exe doctor --provider gemini --live` once an official `GEMINI_API_KEY` is provided.
3. **Remaining Adapters, Routing & Streaming:** `OpenAIProvider`, `AnthropicProvider`, cloud IAM/ADC wiring, per-role `cross_family` routing validation, and streaming contracts.
4. **Budget & Migration Plumbing:** Externalized pricing catalog, `schema_migrations` (`v1 -> v2+`) with execution-claim leases (`active_lease_id`, `lease_owner`, `lease_expires_at` per `AUD-018`), and UTC datetime normalization (`AUD-012`).
5. **Future Async Layer:** If later milestones introduce high-concurrency async orchestration or streaming UIs, add an async transport (`execute_async`) behind `ProviderAdapter`.
