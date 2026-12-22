"""Official OpenAI Responses API adapter (Milestone 1-A).

Uses the documented OpenAI Responses API (``POST /v1/responses``) and Models
endpoint (``GET /v1/models/{model}``) over HTTPS with ``Authorization: Bearer``
API-key authentication (no OAuth extraction, subscription pooling, or scraping).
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
from autofoundry.security import redact_text

_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Public aliases matching GeminiProvider conventions.
OpenAIHttpRequest = HttpRequest
OpenAIHttpResponse = HttpResponse
OpenAITransport = HttpTransport


def _extract_error_message(body: bytes, status_code: int, *, secret: str | None = None) -> str:
    """Extract a concise, redacted message from an OpenAI error JSON payload."""
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                return redact_secret_literal(err["message"], secret)
    except (ValueError, UnicodeDecodeError):
        pass
    return f"HTTP {status_code} from OpenAI API."


def _parse_usage(provider_name: str, payload: dict[str, Any]) -> TokenUsage | None:
    """Parse Responses API ``usage`` strictly; return ``None`` if absent, error if malformed."""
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


def _extract_output_text(provider_name: str, payload: dict[str, Any], status_code: int) -> str:
    """Extract ``output_text`` from an OpenAI Responses API payload with strict checks."""
    resp_status = payload.get("status")
    if resp_status is not None and resp_status != "completed":
        detail = ""
        if resp_status == "incomplete":
            inc_details = payload.get("incomplete_details")
            if isinstance(inc_details, dict) and isinstance(inc_details.get("reason"), str):
                detail = f" (reason: {redact_text(inc_details['reason'])})"
        raise ProviderResponseError(
            provider_name,
            f"OpenAI response status was '{redact_text(str(resp_status))}'{detail}, "
            "expected 'completed'.",
            status_code=status_code,
        )

    output = payload.get("output")
    if not isinstance(output, list) or not output:
        raise ProviderResponseError(
            provider_name,
            "OpenAI response contained no output items.",
            status_code=status_code,
        )

    for item in output:
        if not isinstance(item, dict):
            raise ProviderResponseError(
                provider_name,
                "OpenAI response output item must be a JSON object.",
                status_code=status_code,
            )
        if item.get("type") != "message":
            continue
        item_role = item.get("role")
        if item_role is not None and item_role != "assistant":
            continue
        content = item.get("content")
        if not isinstance(content, list) or not content:
            raise ProviderResponseError(
                provider_name,
                "OpenAI message output content must be a non-empty list.",
                status_code=status_code,
            )
        for part in content:
            if not isinstance(part, dict):
                raise ProviderResponseError(
                    provider_name,
                    "OpenAI message content part must be a JSON object.",
                    status_code=status_code,
                )
            if part.get("type") == "refusal":
                refusal_text = part.get("refusal")
                msg = (
                    f"OpenAI model refused the request: {redact_text(refusal_text)}"
                    if isinstance(refusal_text, str) and refusal_text.strip()
                    else "OpenAI model refused the request."
                )
                raise ProviderResponseError(provider_name, msg, status_code=status_code)
            if part.get("type") == "output_text":
                text = part.get("text")
                if not isinstance(text, str):
                    raise ProviderResponseError(
                        provider_name,
                        "OpenAI output_text part did not contain a text string.",
                        status_code=status_code,
                    )
                return text

    raise ProviderResponseError(
        provider_name,
        "OpenAI response did not include a message output_text part.",
        status_code=status_code,
    )


class OpenAIProvider:
    """ProviderAdapter, CancellableProviderAdapter & ProviderDiagnostics for OpenAI."""

    def __init__(
        self,
        *,
        api_key: SecretStr | None = None,
        model_name: str = "gpt-4.1",
        provider_name: str = "openai",
        base_url: str = _DEFAULT_BASE_URL,
        timeout_seconds: float = 30.0,
        transport: OpenAITransport | None = None,
        connection_factory: ConnectionFactory | None = None,
    ) -> None:
        self._name = provider_name
        self._model_name = model_name.strip()
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._connection_factory = connection_factory
        self._custom_transport = transport

    def __repr__(self) -> str:
        has_key = bool(self._api_key and self._api_key.get_secret_value().strip())
        return (
            f"OpenAIProvider(name={self._name!r}, model_name={self._model_name!r}, "
            f"has_api_key={has_key})"
        )

    @property
    def name(self) -> str:
        """Return the adapter identifier."""
        return self._name

    @property
    def model_name(self) -> str:
        """Return the configured OpenAI model identifier."""
        return self._model_name

    def _validate_config(self) -> tuple[str | None, str | None]:
        """Validate non-network configuration and return ``(api_key, error_message)``."""
        if not self._model_name or not _MODEL_NAME_RE.match(self._model_name):
            return None, f"Invalid OpenAI model name '{redact_text(self._model_name)}'."
        if not self._base_url.startswith("https://"):
            return None, "OpenAI API base_url must use https://."
        if self._api_key is None:
            return None, "Missing OPENAI_API_KEY credential."
        secret = self._api_key.get_secret_value().strip()
        if not secret:
            return None, "OPENAI_API_KEY credential is empty."
        return secret, None

    def _secret_value(self) -> str | None:
        if self._api_key is None:
            return None
        stripped = self._api_key.get_secret_value().strip()
        return stripped or None

    def _send(
        self,
        req: OpenAIHttpRequest,
        *,
        cancel_token: CancellationToken | None = None,
    ) -> OpenAIHttpResponse:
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
                raise ProviderCancelledError(self._name, "OpenAI request cancelled.")
            return self._custom_transport(req)
        except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
            raise
        except TimeoutError as exc:
            raise ProviderTimeoutError(
                self._name,
                f"OpenAI request timed out after {req.timeout_seconds}s: "
                f"{redact_secret_literal(str(exc), secret)}",
            ) from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, TimeoutError):
                raise ProviderTimeoutError(
                    self._name,
                    f"OpenAI request timed out after {req.timeout_seconds}s.",
                ) from exc
            raise ProviderConnectionError(
                self._name,
                f"Failed to connect to OpenAI API: {redact_secret_literal(str(reason), secret)}",
            ) from exc
        except ProviderError:
            raise
        except OSError as exc:
            raise ProviderConnectionError(
                self._name,
                f"Network error contacting OpenAI API: {redact_secret_literal(str(exc), secret)}",
            ) from exc

    def _map_http_error(self, resp: OpenAIHttpResponse) -> ProviderError:
        message = _extract_error_message(resp.body, resp.status_code, secret=self._secret_value())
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
                message=config_err or "Invalid OpenAI configuration.",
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
                    "to probe the official OpenAI models endpoint)."
                ),
            )

        req = OpenAIHttpRequest(
            method="GET",
            url=f"{self._base_url}/models/{self._model_name}",
            headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"},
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
                message="OpenAI models endpoint returned invalid JSON.",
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
                message="OpenAI models endpoint response omitted expected 'id' field.",
                latency_ms=latency_ms,
            )

        return ProviderConnectivityReport(
            provider_name=self._name,
            model_name=self._model_name,
            config_valid=True,
            live_checked=True,
            live_connected=True,
            status="ok",
            message="Live OpenAI API connectivity and authentication verified.",
            latency_ms=latency_ms,
        )

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        """Execute a structured request against OpenAI ``POST /v1/responses``."""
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
        """Internal OpenAI execution shared by ``execute`` and ``execute_cancellable``."""
        secret, config_err = self._validate_config()
        if config_err is not None or secret is None:
            raise ProviderAuthenticationError(
                self._name,
                config_err or "Invalid OpenAI configuration.",
            )

        body_dict: dict[str, Any] = {
            "model": self._model_name,
            "input": request.prompt,
            "max_output_tokens": request.max_output_tokens,
            "text": {
                "format": {
                    "type": "json_object",
                }
            },
        }
        if request.system_instruction:
            body_dict["instructions"] = request.system_instruction

        timeout = (
            request.timeout_seconds
            if request.timeout_seconds is not None
            else self._timeout_seconds
        )
        req = OpenAIHttpRequest(
            method="POST",
            url=f"{self._base_url}/responses",
            headers={
                "Authorization": f"Bearer {secret}",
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
                f"OpenAI returned invalid JSON payload: {redact_text(str(exc))}",
                status_code=resp.status_code,
            ) from exc

        if not isinstance(payload, dict):
            raise ProviderResponseError(
                self._name,
                "OpenAI response root must be a JSON object.",
                status_code=resp.status_code,
            )

        usage = _parse_usage(self._name, payload)
        output_text = _extract_output_text(self._name, payload, resp.status_code)

        try:
            result_data = json.loads(output_text)
            agent_result = AgentResult.model_validate(result_data)
        except ValidationError as exc:
            raise ProviderResponseError(
                self._name,
                f"OpenAI output failed AgentResult schema validation: "
                f"{redact_text(format_validation_error(exc))}",
                status_code=resp.status_code,
            ) from exc
        except ValueError as exc:
            raise ProviderResponseError(
                self._name,
                f"OpenAI output failed AgentResult schema validation: {redact_text(str(exc))}",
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
