"""Official Google Gemini Developer REST API adapter (Milestone 1-A).

Uses the documented Gemini API endpoint over HTTPS with ``x-goog-api-key`` header
authentication (never query-string keys, never Antigravity/browser/OAuth scraping).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import http.client
import json
import os
import re
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import SecretStr, ValidationError

from autofoundry.errors import (
    ProviderAuthenticationError,
    ProviderCancelledError,
    ProviderConnectionError,
    ProviderError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
)
from autofoundry.models import (
    AgentResult,
    ProviderConnectivityReport,
    ProviderRequest,
    ProviderResponse,
    TokenUsage,
)
from autofoundry.providers.base import CancellationToken
from autofoundry.security import redact_text

_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MAX_REDIRECTS = 5
_READ_CHUNK_BYTES = 65536
_CANCEL_POLL_SECONDS = 0.05
_CONNECT_IN_PROGRESS: frozenset[int] = frozenset(
    {
        errno.EINPROGRESS,
        errno.EWOULDBLOCK,
        errno.EALREADY,
        10035,  # WSAEWOULDBLOCK on Windows Winsock
    }
)


@dataclass(frozen=True)
class GeminiHttpRequest:
    """Normalized HTTP request passed to the Gemini transport layer."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None
    timeout_seconds: float


@dataclass(frozen=True)
class GeminiHttpResponse:
    """Normalized HTTP response returned by the Gemini transport layer."""

    status_code: int
    body: bytes
    headers: Mapping[str, str] | None = None


GeminiTransport = Callable[[GeminiHttpRequest], GeminiHttpResponse]


class _DisallowedRedirectError(ProviderResponseError):
    """Raised when a Gemini HTTP redirect leaves the allowed HTTPS origin."""


