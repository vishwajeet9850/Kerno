"""Vendor-neutral AI provider abstraction for AUTOFOUNDRY."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from autofoundry.models import ProviderConnectivityReport, ProviderRequest, ProviderResponse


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
