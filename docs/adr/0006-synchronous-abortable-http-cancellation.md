# ADR-0006: Synchronous Abortable HTTP Cancellation (`CancellationToken`)

- **Status:** Accepted
- **Date:** 2026-12-21
- **Project:** Kerno *(package identifier remains `autofoundry` in this phase)*
- **Milestone:** Milestone 1-A (Provider Connectivity Foundation)

## Context

In Milestone 1-A, Kerno's initial `GeminiProvider` transport used `urllib.request.urlopen()`, which is synchronous and blocking. Catching `asyncio.CancelledError` or `KeyboardInterrupt` in the orchestrator handled exceptions injected by test doubles, but could not abort an in-flight blocking socket read.

Kerno needed a real end-to-end cancellation contract that:
1. Promptly stops an active HTTP operation (never a detached thread wrapper leaving the request running).
2. Integrates cleanly with Kerno's deterministic synchronous workflow and `SQLiteTaskEventStore` without introducing premature async complexity or new runtime dependencies.
3. Remains non-retryable, records exactly one `PROVIDER_FAILED` event, preserves task state and token accounting, and leaves SQLite healthy.

## Decision

1. **Cooperative `CancellationToken` & Optional `CancellableProviderAdapter` Protocol:**
   - Add a thread-safe `CancellationToken` (`autofoundry.providers.base`) supporting `cancel()`, `is_cancelled`, `wait(timeout)`, and abort-callback `register(callback)` returning an `unregister()` handle.
   - Keep `ProviderAdapter.execute(request)` unchanged for backward compatibility with existing adapters and test doubles.
   - Add `CancellableProviderAdapter` (`execute_cancellable(request, cancel_token)`), implemented by `GeminiProvider` and used automatically by `Orchestrator.execute_provider_step(..., cancel_token=token)`.

2. **Abortable `http.client.HTTPSConnection` Transport with Non-Blocking Connect & TLS Handshake:**
   - Replace `urllib.request.urlopen()` in `GeminiProvider`'s default transport with `http.client.HTTPSConnection` (plus explicit same-origin HTTPS redirect validation rejecting cross-origin hosts, HTTP downgrades, and port changes before sending credentials).
   - Perform TCP connect using non-blocking `connect_ex()` + `select.select` polling (`0.05s` slices) in `_connect_tcp_cancellable()`, attaching the live socket to `_AbortHandle` immediately after socket creation.
   - Perform the TLS handshake using `context.wrap_socket(..., do_handshake_on_connect=False)` and a non-blocking `do_handshake()` loop in `_tls_handshake_cancellable()` handling `SSLWantReadError` / `SSLWantWriteError` via `select.select` (`0.05s` slices). Attach the connected `SSLSocket` to `conn.sock` before `conn.request()` so `HTTPSConnection.connect()` never blocks.
   - During TCP connect and TLS handshake, the worker thread checks the token and closes its own socket on cancellation. Cross-thread socket shutdown is enabled only after setup completes; this avoids invalidating a Windows socket handle while OpenSSL is inside `do_handshake()`.
   - After setup, retain the live socket in `_AbortHandle` across `http.client` state transitions so `cancel()` can trigger `sock.shutdown(SHUT_RDWR)` and `conn.close()` to interrupt request I/O.
   - Wait for socket readability before `getresponse()` and chunked `resp.read()` using `select.select` (`0.05s` slices) while respecting `ssl.SSLSocket.pending()` and total deadline. This ensures prompt cancellation on Windows Winsock across TCP connect, TLS handshake, and response reads without detached worker threads.

3. **Orchestrator Lifecycle Semantics:**
   - Pre-cancelled tokens skip dispatch entirely, record one `PROVIDER_FAILED` event (`error_code="cancelled"`, `retryable=False`, `attempts=0`), and raise `ProviderCancelledError`.
   - In-flight cancellation raises `ProviderCancelledError` (`retryable=False`), never retries, records one `PROVIDER_FAILED` event (`attempts=attempt`), records no `AGENT_RESULT_RECORDED` or token usage, and leaves task state and SQLite intact.
   - Retry backoff sleeps use `cancel_token.wait(backoff_seconds)` so cancellation wakes immediately between attempts.

## Consequences

- **Positive:** Zero new runtime dependencies; real socket-level cancellation verified offline on Windows across **both** a stalled TLS handshake (real `HTTPSConnection` against a raw TCP listener) and an in-flight response wait (local blocking TCP HTTP server), with no detached request threads; deterministic state machine and synchronous SQLite persistence stay unchanged and thread-safe; full backward compatibility with `ProviderAdapter`.
- **Negative / Trade-offs:** `socket.getaddrinfo()` remains synchronous OS DNS resolution and cannot be interrupted mid-lookup without an external async resolver. Also does not yet provide token streaming or full async event-loop orchestration (`execute_async`). If future milestones add streaming UIs or high-concurrency async control-plane execution, an async transport (`httpx` / `execute_async`) can be layered alongside `CancellationToken` behind the same `ProviderAdapter` boundary.
- **Note on Existing Package Identifiers:** Python package paths and imports remain `autofoundry.*` during this change per repository naming scope.

## Alternatives Rejected

- **Detached thread wrapper ignoring blocked HTTP socket:** Rejected because cancelling the caller leaves the remote HTTP request running and consuming quota.
- **Immediate async-only redesign with new HTTP dependency:** Rejected as unnecessarily broad for M1-A while Kerno's orchestrator and SQLite store are intentionally synchronous and single-process.