def _origin(url: str) -> tuple[str, str, int | None]:
    """Return normalized ``(scheme, hostname, port)`` for redirect origin comparisons."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None and scheme == "https":
        port = 443
    elif port is None and scheme == "http":
        port = 80
    return (scheme, host, port)


ConnectionFactory = Callable[[str, int, float], http.client.HTTPConnection]


def _default_connection_factory(host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    return http.client.HTTPSConnection(
        host,
        port,
        timeout=timeout,
        context=ssl.create_default_context(),
    )


def _wait_for_readable(
    sock: socket.socket,
    *,
    deadline: float,
    timeout_seconds: float,
    provider_name: str,
    cancel_token: CancellationToken | None,
) -> None:
    """Wait until ``sock`` is readable, honouring cancellation and total deadline.

    Polling with ``select.select`` in short slices guarantees prompt cancellation
    even on Windows Winsock where ``shutdown(SHUT_RDWR)`` does not always wake an
    already-blocked ``recv_into`` call on a loopback socket.
    """
    while True:
        if cancel_token is not None and cancel_token.is_cancelled:
            raise ProviderCancelledError(provider_name, "Gemini request cancelled.")
        if isinstance(sock, ssl.SSLSocket) and sock.pending() > 0:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out after {timeout_seconds}s")
        poll_timeout = (
            min(remaining, _CANCEL_POLL_SECONDS) if cancel_token is not None else remaining
        )
        try:
            readable, _, _ = select.select([sock], [], [], poll_timeout)
        except (OSError, ValueError) as exc:
            if cancel_token is not None and cancel_token.is_cancelled:
                raise ProviderCancelledError(provider_name, "Gemini request cancelled.") from exc
            raise
        if readable:
            return


def _shutdown_and_close_socket(sock: socket.socket) -> None:
    """Shutdown both directions on an OS socket to immediately unblock active I/O."""
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


class _AbortHandle:
    """Thread-safe holder retaining the live socket across http.client transitions."""

    def __init__(self, conn: http.client.HTTPConnection) -> None:
        self._lock = threading.Lock()
        self._conn = conn
        self._sock: socket.socket | None = None
        self._aborted = False
        self._abort_enabled = False

    def attach_socket(self, sock: socket.socket | None) -> None:
        if sock is None:
            return
        with self._lock:
            self._sock = sock
            should_abort = self._aborted and self._abort_enabled
        if should_abort:
            _shutdown_and_close_socket(sock)

    def enable_abort(self) -> None:
        """Allow cross-thread socket close after non-blocking connection setup.

        TCP connect and TLS handshake poll the cancellation token themselves.
        Closing an ``SSLSocket`` from the cancelling thread while
        ``do_handshake()`` is active can invalidate the Windows socket handle
        inside the OpenSSL call, so those phases keep socket ownership on the
        worker thread. Once setup completes, blocking request writes and reads
        use this abort callback to wake promptly.
        """
        with self._lock:
            self._abort_enabled = True
            should_abort = self._aborted
            sock = self._sock if self._sock is not None else self._conn.sock
            conn = self._conn
        if should_abort:
            if sock is not None:
                _shutdown_and_close_socket(sock)
            with contextlib.suppress(OSError):
                conn.close()

    def abort(self) -> None:
        with self._lock:
            self._aborted = True
            should_abort = self._abort_enabled
            sock = self._sock if self._sock is not None else self._conn.sock
            conn = self._conn
        if should_abort:
            if sock is not None:
                _shutdown_and_close_socket(sock)
            with contextlib.suppress(OSError):
                conn.close()


def _connect_tcp_cancellable(
    host: str,
    port: int,
    *,
    deadline: float,
    timeout_seconds: float,
    provider_name: str,
    cancel_token: CancellationToken,
    abort_handle: _AbortHandle,
) -> socket.socket:
    """Open a TCP socket using non-blocking ``connect_ex`` + ``select`` polling.

    Note: ``socket.getaddrinfo`` itself is synchronous OS DNS resolution and
    cannot be interrupted mid-lookup without an external async resolver.
    """
    if cancel_token.is_cancelled:
        raise ProviderCancelledError(provider_name, "Gemini request cancelled.")
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    last_err: OSError | None = None
    for family, socktype, proto, _canonname, sockaddr in infos:
        if cancel_token.is_cancelled:
            raise ProviderCancelledError(provider_name, "Gemini request cancelled.")
        raw_sock = socket.socket(family, socktype, proto)
        abort_handle.attach_socket(raw_sock)
        try:
            raw_sock.setblocking(False)
            err = raw_sock.connect_ex(sockaddr)
            if err != 0 and err not in _CONNECT_IN_PROGRESS:
                raise OSError(err, os.strerror(err))
            if err != 0:
                while True:
                    if cancel_token.is_cancelled:
                        raise ProviderCancelledError(provider_name, "Gemini request cancelled.")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"Timed out after {timeout_seconds}s")
                    poll = min(remaining, _CANCEL_POLL_SECONDS)
                    try:
                        _r, writable, exceptional = select.select([], [raw_sock], [raw_sock], poll)
                    except (OSError, ValueError) as exc:
                        if cancel_token.is_cancelled:
                            raise ProviderCancelledError(
                                provider_name, "Gemini request cancelled."
                            ) from exc
                        raise
                    if writable or exceptional:
                        so_err = raw_sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if so_err != 0:
                            raise OSError(so_err, os.strerror(so_err))
                        break
            return raw_sock
        except ProviderCancelledError:
            _shutdown_and_close_socket(raw_sock)
            raise
        except TimeoutError:
            _shutdown_and_close_socket(raw_sock)
            raise
        except OSError as exc:
            _shutdown_and_close_socket(raw_sock)
            last_err = exc
    if last_err is not None:
        raise last_err
    raise OSError(f"No addresses found for {host}:{port}")


def _tls_handshake_cancellable(
    raw_sock: socket.socket,
    *,
    host: str,
    context: ssl.SSLContext,
    deadline: float,
    timeout_seconds: float,
    provider_name: str,
    cancel_token: CancellationToken,
    abort_handle: _AbortHandle,
) -> ssl.SSLSocket:
    """Complete a non-blocking TLS handshake while polling ``cancel_token``."""
    tls_sock = context.wrap_socket(
        raw_sock,
        server_hostname=host,
        do_handshake_on_connect=False,
    )
    abort_handle.attach_socket(tls_sock)
    while True:
        if cancel_token.is_cancelled:
            _shutdown_and_close_socket(tls_sock)
            raise ProviderCancelledError(provider_name, "Gemini request cancelled.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _shutdown_and_close_socket(tls_sock)
            raise TimeoutError(f"Timed out after {timeout_seconds}s")
        poll = min(remaining, _CANCEL_POLL_SECONDS)
        try:
            tls_sock.do_handshake()
            return tls_sock
        except ssl.SSLWantReadError:
            try:
                select.select([tls_sock], [], [], poll)
            except (OSError, ValueError) as exc:
                if cancel_token.is_cancelled:
                    _shutdown_and_close_socket(tls_sock)
                    raise ProviderCancelledError(
                        provider_name, "Gemini request cancelled."
                    ) from exc
                _shutdown_and_close_socket(tls_sock)
                raise
        except ssl.SSLWantWriteError:
            try:
                select.select([], [tls_sock], [], poll)
            except (OSError, ValueError) as exc:
                if cancel_token.is_cancelled:
                    _shutdown_and_close_socket(tls_sock)
                    raise ProviderCancelledError(
                        provider_name, "Gemini request cancelled."
                    ) from exc
                _shutdown_and_close_socket(tls_sock)
                raise
        except BaseException:
            _shutdown_and_close_socket(tls_sock)
            if cancel_token.is_cancelled:
                raise ProviderCancelledError(provider_name, "Gemini request cancelled.") from None
            raise


def _connect_connection_cancellable(
    conn: http.client.HTTPConnection,
    *,
    deadline: float,
    timeout_seconds: float,
    provider_name: str,
    cancel_token: CancellationToken,
    abort_handle: _AbortHandle,
) -> None:
    """Connect an ``HTTPConnection`` / ``HTTPSConnection`` without blocking cancellation."""
    raw_sock = _connect_tcp_cancellable(
        conn.host,
        conn.port,
        deadline=deadline,
        timeout_seconds=timeout_seconds,
        provider_name=provider_name,
        cancel_token=cancel_token,
        abort_handle=abort_handle,
    )
    if isinstance(conn, http.client.HTTPSConnection):
        context = getattr(conn, "_context", None) or ssl.create_default_context()
        active_sock: socket.socket = _tls_handshake_cancellable(
            raw_sock,
            host=conn.host,
            context=context,
            deadline=deadline,
            timeout_seconds=timeout_seconds,
            provider_name=provider_name,
            cancel_token=cancel_token,
            abort_handle=abort_handle,
        )
    else:
        active_sock = raw_sock
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _shutdown_and_close_socket(active_sock)
        raise TimeoutError(f"Timed out after {timeout_seconds}s")
    active_sock.setblocking(True)
    active_sock.settimeout(remaining)
    conn.sock = active_sock
    abort_handle.attach_socket(active_sock)


def _default_transport(
    req: GeminiHttpRequest,
    *,
    provider_name: str = "gemini",
    cancel_token: CancellationToken | None = None,
    connection_factory: ConnectionFactory | None = None,
) -> GeminiHttpResponse:
    """Execute HTTPS requests using abortable ``http.client`` connections.

    Restricts redirects to the exact same HTTPS origin so custom auth headers
    such as ``x-goog-api-key`` are never forwarded across origins or downgraded.
    When ``cancel_token`` is supplied, cancelling it immediately shuts down the
    active OS socket and closes the connection, promptly aborting in-flight I/O.
    """
    allowed_origin = _origin(req.url)
    if allowed_origin[0] != "https":
        raise ProviderResponseError(provider_name, "Gemini API URL must use https://.")

    factory = connection_factory or _default_connection_factory
    current_url = req.url
    method = req.method
    body = req.body

    for _redirect_count in range(_MAX_REDIRECTS + 1):
        if cancel_token is not None and cancel_token.is_cancelled:
            raise ProviderCancelledError(provider_name, "Gemini request cancelled before send.")

        parsed = urllib.parse.urlsplit(current_url)
        host = parsed.hostname
        port = parsed.port or 443
        if not host:
            raise ProviderResponseError(provider_name, "Gemini API URL is missing hostname.")
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        conn = factory(host, port, req.timeout_seconds)
        abort_handle = _AbortHandle(conn)
        deadline = time.monotonic() + req.timeout_seconds
        orig_connect = getattr(conn, "connect", None)
        if callable(orig_connect):

            def _tracked_connect(
                _orig: Callable[[], None] = orig_connect,
                _conn: http.client.HTTPConnection = conn,
                _handle: _AbortHandle = abort_handle,
                _deadline: float = deadline,
            ) -> None:
                if cancel_token is not None and isinstance(_conn, http.client.HTTPConnection):
                    _connect_connection_cancellable(
                        _conn,
                        deadline=_deadline,
                        timeout_seconds=req.timeout_seconds,
                        provider_name=provider_name,
                        cancel_token=cancel_token,
                        abort_handle=_handle,
                    )
                    _handle.enable_abort()
                    if cancel_token.is_cancelled:
                        raise ProviderCancelledError(
                            provider_name,
                            "Gemini request cancelled after connection setup.",
                        )
                    return
                _orig()
                _handle.attach_socket(_conn.sock)

            conn.connect = _tracked_connect  # type: ignore[method-assign]
        unregister = (
            cancel_token.register(abort_handle.abort)
            if cancel_token is not None
            else (lambda: None)
        )
        try:
            if cancel_token is not None and cancel_token.is_cancelled:
                raise ProviderCancelledError(provider_name, "Gemini request cancelled.")
            conn.request(method, target, body=body, headers=dict(req.headers))
            active_sock = conn.sock
            abort_handle.attach_socket(active_sock)
            if active_sock is not None and cancel_token is not None:
                _wait_for_readable(
                    active_sock,
                    deadline=deadline,
                    timeout_seconds=req.timeout_seconds,
                    provider_name=provider_name,
                    cancel_token=cancel_token,
                )
            resp = conn.getresponse()
            status_code = int(resp.status)
            headers = dict(resp.getheaders())

            chunks: list[bytes] = []
            while True:
                if cancel_token is not None and cancel_token.is_cancelled:
                    raise ProviderCancelledError(provider_name, "Gemini request cancelled.")
                if active_sock is not None and cancel_token is not None:
                    _wait_for_readable(
                        active_sock,
                        deadline=deadline,
                        timeout_seconds=req.timeout_seconds,
                        provider_name=provider_name,
                        cancel_token=cancel_token,
                    )
                chunk = resp.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                chunks.append(chunk)
            raw_body = b"".join(chunks)
        except ProviderCancelledError:
            raise
        except TimeoutError as exc:
            if cancel_token is not None and cancel_token.is_cancelled:
                raise ProviderCancelledError(provider_name, "Gemini request cancelled.") from exc
            raise ProviderTimeoutError(
                provider_name,
                f"Gemini request timed out after {req.timeout_seconds}s: {redact_text(str(exc))}",
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            if cancel_token is not None and cancel_token.is_cancelled:
                raise ProviderCancelledError(provider_name, "Gemini request cancelled.") from exc
            raise ProviderConnectionError(
                provider_name,
                f"Failed to connect to Gemini API: {redact_text(str(exc))}",
            ) from exc
        finally:
            unregister()
            with contextlib.suppress(OSError):
                conn.close()

        if cancel_token is not None and cancel_token.is_cancelled:
            raise ProviderCancelledError(provider_name, "Gemini request cancelled.")

        location = next(
            (v for k, v in headers.items() if k.lower() == "location"),
            None,
        )
        if status_code in {301, 302, 303, 307, 308} and location:
            resolved = urllib.parse.urljoin(current_url, location)
            target_origin = _origin(resolved)
            if target_origin[0] != "https" or target_origin != allowed_origin:
                raise _DisallowedRedirectError(
                    provider_name,
                    "Blocked redirect leaving the allowed HTTPS origin.",
                    status_code=status_code,
                )
            current_url = resolved
            if status_code == 303:
                method = "GET"
                body = None
            continue

        return GeminiHttpResponse(
            status_code=status_code,
            body=raw_body,
            headers=headers,
        )

    raise ProviderResponseError(provider_name, "Too many redirects from Gemini API.")


def _extract_error_message(body: bytes, status_code: int) -> str:
    """Extract a concise, redacted message from a Gemini error JSON payload."""
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                return redact_text(err["message"])
    except (ValueError, UnicodeDecodeError):
        pass
    return f"HTTP {status_code} from Gemini API."


def _parse_usage_metadata(provider_name: str, payload: dict[str, Any]) -> TokenUsage | None:
    """Parse ``usageMetadata`` strictly; return ``None`` when absent, error if malformed."""
    if "usageMetadata" not in payload or payload["usageMetadata"] is None:
        return None
    raw_usage = payload["usageMetadata"]
    if not isinstance(raw_usage, dict):
        raise ProviderResponseError(
            provider_name,
            "Malformed usageMetadata: expected JSON object.",
        )

    def _read_non_neg_int(key: str) -> int:
        val = raw_usage.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            raise ProviderResponseError(
                provider_name,
                f"Malformed usageMetadata.{key}: expected non-negative integer.",
            )
        return val

    if "promptTokenCount" not in raw_usage or "candidatesTokenCount" not in raw_usage:
        raise ProviderResponseError(
            provider_name,
            "Incomplete usageMetadata: promptTokenCount and candidatesTokenCount are required.",
        )

    return TokenUsage(
        input_tokens=_read_non_neg_int("promptTokenCount"),
        output_tokens=_read_non_neg_int("candidatesTokenCount"),
    )


class GeminiProvider:
    """ProviderAdapter & ProviderDiagnostics for the official Google Gemini API."""

    def __init__(
        self,
        *,
        api_key: SecretStr | None = None,
        model_name: str = "gemini-2.5-flash",
        provider_name: str = "gemini",
        base_url: str = _DEFAULT_BASE_URL,
        timeout_seconds: float = 30.0,
        transport: GeminiTransport | None = None,
        connection_factory: ConnectionFactory | None = None,
    ) -> None:
        self._name = provider_name
        self._model_name = model_name.strip()
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._connection_factory = connection_factory
        self._custom_transport = transport
        self._transport: GeminiTransport = (
            transport
            if transport is not None
            else lambda req: _default_transport(
                req,
                provider_name=self._name,
                connection_factory=self._connection_factory,
            )
        )

    def __repr__(self) -> str:
        has_key = bool(self._api_key and self._api_key.get_secret_value().strip())
        return (
            f"GeminiProvider(name={self._name!r}, model_name={self._model_name!r}, "
            f"has_api_key={has_key})"
        )

    @property
    def name(self) -> str:
        """Return the adapter identifier."""
        return self._name

    @property
    def model_name(self) -> str:
        """Return the configured Gemini model identifier."""
        return self._model_name

    def _validate_config(self) -> tuple[str | None, str | None]:
        """Validate non-network configuration and return ``(api_key, error_message)``."""
        if not self._model_name or not _MODEL_NAME_RE.match(self._model_name):
            return None, f"Invalid Gemini model name '{redact_text(self._model_name)}'."
        if not self._base_url.startswith("https://"):
            return None, "Gemini API base_url must use https://."
        if self._api_key is None:
            return None, "Missing GEMINI_API_KEY credential."
        secret = self._api_key.get_secret_value().strip()
        if not secret:
            return None, "GEMINI_API_KEY credential is empty."
        return secret, None

    def _send(
        self,
        req: GeminiHttpRequest,
        *,
        cancel_token: CancellationToken | None = None,
    ) -> GeminiHttpResponse:
        try:
            if self._custom_transport is None:
                return _default_transport(
                    req,
                    provider_name=self._name,
                    cancel_token=cancel_token,
                    connection_factory=self._connection_factory,
                )
            if cancel_token is not None and cancel_token.is_cancelled:
                raise ProviderCancelledError(self._name, "Gemini request cancelled.")
            return self._custom_transport(req)
        except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
            raise
        except TimeoutError as exc:
            raise ProviderTimeoutError(
                self._name,
                f"Gemini request timed out after {req.timeout_seconds}s: {redact_text(str(exc))}",
            ) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, TimeoutError):
                raise ProviderTimeoutError(
                    self._name,
                    f"Gemini request timed out after {req.timeout_seconds}s.",
                ) from exc
            raise ProviderConnectionError(
                self._name,
                f"Failed to connect to Gemini API: {redact_text(str(reason))}",
            ) from exc
        except ProviderError:
            raise
        except OSError as exc:
            raise ProviderConnectionError(
                self._name,
                f"Network error contacting Gemini API: {redact_text(str(exc))}",
            ) from exc

    def _map_http_error(self, resp: GeminiHttpResponse) -> ProviderError:
        message = _extract_error_message(resp.body, resp.status_code)
        code = resp.status_code
        if code in {401, 403}:
            return ProviderAuthenticationError(self._name, message, status_code=code)
        if code == 429:
            return ProviderRateLimitError(self._name, message, status_code=code)
        if code >= 500:
            return ProviderConnectionError(self._name, message, status_code=code)
        return ProviderResponseError(self._name, message, status_code=code)

    def check_connectivity(
        self,
        *,
        live: bool = False,
        timeout_seconds: float = 10.0,
    ) -> ProviderConnectivityReport:
        """Validate config and optionally verify auth/reachability via read-only GET.

        Never executes user prompts, accesses project files, or invokes tools.
        """
        secret, config_err = self._validate_config()
        if config_err is not None or secret is None:
            return ProviderConnectivityReport(
                provider_name=self._name,
                model_name=self._model_name or "<unset>",
                config_valid=False,
                live_checked=False,
                live_connected=None,
                status="config_invalid",
                message=config_err or "Invalid Gemini configuration.",
            )

        if not live:
            return ProviderConnectivityReport(
                provider_name=self._name,
                model_name=self._model_name,
                config_valid=True,
                live_checked=False,
                live_connected=None,
                status="config_only",
                message=(
                    "Configuration valid (live API connectivity was not checked; pass --live "
                    "to probe the official Gemini models endpoint)."
                ),
            )

        req = GeminiHttpRequest(
            method="GET",
            url=f"{self._base_url}/models/{self._model_name}",
            headers={"x-goog-api-key": secret, "Accept": "application/json"},
            body=None,
            timeout_seconds=timeout_seconds,
        )
        started = time.perf_counter()
        try:
            resp = self._send(req)
        except ProviderTimeoutError as exc:
            return ProviderConnectivityReport(
                provider_name=self._name,
                model_name=self._model_name,
                config_valid=True,
                live_checked=True,
                live_connected=False,
                status="timeout",
                message=exc.message,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
        except ProviderCancelledError as exc:
            return ProviderConnectivityReport(
                provider_name=self._name,
                model_name=self._model_name,
                config_valid=True,
                live_checked=True,
                live_connected=False,
                status="cancelled",
                message=exc.message,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
        except ProviderAuthenticationError as exc:
            return ProviderConnectivityReport(
                provider_name=self._name,
                model_name=self._model_name,
                config_valid=True,
                live_checked=True,
                live_connected=False,
                status="auth_failed",
                message=exc.message,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )
        except ProviderError as exc:
            return ProviderConnectivityReport(
                provider_name=self._name,
                model_name=self._model_name,
                config_valid=True,
                live_checked=True,
                live_connected=False,
                status="connection_failed",
                message=exc.message,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 3),
            )

        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
        if resp.status_code != 200:
            mapped = self._map_http_error(resp)
            status = (
                "auth_failed"
                if isinstance(mapped, ProviderAuthenticationError)
                else "connection_failed"
            )
            return ProviderConnectivityReport(
                provider_name=self._name,
                model_name=self._model_name,
                config_valid=True,
                live_checked=True,
                live_connected=False,
                status=status,
                message=mapped.message,
                latency_ms=latency_ms,
            )

        try:
            payload = json.loads(resp.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return ProviderConnectivityReport(
                provider_name=self._name,
                model_name=self._model_name,
                config_valid=True,
                live_checked=True,
                live_connected=False,
                status="connection_failed",
                message="Gemini models endpoint returned invalid JSON.",
                latency_ms=latency_ms,
            )

        if not isinstance(payload, dict) or "name" not in payload:
            return ProviderConnectivityReport(
                provider_name=self._name,
                model_name=self._model_name,
                config_valid=True,
                live_checked=True,
                live_connected=False,
                status="connection_failed",
                message="Gemini models endpoint response omitted expected 'name' field.",
                latency_ms=latency_ms,
            )

        return ProviderConnectivityReport(
            provider_name=self._name,
            model_name=self._model_name,
            config_valid=True,
            live_checked=True,
            live_connected=True,
            status="ok",
            message="Live Gemini API connectivity and authentication verified.",
            latency_ms=latency_ms,
        )

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        """Execute a structured request against Gemini ``generateContent``."""
        return self._execute_with_cancel(request, cancel_token=None)

    def execute_cancellable(
        self,
        request: ProviderRequest,
        cancel_token: CancellationToken,
    ) -> ProviderResponse:
        """Execute a structured request with real socket-level cancellation support."""
        return self._execute_with_cancel(request, cancel_token=cancel_token)

    def _execute_with_cancel(
        self,
        request: ProviderRequest,
        *,
        cancel_token: CancellationToken | None,
    ) -> ProviderResponse:
        """Internal Gemini execution shared by ``execute`` and ``execute_cancellable``."""
        secret, config_err = self._validate_config()
        if config_err is not None or secret is None:
            raise ProviderAuthenticationError(
                self._name,
                config_err or "Invalid Gemini configuration.",
            )

        body_dict: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": request.prompt}],
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
                "maxOutputTokens": request.max_output_tokens,
            },
        }
        if request.system_instruction:
            body_dict["systemInstruction"] = {"parts": [{"text": request.system_instruction}]}

        timeout = (
            request.timeout_seconds
            if request.timeout_seconds is not None
            else self._timeout_seconds
        )
        req = GeminiHttpRequest(
            method="POST",
            url=f"{self._base_url}/models/{self._model_name}:generateContent",
            headers={
                "x-goog-api-key": secret,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            body=json.dumps(body_dict).encode("utf-8"),
            timeout_seconds=timeout,
        )
        started = time.perf_counter()
        resp = self._send(req, cancel_token=cancel_token)
        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)

        if resp.status_code != 200:
            raise self._map_http_error(resp)

        try:
            payload = json.loads(resp.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ProviderResponseError(
                self._name,
                f"Gemini returned invalid JSON payload: {redact_text(str(exc))}",
                status_code=resp.status_code,
            ) from exc

        if not isinstance(payload, dict):
            raise ProviderResponseError(
                self._name,
                "Gemini response root must be a JSON object.",
                status_code=resp.status_code,
            )

        usage = _parse_usage_metadata(self._name, payload)
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise ProviderResponseError(
                self._name,
                "Gemini response contained no candidates.",
                status_code=resp.status_code,
            )
        first = candidates[0]
        if not isinstance(first, dict):
            raise ProviderResponseError(
                self._name,
                "Gemini candidate entry must be a JSON object.",
                status_code=resp.status_code,
            )
        content = first.get("content")
        if not isinstance(content, dict):
            raise ProviderResponseError(
                self._name,
                "Gemini candidate content must be a JSON object.",
                status_code=resp.status_code,
            )
        parts = content.get("parts")
        if not isinstance(parts, list) or not parts:
            raise ProviderResponseError(
                self._name,
                "Gemini candidate content did not include parts.",
                status_code=resp.status_code,
            )
        first_part = parts[0]
        if not isinstance(first_part, dict) or not isinstance(first_part.get("text"), str):
            raise ProviderResponseError(
                self._name,
                "Gemini candidate part did not include text content.",
                status_code=resp.status_code,
            )

        try:
            result_data = json.loads(first_part["text"])
            agent_result = AgentResult.model_validate(result_data)
        except (ValueError, ValidationError) as exc:
            raise ProviderResponseError(
                self._name,
                f"Gemini output failed AgentResult schema validation: {redact_text(str(exc))}",
                status_code=resp.status_code,
            ) from exc

        raw_response_id = payload.get("responseId")
        if raw_response_id is not None and not isinstance(raw_response_id, str):
            raw_response_id = str(raw_response_id)

        return ProviderResponse(
            request_id=request.request_id,
            provider_name=self._name,
            model_name=self._model_name,
            agent_result=agent_result,
            usage=usage,
            raw_response_id=raw_response_id,
            latency_ms=latency_ms,
        )
