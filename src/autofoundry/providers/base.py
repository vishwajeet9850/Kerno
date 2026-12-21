"""Vendor-neutral AI provider abstraction for AUTOFOUNDRY."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from autofoundry.models import ProviderConnectivityReport, ProviderRequest, ProviderResponse


class CancellationToken:
    """Thread-safe cooperative cancellation token with abort-callback registration."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: list[Callable[[], None]] = []

    @property
    def is_cancelled(self) -> bool:
        """Return True once cancellation has been requested."""
        return self._event.is_set()

    def cancel(self) -> None:
        """Signal cancellation and immediately invoke all registered abort callbacks."""
        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for callback in callbacks:
            with contextlib.suppress(Exception):
                callback()

    def register(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register an abort callback (invoked immediately if already cancelled).

        Returns an ``unregister()`` callable to detach the callback once the
        underlying operation completes.
        """
        invoke_now = False
        with self._lock:
            if self._event.is_set():
                invoke_now = True
            else:
                self._callbacks.append(callback)
        if invoke_now:
            with contextlib.suppress(Exception):
                callback()
            return lambda: None

        def unregister() -> None:
            with self._lock, contextlib.suppress(ValueError):
                self._callbacks.remove(callback)

        return unregister

    def wait(self, timeout_seconds: float) -> bool:
        """Block up to ``timeout_seconds`` or return early if cancelled."""
        return self._event.wait(timeout=timeout_seconds)


class RetryPolicy(BaseModel):
    """Bounded retry policy governing transient retryable provider failures."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_attempts: int = Field(default=1, ge=1, le=5)
    backoff_seconds: float = Field(default=0.0, ge=0.0, le=30.0)


@runtime_checkable
class ProviderAdapter(Protocol):
    """Abstract interface implemented by all AI model provider adapters.

    Core orchestration logic depends exclusively on this protocol and never
    imports OpenAI, Google, Anthropic, or third-party vendor SDKs.
    """

    @property
    def name(self) -> str:
        """Short unique identifier for this provider adapter (e.g., ``'mock'``)."""

    @property
    def model_name(self) -> str:
        """Configured model identifier executed by this adapter."""

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        """Execute a structured request and return a validated ProviderResponse."""


@runtime_checkable
class CancellableProviderAdapter(ProviderAdapter, Protocol):
    """Optional ProviderAdapter capability supporting in-flight request cancellation."""

    def execute_cancellable(
        self,
        request: ProviderRequest,
        cancel_token: CancellationToken,
    ) -> ProviderResponse:
        """Execute a request with cooperative abort wired to the underlying transport."""


@runtime_checkable
class ProviderDiagnostics(Protocol):
    """Optional capability for independent config/auth connectivity diagnostics.

    Implementations must never execute user project instructions, access project
    files, or invoke tools while checking connectivity.
    """

    def check_connectivity(
        self,
        *,
        live: bool = False,
        timeout_seconds: float = 10.0,
    ) -> ProviderConnectivityReport:
        """Validate configuration and, when ``live=True``, probe provider auth/reachability."""
