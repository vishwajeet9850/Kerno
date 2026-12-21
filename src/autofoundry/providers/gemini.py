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
import urllib.parse
import urllib.request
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
from autofoundry.security import redact_text

_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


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


class _SameOriginHTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Restrict redirects to the exact same HTTPS origin so API keys cannot leak."""

    def __init__(self, allowed_origin: tuple[str, str, int | None], provider_name: str) -> None:
        super().__init__()
        self._allowed_origin = allowed_origin
        self._provider_name = provider_name

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        target_origin = _origin(resolved)
        if target_origin[0] != "https" or target_origin != self._allowed_origin:
            raise _DisallowedRedirectError(
                self._provider_name,
                "Blocked redirect leaving the allowed HTTPS origin.",
                status_code=code,
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _default_transport(
    req: GeminiHttpRequest,
    *,
    provider_name: str = "gemini",
) -> GeminiHttpResponse:
    """Execute HTTPS requests using stdlib urllib with same-origin redirect restriction.

    Note: ``urllib.request`` is synchronous and blocking; Python-level
    ``asyncio.CancelledError`` does not abort an in-flight ``urlopen`` socket read.
    """
    allowed_origin = _origin(req.url)
    if allowed_origin[0] != "https":
        raise ProviderResponseError(provider_name, "Gemini API URL must use https://.")
    url_req = urllib.request.Request(  # noqa: S310 - HTTPS origin validated above
        req.url,
        data=req.body,
        headers=req.headers,
        method=req.method,
    )
    opener = urllib.request.build_opener(
        _SameOriginHTTPSRedirectHandler(allowed_origin, provider_name)
    )
    try:
        with opener.open(url_req, timeout=req.timeout_seconds) as resp:
            return GeminiHttpResponse(
                status_code=int(resp.status),
                body=resp.read(),
                headers=dict(resp.headers.items()),
            )
    except _DisallowedRedirectError:
        raise
    except urllib.error.HTTPError as exc:
        raw_body = exc.read() if exc.fp is not None else b""
        return GeminiHttpResponse(
            status_code=int(exc.code),
            body=raw_body,
            headers=dict(exc.headers.items()) if exc.headers else {},
        )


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
    ) -> None:
        self._name = provider_name
        self._model_name = model_name.strip()
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._transport: GeminiTransport = (
            transport
            if transport is not None
            else lambda req: _default_transport(req, provider_name=self._name)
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

    def _send(self, req: GeminiHttpRequest) -> GeminiHttpResponse:
        try:
            return self._transport(req)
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
        resp = self._send(req)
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
