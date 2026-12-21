"""Offline unit tests for the Milestone 1-A GeminiProvider adapter."""

from __future__ import annotations

import asyncio
import io
import json
import urllib.error
import urllib.request
from email.message import Message
from typing import Any

import pytest
from pydantic import SecretStr

from autofoundry.errors import (
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
)
from autofoundry.models import (
    AgentResult,
    AgentRole,
    ProviderRequest,
    ResultStatus,
    WorkflowState,
)
from autofoundry.providers import (
    GeminiHttpRequest,
    GeminiHttpResponse,
    GeminiProvider,
    ProviderAdapter,
    ProviderDiagnostics,
)
from autofoundry.providers.gemini import (
    _default_transport,
    _origin,
    _SameOriginHTTPSRedirectHandler,
)

pytestmark = pytest.mark.unit

TEST_SECRET_PLACEHOLDER = "placeholder-unit-test-credential-value"  # noqa: S105


def _make_request() -> ProviderRequest:
    return ProviderRequest(
        request_id="req-gem-001",
        task_id="task-gem-1",
        role=AgentRole.ARCHITECT,
        prompt="Produce structured planning JSON.",
        system_instruction="Return strictly valid JSON.",
        max_output_tokens=512,
        timeout_seconds=12.0,
    )


def _ok_body(
    result: AgentResult,
    *,
    usage_metadata: Any = "DEFAULT",
    response_id: str | None = "resp-123",
) -> bytes:
    payload: dict[str, Any] = {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": result.model_dump_json()}],
                }
            }
        ]
    }
    if response_id is not None:
        payload["responseId"] = response_id
    if usage_metadata == "DEFAULT":
        payload["usageMetadata"] = {"promptTokenCount": 40, "candidatesTokenCount": 15}
    elif usage_metadata is not None:
        payload["usageMetadata"] = usage_metadata
    return json.dumps(payload).encode("utf-8")


def test_gemini_provider_protocols_and_safe_repr() -> None:
    provider = GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER))
    assert isinstance(provider, ProviderAdapter)
    assert isinstance(provider, ProviderDiagnostics)
    assert provider.name == "gemini"
    assert provider.model_name == "gemini-2.5-flash"
    assert TEST_SECRET_PLACEHOLDER not in repr(provider)
    assert TEST_SECRET_PLACEHOLDER not in str(provider)


def test_check_connectivity_separates_config_validation_from_live_probe() -> None:
    called = False

    def fail_if_called(req: GeminiHttpRequest) -> GeminiHttpResponse:
        nonlocal called
        called = True
        raise AssertionError("Transport must not be called when live=False")

    missing_key = GeminiProvider(api_key=None, transport=fail_if_called)
    report_missing = missing_key.check_connectivity(live=False)
    assert report_missing.config_valid is False
    assert report_missing.live_checked is False
    assert report_missing.live_connected is None
    assert report_missing.status == "config_invalid"

    blank_key = GeminiProvider(api_key=SecretStr("   "), transport=fail_if_called)
    assert blank_key.check_connectivity(live=False).status == "config_invalid"

    bad_model = GeminiProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        model_name="../escape",
        transport=fail_if_called,
    )
    assert bad_model.check_connectivity(live=False).status == "config_invalid"

    insecure_url = GeminiProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        base_url="http://example.invalid/v1beta",
        transport=fail_if_called,
    )
    assert insecure_url.check_connectivity(live=False).status == "config_invalid"

    valid_cfg = GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=fail_if_called)
    report_cfg = valid_cfg.check_connectivity(live=False)
    assert report_cfg.config_valid is True
    assert report_cfg.live_checked is False
    assert report_cfg.live_connected is None
    assert report_cfg.status == "config_only"
    assert TEST_SECRET_PLACEHOLDER not in report_cfg.model_dump_json()
    assert not called


def test_check_connectivity_live_uses_readonly_get_with_header_auth() -> None:
    seen: list[GeminiHttpRequest] = []

    def ok_transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        seen.append(req)
        return GeminiHttpResponse(
            status_code=200,
            body=json.dumps({"name": "models/gemini-2.5-flash"}).encode("utf-8"),
        )

    provider = GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=ok_transport)
    report = provider.check_connectivity(live=True, timeout_seconds=5.0)

    assert report.config_valid is True
    assert report.live_checked is True
    assert report.live_connected is True
    assert report.status == "ok"
    assert report.latency_ms is not None
    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert seen[0].body is None
    assert "key=" not in seen[0].url
    assert seen[0].headers["x-goog-api-key"] == TEST_SECRET_PLACEHOLDER
    assert TEST_SECRET_PLACEHOLDER not in report.model_dump_json()


