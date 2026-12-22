"""Official Anthropic Messages API adapter (Milestone 1-A).

Uses the documented Anthropic Messages API (``POST /v1/messages``) and Models
endpoint (``GET /v1/models/{model}``) over HTTPS with ``x-api-key`` and
``anthropic-version`` header authentication (no consumer OAuth extraction,
subscription pooling, or scraping).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.error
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
    format_validation_error,
)
from autofoundry.providers._http import (
    ConnectionFactory,
    HttpRequest,
    HttpResponse,
    HttpTransport,
    default_https_transport,
    redact_secret_literal,
)
from autofoundry.providers.base import CancellationToken

_DEFAULT_BASE_URL = "https://api.anthropic.com/v1"
_DEFAULT_API_VERSION = "2023-06-01"
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_API_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Public aliases matching GeminiProvider and OpenAIProvider conventions.
AnthropicHttpRequest = HttpRequest
AnthropicHttpResponse = HttpResponse
AnthropicTransport = HttpTransport


def _extract_error_message(body: bytes, status_code: int, *, secret: str | None = None) -> str:
    """Extract a concise, redacted message from an Anthropic error JSON payload."""
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                return redact_secret_literal(err["message"], secret)
    except (ValueError, UnicodeDecodeError):
        pass
    return f"HTTP {status_code} from Anthropic API."


def _parse_usage(provider_name: str, payload: dict[str, Any]) -> TokenUsage | None:
    """Parse Messages API ``usage`` strictly; return ``None`` if absent, error if malformed."""
    if "usage" not in payload or payload["usage"] is None:
        return None
    raw_usage = payload["usage"]
    if not isinstance(raw_usage, dict):
        raise ProviderResponseError(
            provider_name,
            "Malformed usage: expected JSON object.",
        )

    def _read_non_neg_int(key: str) -> int:
        val = raw_usage.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            raise ProviderResponseError(
                provider_name,
                f"Malformed usage.{key}: expected non-negative integer.",
            )
        return val

    if "input_tokens" not in raw_usage or "output_tokens" not in raw_usage:
        raise ProviderResponseError(
            provider_name,
            "Incomplete usage: input_tokens and output_tokens are required.",
        )

    return TokenUsage(
        input_tokens=_read_non_neg_int("input_tokens"),
        output_tokens=_read_non_neg_int("output_tokens"),
    )


def _extract_text(
    provider_name: str,
    payload: dict[str, Any],
    status_code: int,
    *,
    secret: str | None = None,
) -> str:
    """Extract text from an Anthropic Messages API payload with strict validation."""
    role = payload.get("role")
    if role is not None and role != "assistant":
        raise ProviderResponseError(
            provider_name,
            f"Anthropic message role was '{redact_secret_literal(str(role), secret)}', "
            "expected 'assistant'.",
            status_code=status_code,
        )

    stop_reason = payload.get("stop_reason")
    if stop_reason == "refusal":
        details = payload.get("stop_details")
        reason_detail = ""
        if isinstance(details, dict):
            raw_explanation = details.get("explanation")
            raw_category = details.get("category")
            if isinstance(raw_explanation, str) and raw_explanation.strip():
                reason_detail = f": {redact_secret_literal(raw_explanation, secret)}"
            elif isinstance(raw_category, str) and raw_category.strip():
                reason_detail = f": {redact_secret_literal(raw_category, secret)}"
        raise ProviderResponseError(
            provider_name,
            f"Anthropic model refused the request{reason_detail}",
            status_code=status_code,
        )
    if stop_reason is not None and stop_reason != "end_turn":
        raise ProviderResponseError(
            provider_name,
            f"Anthropic stop_reason was '{redact_secret_literal(str(stop_reason), secret)}', "
            "expected 'end_turn'.",
            status_code=status_code,
        )

    content = payload.get("content")
    if not isinstance(content, list) or not content:
        raise ProviderResponseError(
            provider_name,
            "Anthropic response content must be a non-empty list.",
            status_code=status_code,
        )

    for block in content:
        if not isinstance(block, dict):
            raise ProviderResponseError(
                provider_name,
                "Anthropic content block must be a JSON object.",
                status_code=status_code,
            )
        if block.get("type") == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise ProviderResponseError(
                    provider_name,
                    "Anthropic text content block did not contain a text string.",
                    status_code=status_code,
                )
            return text

    raise ProviderResponseError(
        provider_name,
        "Anthropic response did not include a text content block.",
        status_code=status_code,
    )


class AnthropicProvider:
    """ProviderAdapter, CancellableProviderAdapter & ProviderDiagnostics for Anthropic."""

    def __init__(
        self,
        *,
        api_key: SecretStr | None = None,
        model_name: str = "claude-sonnet-4-20250514",
        provider_name: str = "anthropic",
        base_url: str = _DEFAULT_BASE_URL,
        api_version: str = _DEFAULT_API_VERSION,
        timeout_seconds: float = 30.0,
        transport: AnthropicTransport | None = None,
        connection_factory: ConnectionFactory | None = None,
    ) -> None:
        self._name = provider_name
        self._model_name = model_name.strip()
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._api_version = api_version.strip()
        self._timeout_seconds = timeout_seconds
        self._connection_factory = connection_factory
        self._custom_transport = transport

    def __repr__(self) -> str:
        has_key = bool(self._api_key and self._api_key.get_secret_value().strip())
        return (
            f"AnthropicProvider(name={self._name!r}, model_name={self._model_name!r}, "
            f"api_version={self._api_version!r}, has_api_key={has_key})"
        )

    @property
    def name(self) -> str:
        """Return the adapter identifier."""
        return self._name

    @property
    def model_name(self) -> str:
        """Return the configured Anthropic model identifier."""
        return self._model_name

    def _secret_value(self) -> str | None:
        if self._api_key is None:
            return None
        stripped = self._api_key.get_secret_value().strip()
        return stripped or None

    def _validate_config(self) -> tuple[str | None, str | None]:
        """Validate non-network configuration and return ``(api_key, error_message)``."""
        secret = self._secret_value()
        if not self._model_name or not _MODEL_NAME_RE.match(self._model_name):
            return (
                None,
                f"Invalid Anthropic model name "
                f"'{redact_secret_literal(self._model_name, secret)}'.",
            )
        if not _API_VERSION_RE.match(self._api_version):
            return (
                None,
                f"Invalid Anthropic api_version "
                f"'{redact_secret_literal(self._api_version, secret)}'.",
            )
        if not self._base_url.startswith("https://"):
            return None, "Anthropic API base_url must use https://."
        if secret is None:
            if self._api_key is None:
                return None, "Missing ANTHROPIC_API_KEY credential."
            return None, "ANTHROPIC_API_KEY credential is empty."
        if "\r" in secret or "\n" in secret:
            return None, "ANTHROPIC_API_KEY credential contains invalid control characters."
        return secret, None

    def _auth_headers(self, secret: str, *, include_content_type: bool) -> dict[str, str]:
        headers = {
            "x-api-key": secret,
            "anthropic-version": self._api_version,
            "Accept": "application/json",
        }
        if include_content_type:
            headers["Content-Type"] = "application/json"
        return headers

    def _send(
        self,
        req: AnthropicHttpRequest,
        *,
        cancel_token: CancellationToken | None = None,
    ) -> AnthropicHttpResponse:
        secret = self._secret_value()
        try:
            if self._custom_transport is None:
                return default_https_transport(
                    req,
                    provider_name=self._name,
                    cancel_token=cancel_token,
                    connection_factory=self._connection_factory,
                )
            if cancel_token is not None and cancel_token.is_cancelled:
                raise ProviderCancelledError(self._name, "Anthropic request cancelled.")
            return self._custom_transport(req)
        except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
            raise
        except TimeoutError as exc:
            raise ProviderTimeoutError(
                self._name,
                f"Anthropic request timed out after {req.timeout_seconds}s: "
                f"{redact_secret_literal(str(exc), secret)}",
            ) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, TimeoutError):
                raise ProviderTimeoutError(
                    self._name,
                    f"Anthropic request timed out after {req.timeout_seconds}s.",
                ) from exc
            raise ProviderConnectionError(
                self._name,
                f"Failed to connect to Anthropic API: {redact_secret_literal(str(reason), secret)}",
            ) from exc
        except ProviderError:
            raise
        except OSError as exc:
            raise ProviderConnectionError(
                self._name,
                f"Network error contacting Anthropic API: "
                f"{redact_secret_literal(str(exc), secret)}",
            ) from exc

    def _map_http_error(self, resp: AnthropicHttpResponse) -> ProviderError:
        message = _extract_error_message(resp.body, resp.status_code, secret=self._secret_value())
        code = resp.status_code
        if code in {401, 403}:
            return ProviderAuthenticationError(self._name, message, status_code=code)
        if code == 429:
            return ProviderRateLimitError(self._name, message, status_code=code)
        if code == 529 or code >= 500:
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
                message=config_err or "Invalid Anthropic configuration.",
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
                    "to probe the official Anthropic models endpoint)."
                ),
            )

        req = AnthropicHttpRequest(
            method="GET",
            url=f"{self._base_url}/models/{self._model_name}",
            headers=self._auth_headers(secret, include_content_type=False),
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
                message="Anthropic models endpoint returned invalid JSON.",
                latency_ms=latency_ms,
            )

        if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
            return ProviderConnectivityReport(
                provider_name=self._name,
                model_name=self._model_name,
                config_valid=True,
                live_checked=True,
                live_connected=False,
                status="connection_failed",
                message="Anthropic models endpoint response omitted expected 'id' field.",
                latency_ms=latency_ms,
            )

        return ProviderConnectivityReport(
            provider_name=self._name,
            model_name=self._model_name,
            config_valid=True,
            live_checked=True,
            live_connected=True,
            status="ok",
            message="Live Anthropic API connectivity and authentication verified.",
            latency_ms=latency_ms,
        )

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        """Execute a structured request against Anthropic ``POST /v1/messages``."""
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
        """Internal Anthropic execution shared by ``execute`` and ``execute_cancellable``."""
        secret, config_err = self._validate_config()
        if config_err is not None or secret is None:
            raise ProviderAuthenticationError(
                self._name,
                config_err or "Invalid Anthropic configuration.",
            )

        body_dict: dict[str, Any] = {
            "model": self._model_name,
            "max_tokens": request.max_output_tokens,
            "messages": [{"role": "user", "content": request.prompt}],
        }
        if request.system_instruction:
            body_dict["system"] = request.system_instruction

        timeout = (
            request.timeout_seconds
            if request.timeout_seconds is not None
            else self._timeout_seconds
        )
        req = AnthropicHttpRequest(
            method="POST",
            url=f"{self._base_url}/messages",
            headers=self._auth_headers(secret, include_content_type=True),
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
                f"Anthropic returned invalid JSON payload: "
                f"{redact_secret_literal(str(exc), secret)}",
                status_code=resp.status_code,
            ) from exc

        if not isinstance(payload, dict):
            raise ProviderResponseError(
                self._name,
                "Anthropic response root must be a JSON object.",
                status_code=resp.status_code,
            )

        usage = _parse_usage(self._name, payload)
        text = _extract_text(self._name, payload, resp.status_code, secret=secret)

        try:
            result_data = json.loads(text)
            agent_result = AgentResult.model_validate(result_data)
        except ValidationError as exc:
            raise ProviderResponseError(
                self._name,
                f"Anthropic output failed AgentResult schema validation: "
                f"{redact_secret_literal(format_validation_error(exc), secret)}",
                status_code=resp.status_code,
            ) from exc
        except ValueError as exc:
            raise ProviderResponseError(
                self._name,
                f"Anthropic output failed AgentResult schema validation: "
                f"{redact_secret_literal(str(exc), secret)}",
                status_code=resp.status_code,
            ) from exc

        raw_response_id = payload.get("id")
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
