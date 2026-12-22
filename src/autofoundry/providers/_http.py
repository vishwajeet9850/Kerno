"""Shared abortable HTTPS transport for official provider adapters.

Provides:
- Non-blocking TCP connect (`connect_ex` + `select.select` polling)
- Non-blocking TLS handshake (`do_handshake_on_connect=False` + `select.select`)
- Safe `_AbortHandle` keeping socket ownership on the worker thread during setup
  and enabling cross-thread shutdown/close for blocking writes and reads
- Same-origin HTTPS redirect validation (blocking cross-origin credential leakage,
  HTTP downgrades, and port changes)
"""

from __future__ import annotations

import contextlib
import errno
import http.client
import os
import select
import socket
import ssl
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from autofoundry.errors import (
    ProviderCancelledError,
    ProviderConnectionError,
    ProviderResponseError,
    ProviderTimeoutError,
)
from autofoundry.providers.base import CancellationToken
from autofoundry.security import redact_text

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
class HttpRequest:
    """Normalized HTTP request passed to a provider transport layer."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None
    timeout_seconds: float


@dataclass(frozen=True)
class HttpResponse:
    """Normalized HTTP response returned by a provider transport layer."""

    status_code: int
    body: bytes
    headers: Mapping[str, str] | None = None


HttpTransport = Callable[[HttpRequest], HttpResponse]
ConnectionFactory = Callable[[str, int, float], http.client.HTTPConnection]


class DisallowedRedirectError(ProviderResponseError):
    """Raised when an HTTP redirect leaves the allowed HTTPS origin."""


def redact_secret_literal(text: str, secret: str | None) -> str:
    """Scrub exact secret value (if present) in addition to pattern-based redaction."""
    redacted = redact_text(text)
    if secret and len(secret) >= 6:
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def origin(url: str) -> tuple[str, str, int | None]:
    """Return normalized ``(scheme, hostname, port)`` for redirect origin comparisons."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError as exc:
        raise ProviderResponseError("http", "Invalid port in provider URL.") from exc
    if port is None and scheme == "https":
        port = 443
    elif port is None and scheme == "http":
        port = 80
    return (scheme, host, port)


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
            raise ProviderCancelledError(provider_name, f"{provider_name} request cancelled.")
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
                raise ProviderCancelledError(
                    provider_name, f"{provider_name} request cancelled."
                ) from exc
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
        raise ProviderCancelledError(provider_name, f"{provider_name} request cancelled.")
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    last_err: OSError | None = None
    for family, socktype, proto, _canonname, sockaddr in infos:
        if cancel_token.is_cancelled:
            raise ProviderCancelledError(provider_name, f"{provider_name} request cancelled.")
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
                        raise ProviderCancelledError(
                            provider_name, f"{provider_name} request cancelled."
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"Timed out after {timeout_seconds}s")
                    poll = min(remaining, _CANCEL_POLL_SECONDS)
                    try:
                        _r, writable, exceptional = select.select([], [raw_sock], [raw_sock], poll)
                    except (OSError, ValueError) as exc:
                        if cancel_token.is_cancelled:
                            raise ProviderCancelledError(
                                provider_name, f"{provider_name} request cancelled."
                            ) from exc
                        raise
                    if writable or exceptional:
                        so_err = raw_sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if so_err != 0:
                            raise OSError(so_err, os.strerror(so_err))
                        break
            return raw_sock
        except (ProviderCancelledError, TimeoutError):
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
            raise ProviderCancelledError(provider_name, f"{provider_name} request cancelled.")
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
                _shutdown_and_close_socket(tls_sock)
                if cancel_token.is_cancelled:
                    raise ProviderCancelledError(
                        provider_name, f"{provider_name} request cancelled."
                    ) from exc
                raise
        except ssl.SSLWantWriteError:
            try:
                select.select([], [tls_sock], [], poll)
            except (OSError, ValueError) as exc:
                _shutdown_and_close_socket(tls_sock)
                if cancel_token.is_cancelled:
                    raise ProviderCancelledError(
                        provider_name, f"{provider_name} request cancelled."
                    ) from exc
                raise
        except BaseException:
            _shutdown_and_close_socket(tls_sock)
            if cancel_token.is_cancelled:
                raise ProviderCancelledError(
                    provider_name, f"{provider_name} request cancelled."
                ) from None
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