@pytest.mark.parametrize(
    ("status_code", "expected_status"),
    [
        (401, "auth_failed"),
        (403, "auth_failed"),
        (503, "connection_failed"),
    ],
)
def test_check_connectivity_live_error_statuses(
    status_code: int,
    expected_status: str,
) -> None:
    def err_transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        msg = f"Failure referencing api_key={TEST_SECRET_PLACEHOLDER}"
        return GeminiHttpResponse(
            status_code=status_code,
            body=json.dumps({"error": {"message": msg}}).encode("utf-8"),
        )

    provider = GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=err_transport)
    report = provider.check_connectivity(live=True)
    assert report.live_checked is True
    assert report.live_connected is False
    assert report.status == expected_status
    assert TEST_SECRET_PLACEHOLDER not in report.message


def test_check_connectivity_live_timeout_and_connection_error() -> None:
    def timeout_transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        raise TimeoutError("timed out")

    def conn_transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        raise urllib.error.URLError("dns lookup failed")

    rep_t = GeminiProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        transport=timeout_transport,
    ).check_connectivity(live=True)
    assert rep_t.status == "timeout"
    assert rep_t.live_connected is False

    rep_c = GeminiProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        transport=conn_transport,
    ).check_connectivity(live=True)
    assert rep_c.status == "connection_failed"
    assert rep_c.live_connected is False


def test_execute_success_parses_result_and_usage_with_header_auth() -> None:
    seen: list[GeminiHttpRequest] = []
    expected_result = AgentResult(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="Plan complete",
        recommended_next_state=WorkflowState.IMPLEMENTING,
    )

    def ok_transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        seen.append(req)
        return GeminiHttpResponse(status_code=200, body=_ok_body(expected_result))

    provider = GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=ok_transport)
    response = provider.execute(_make_request())

    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert seen[0].url.endswith("/models/gemini-2.5-flash:generateContent")
    assert "key=" not in seen[0].url
    assert seen[0].headers["x-goog-api-key"] == TEST_SECRET_PLACEHOLDER
    assert response.request_id == "req-gem-001"
    assert response.provider_name == "gemini"
    assert response.model_name == "gemini-2.5-flash"
    assert response.agent_result == expected_result
    assert response.raw_response_id == "resp-123"
    assert response.usage is not None
    assert response.usage.input_tokens == 40
    assert response.usage.output_tokens == 15


def test_execute_missing_usage_metadata_returns_none() -> None:
    result = AgentResult(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="No usage returned",
        recommended_next_state=WorkflowState.IMPLEMENTING,
    )

    def transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        return GeminiHttpResponse(
            status_code=200,
            body=_ok_body(result, usage_metadata=None),
        )

    provider = GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=transport)
    response = provider.execute(_make_request())
    assert response.usage is None


@pytest.mark.parametrize(
    "bad_usage",
    [
        "not-an-object",
        {"promptTokenCount": -1, "candidatesTokenCount": 5},
        {"promptTokenCount": True, "candidatesTokenCount": 5},
        {"promptTokenCount": "10", "candidatesTokenCount": 5},
        {"promptTokenCount": 10},
    ],
)
def test_execute_malformed_usage_metadata_raises_response_error(bad_usage: Any) -> None:
    result = AgentResult(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="Bad usage payload",
    )

    def transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        return GeminiHttpResponse(
            status_code=200,
            body=_ok_body(result, usage_metadata=bad_usage),
        )

    provider = GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=transport)
    with pytest.raises(ProviderResponseError):
        provider.execute(_make_request())


@pytest.mark.parametrize(
    ("status_code", "expected_exc", "expected_retryable"),
    [
        (401, ProviderAuthenticationError, False),
        (403, ProviderAuthenticationError, False),
        (429, ProviderRateLimitError, True),
        (503, ProviderConnectionError, True),
        (400, ProviderResponseError, False),
    ],
)
def test_execute_http_error_mapping_and_retryability(
    status_code: int,
    expected_exc: type[Exception],
    expected_retryable: bool,
) -> None:
    def err_transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        return GeminiHttpResponse(
            status_code=status_code,
            body=json.dumps(
                {"error": {"message": f"Denied api_key={TEST_SECRET_PLACEHOLDER}"}}
            ).encode("utf-8"),
        )

    provider = GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=err_transport)
    with pytest.raises(expected_exc) as exc_info:
        provider.execute(_make_request())
    assert getattr(exc_info.value, "retryable", None) is expected_retryable
    assert TEST_SECRET_PLACEHOLDER not in str(exc_info.value)


