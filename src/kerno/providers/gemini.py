"""Official Google Gemini Developer REST API adapter (Milestone 1-A).

Uses the documented Gemini API endpoint over HTTPS with ``x-goog-api-key`` header
authentication (never query-string keys, never Antigravity/browser/OAuth scraping).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.error
from typing import Any

from pydantic import SecretStr, ValidationError

from kerno.errors import (
    ProviderAuthenticationError,
    ProviderCancelledError,
    ProviderConnectionError,
    ProviderError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
)
from kerno.models import (
    AgentResult,
    AgentRole,
    ProviderConnectivityReport,
    ProviderRequest,
    ProviderResponse,
    ResultStatus,
    TokenUsage,
    WorkflowState,
    format_validation_error,
)
from kerno.providers._http import (
    ConnectionFactory,
    DisallowedRedirectError,
    HttpRequest,
    HttpResponse,
    HttpTransport,
    default_https_transport,
    origin,
    redact_secret_literal,
)
from kerno.providers.base import CancellationToken
from kerno.security import redact_text

_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Flat inline JSON Schema for Gemini v1beta generationConfig.responseJsonSchema.
# Omits $defs/$ref/default/title/minLength for broad endpoint/model compatibility;
# strict Pydantic validation still runs on every response without coercion.
_AGENT_RESULT_RESPONSE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "role": {"type": "string", "enum": [role.value for role in AgentRole]},
        "status": {"type": "string", "enum": [status.value for status in ResultStatus]},
        "summary": {"type": "string"},
        "artifacts": {"type": "array", "items": {"type": "string"}},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {
                        "type": "string",
                        "enum": ["low", "medium", "high", "critical"],
                    },
                    "location": {"type": "string"},
                    "message": {"type": "string"},
                    "evidence": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
                "required": ["severity", "location", "message"],
                "additionalProperties": False,
            },
        },
        "proposed_patch": {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "format": {"type": "string", "enum": ["unified_diff"]},
                        "unified_diff": {"type": "string"},
                        "sha256": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    },
                    "required": ["unified_diff"],
                    "additionalProperties": False,
                },
                {"type": "null"},
            ]
        },
        "recommended_next_state": {
            "anyOf": [
                {"type": "string", "enum": [state.value for state in WorkflowState]},
                {"type": "null"},
            ]
        },
        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "metadata": {"type": "object", "additionalProperties": True},
    },
    "required": ["role", "status", "summary", "artifacts", "findings"],
    "additionalProperties": False,
}

# Backward-compatible module aliases.
GeminiHttpRequest = HttpRequest
GeminiHttpResponse = HttpResponse
GeminiTransport = HttpTransport
_DisallowedRedirectError = DisallowedRedirectError
_origin = origin


def _default_transport(
    req: GeminiHttpRequest,
    *,
    provider_name: str = "gemini",
    cancel_token: CancellationToken | None = None,
    connection_factory: ConnectionFactory | None = None,
) -> GeminiHttpResponse:
    """Delegate to the shared abortable HTTPS transport."""
    return default_https_transport(
        req,
        provider_name=provider_name,
        cancel_token=cancel_token,
        connection_factory=connection_factory,
    )


def _extract_error_message(body: bytes, status_code: int, *, secret: str | None = None) -> str:
    """Extract a concise, redacted message from a Gemini error JSON payload."""
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                return redact_secret_literal(err["message"], secret)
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
        model_name: str = _DEFAULT_GEMINI_MODEL,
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
        secret = self._api_key.get_secret_value().strip() if self._api_key is not None else None
        message = _extract_error_message(resp.body, resp.status_code, secret=secret or None)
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
                "responseJsonSchema": _AGENT_RESULT_RESPONSE_JSON_SCHEMA,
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
        except ValidationError as exc:
            raise ProviderResponseError(
                self._name,
                f"Gemini output failed AgentResult schema validation: "
                f"{redact_text(format_validation_error(exc))}",
                status_code=resp.status_code,
            ) from exc
        except ValueError as exc:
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