def default_https_transport(
    req: HttpRequest,
    *,
    provider_name: str,
    cancel_token: CancellationToken | None = None,
    connection_factory: ConnectionFactory | None = None,
) -> HttpResponse:
    """Execute HTTPS requests using abortable ``http.client`` connections.

    Restricts redirects to the exact same HTTPS origin so authorization headers
    are never forwarded across origins or downgraded.
    """
    try:
        allowed_origin = origin(req.url)
    except ProviderResponseError as exc:
        raise ProviderResponseError(provider_name, exc.message) from exc
    if allowed_origin[0] != "https":
        raise ProviderResponseError(provider_name, f"{provider_name} API URL must use https://.")

    factory = connection_factory or _default_connection_factory
    current_url = req.url
    method = req.method
    body = req.body
    headers_to_send = dict(req.headers)

    for _redirect_count in range(_MAX_REDIRECTS + 1):
        if cancel_token is not None and cancel_token.is_cancelled:
            raise ProviderCancelledError(
                provider_name, f"{provider_name} request cancelled before send."
            )

        parsed = urllib.parse.urlsplit(current_url)
        host = parsed.hostname
        try:
            port = parsed.port or 443
        except ValueError as exc:
            raise ProviderResponseError(
                provider_name, f"{provider_name} API URL has an invalid port."
            ) from exc
        if not host:
            raise ProviderResponseError(
                provider_name, f"{provider_name} API URL is missing hostname."
            )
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
                            f"{provider_name} request cancelled after connection setup.",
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
                raise ProviderCancelledError(provider_name, f"{provider_name} request cancelled.")
            conn.request(method, target, body=body, headers=dict(headers_to_send))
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
                    raise ProviderCancelledError(
                        provider_name, f"{provider_name} request cancelled."
                    )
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
                raise ProviderCancelledError(
                    provider_name, f"{provider_name} request cancelled."
                ) from exc
            raise ProviderTimeoutError(
                provider_name,
                f"{provider_name} request timed out after {req.timeout_seconds}s: "
                f"{redact_text(str(exc))}",
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            if cancel_token is not None and cancel_token.is_cancelled:
                raise ProviderCancelledError(
                    provider_name, f"{provider_name} request cancelled."
                ) from exc
            raise ProviderConnectionError(
                provider_name,
                f"Failed to connect to {provider_name} API: {redact_text(str(exc))}",
            ) from exc
        finally:
            unregister()
            with contextlib.suppress(OSError):
                conn.close()

        if cancel_token is not None and cancel_token.is_cancelled:
            raise ProviderCancelledError(provider_name, f"{provider_name} request cancelled.")

        location = next(
            (v for k, v in headers.items() if k.lower() == "location"),
            None,
        )
        if status_code in {301, 302, 303, 307, 308} and location:
            resolved = urllib.parse.urljoin(current_url, location)
            resolved_parts = urllib.parse.urlsplit(resolved)
            if resolved_parts.username is not None or resolved_parts.password is not None:
                raise DisallowedRedirectError(
                    provider_name,
                    "Blocked redirect containing URL userinfo.",
                    status_code=status_code,
                )
            try:
                target_origin = origin(resolved)
            except ProviderResponseError as exc:
                raise DisallowedRedirectError(
                    provider_name,
                    "Blocked redirect with invalid target URL.",
                    status_code=status_code,
                ) from exc
            if target_origin[0] != "https" or target_origin != allowed_origin:
                raise DisallowedRedirectError(
                    provider_name,
                    "Blocked redirect leaving the allowed HTTPS origin.",
                    status_code=status_code,
                )
            current_url = resolved
            if status_code == 303:
                method = "GET"
                body = None
                headers_to_send = {
                    k: v
                    for k, v in headers_to_send.items()
                    if k.lower() not in {"content-type", "content-length"}
                }
            continue

        return HttpResponse(
            status_code=status_code,
            body=raw_body,
            headers=headers,
        )

    raise ProviderResponseError(provider_name, f"Too many redirects from {provider_name} API.")