def test_execute_timeout_connection_and_cancellation_semantics() -> None:
    def timeout_t(req: GeminiHttpRequest) -> GeminiHttpResponse:
        raise TimeoutError("deadline exceeded")

    def conn_t(req: GeminiHttpRequest) -> GeminiHttpResponse:
        raise urllib.error.URLError("connection refused")

    def cancel_t(req: GeminiHttpRequest) -> GeminiHttpResponse:
        raise asyncio.CancelledError()

    with pytest.raises(ProviderTimeoutError) as t_exc:
        GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=timeout_t).execute(
            _make_request()
        )
    assert t_exc.value.retryable is True

    with pytest.raises(ProviderConnectionError) as c_exc:
        GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=conn_t).execute(
            _make_request()
        )
    assert c_exc.value.retryable is True

    with pytest.raises(asyncio.CancelledError):
        GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=cancel_t).execute(
            _make_request()
        )


@pytest.mark.parametrize(
    "redirect_target",
    [
        "https://evil.example/capture",
        "http://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash",
        "https://generativelanguage.googleapis.com:8443/v1beta/models/gemini-2.5-flash",
    ],
)
def test_default_transport_blocks_disallowed_redirects_without_forwarding_key(
    monkeypatch: pytest.MonkeyPatch,
    redirect_target: str,
) -> None:
    observed_requests: list[tuple[str, dict[str, str]]] = []
    real_build_opener = urllib.request.build_opener

    class FakeRedirectHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> Any:
            observed_requests.append((req.full_url, dict(req.header_items())))
            hdrs = Message()
            hdrs["Location"] = redirect_target
            return self.parent.error(
                "http",
                req,
                io.BytesIO(b""),
                302,
                "Found",
                hdrs,
            )

    class FakeHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req: urllib.request.Request) -> Any:
            observed_requests.append((req.full_url, dict(req.header_items())))
            raise AssertionError("HTTP downgrade target must never be contacted")

    def fake_build_opener(*handlers: Any) -> urllib.request.OpenerDirector:
        return real_build_opener(FakeRedirectHTTPSHandler(), FakeHTTPHandler(), *handlers)

    monkeypatch.setattr(urllib.request, "build_opener", fake_build_opener)

    gem_req = GeminiHttpRequest(
        method="GET",
        url="https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash",
        headers={"x-goog-api-key": TEST_SECRET_PLACEHOLDER, "Accept": "application/json"},
        body=None,
        timeout_seconds=5.0,
    )
    with pytest.raises(ProviderResponseError, match="Blocked redirect") as exc_info:
        _default_transport(gem_req)

    assert exc_info.value.retryable is False
    assert TEST_SECRET_PLACEHOLDER not in str(exc_info.value)
    assert len(observed_requests) == 1
    assert observed_requests[0][0].startswith("https://generativelanguage.googleapis.com/")


def test_same_origin_https_redirect_is_allowed() -> None:
    origin_url = "https://generativelanguage.googleapis.com/v1beta/models/a"
    target_url = "https://generativelanguage.googleapis.com/v1beta/models/b"
    handler = _SameOriginHTTPSRedirectHandler(_origin(origin_url), "gemini")
    req = urllib.request.Request(
        origin_url,
        headers={"x-goog-api-key": TEST_SECRET_PLACEHOLDER},
        method="GET",
    )
    redirected = handler.redirect_request(req, io.BytesIO(b""), 302, "Found", Message(), target_url)
    assert redirected is not None
    assert redirected.full_url == target_url


@pytest.mark.parametrize(
    "raw_body",
    [
        b"{not-valid-json",
        json.dumps([]).encode("utf-8"),
        json.dumps("hello").encode("utf-8"),
        json.dumps({"candidates": "bad"}).encode("utf-8"),
        json.dumps({"candidates": []}).encode("utf-8"),
        json.dumps({"candidates": [None]}).encode("utf-8"),
        json.dumps({"candidates": ["not-a-dict"]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": None}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": "not-a-dict"}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": []}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": {"parts": None}}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": {"parts": "bad"}}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": {"parts": []}}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": {"parts": [None]}}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": {"parts": ["not-a-dict"]}}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": {"parts": [123]}}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": {"parts": [{}]}}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": {"parts": [{"text": 123}]}}]}).encode("utf-8"),
        json.dumps({"candidates": [{"content": {"parts": [{"text": None}]}}]}).encode("utf-8"),
    ],
)
def test_execute_malformed_nested_response_shapes_raise_provider_response_error(
    raw_body: bytes,
) -> None:
    def bad_transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        return GeminiHttpResponse(status_code=200, body=raw_body)

    provider = GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=bad_transport)
    with pytest.raises(ProviderResponseError) as exc_info:
        provider.execute(_make_request())
    assert exc_info.value.retryable is False
