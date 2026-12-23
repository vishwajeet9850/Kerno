"""Typed domain exceptions for AUTOFOUNDRY."""

from __future__ import annotations

from collections.abc import Sequence


class AutoFoundryError(Exception):
    """Base exception for all AUTOFOUNDRY domain errors."""


class ConfigError(AutoFoundryError):
    """Raised when environment or runtime configuration is invalid."""


class InvalidStateTransitionError(AutoFoundryError):
    """Raised when a requested workflow state transition is not permitted."""

    def __init__(self, from_state: str, to_state: str, reason: str) -> None:
        self.from_state = from_state
        self.to_state = to_state
        self.reason = reason
        super().__init__(f"Invalid transition {from_state} -> {to_state}: {reason}")


class AuthorizationError(InvalidStateTransitionError):
    """Raised when an approval or privileged transition is denied by an authorizer."""


class RetryLimitExceededError(AutoFoundryError):
    """Raised when a retry transition would exceed the configured retry ceiling."""

    def __init__(self, task_id: str, retry_count: int, max_retries: int) -> None:
        self.task_id = task_id
        self.retry_count = retry_count
        self.max_retries = max_retries
        super().__init__(f"Task '{task_id}' exceeded retry budget ({retry_count}/{max_retries}).")


class ConcurrentModificationError(AutoFoundryError):
    """Raised when an optimistic concurrency check detects a conflicting mutation."""

    def __init__(
        self,
        task_id: str,
        *,
        expected_state: str,
        actual_state: str,
        expected_retry_count: int,
        actual_retry_count: int,
        changed_fields: Sequence[str] = (),
    ) -> None:
        self.task_id = task_id
        self.expected_state = expected_state
        self.actual_state = actual_state
        self.expected_retry_count = expected_retry_count
        self.actual_retry_count = actual_retry_count
        self.changed_fields = tuple(changed_fields)
        detail = (
            f" (changed fields: {', '.join(self.changed_fields)})" if self.changed_fields else ""
        )
        super().__init__(
            f"Concurrent modification on task '{task_id}': expected "
            f"({expected_state}, retries={expected_retry_count}), "
            f"found ({actual_state}, retries={actual_retry_count}){detail}."
        )


class TaskNotFoundError(AutoFoundryError):
    """Raised when referencing a task identifier that does not exist."""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        super().__init__(f"Task '{task_id}' was not found.")


class TaskAlreadyExistsError(AutoFoundryError):
    """Raised when attempting to create a task with an existing identifier."""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        super().__init__(f"Task '{task_id}' already exists.")


class ProviderError(AutoFoundryError):
    """Raised when a provider adapter encounters an execution or configuration error."""

    def __init__(
        self,
        provider_name: str,
        message: str,
        *,
        error_code: str = "provider_error",
        retryable: bool = False,
        status_code: int | None = None,
    ) -> None:
        from autofoundry.security import redact_text

        self.provider_name = provider_name
        self.message = redact_text(message)
        self.error_code = error_code
        self.retryable = retryable
        self.status_code = status_code
        super().__init__(f"Provider '{provider_name}' error: {self.message}")


class ProviderAuthenticationError(ProviderError):
    """Raised when provider credentials are missing, malformed, or rejected (401/403)."""

    def __init__(
        self,
        provider_name: str,
        message: str,
        *,
        status_code: int | None = None,
    ) -> None:
        super().__init__(
            provider_name,
            message,
            error_code="auth_error",
            retryable=False,
            status_code=status_code,
        )


class ProviderRateLimitError(ProviderError):
    """Raised when a provider throttles requests (HTTP 429)."""

    def __init__(
        self,
        provider_name: str,
        message: str,
        *,
        status_code: int | None = 429,
    ) -> None:
        super().__init__(
            provider_name,
            message,
            error_code="rate_limit",
            retryable=True,
            status_code=status_code,
        )


class ProviderConnectionError(ProviderError):
    """Raised when network connectivity to a provider endpoint fails."""

    def __init__(
        self,
        provider_name: str,
        message: str,
        *,
        status_code: int | None = None,
    ) -> None:
        super().__init__(
            provider_name,
            message,
            error_code="connection_error",
            retryable=True,
            status_code=status_code,
        )


class ProviderTimeoutError(ProviderError):
    """Raised when a provider call exceeds its configured timeout."""

    def __init__(self, provider_name: str, message: str) -> None:
        super().__init__(
            provider_name,
            message,
            error_code="timeout",
            retryable=True,
            status_code=None,
        )


class ProviderCancelledError(ProviderError):
    """Raised when a provider call is explicitly cancelled before completion."""

    def __init__(self, provider_name: str, message: str) -> None:
        super().__init__(
            provider_name,
            message,
            error_code="cancelled",
            retryable=False,
            status_code=None,
        )


class ProviderResponseError(ProviderError):
    """Raised when a provider returns malformed, unvalidated, or mismatched output."""

    def __init__(
        self,
        provider_name: str,
        message: str,
        *,
        status_code: int | None = None,
    ) -> None:
        super().__init__(
            provider_name,
            message,
            error_code="invalid_response",
            retryable=False,
            status_code=status_code,
        )


class PersistenceError(AutoFoundryError):
    """Raised when the persistence backend encounters an integrity or I/O failure."""


class WorkspaceError(AutoFoundryError):
    """Raised when isolated Git worktree validation, creation, or removal fails."""
