"""Offline unit tests for the Milestone 1-A GeminiProvider adapter."""

from __future__ import annotations

import asyncio
import http.client
import http.server
import io
import json
import socket
import threading
import time
import urllib.error
from typing import Any

import pytest
from pydantic import SecretStr

from kerno.errors import (
    ProviderAuthenticationError,
    ProviderCancelledError,
    ProviderConnectionError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
)
from kerno.models import (
    AgentResult,
    AgentRole,
    ProviderRequest,
    ResultStatus,
    WorkflowState,
)
from kerno.providers import (
    CancellableProviderAdapter,
    CancellationToken,
    GeminiHttpRequest,
    GeminiHttpResponse,
    GeminiProvider,
    ProviderAdapter,
    ProviderDiagnostics,
)
from kerno.providers.gemini import _default_transport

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
    assert isinstance(provider, CancellableProviderAdapter)
    assert isinstance(provider, ProviderDiagnostics)
    assert provider.name == "gemini"
    assert provider.model_name == "gemini-3.5-flash-lite"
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
            body=json.dumps({"name": "models/gemini-3.5-flash-lite"}).encode("utf-8"),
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
    assert seen[0].url.endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert "key=" not in seen[0].url
    assert seen[0].headers["x-goog-api-key"] == TEST_SECRET_PLACEHOLDER
    assert seen[0].body is not None
    body_json = json.loads(seen[0].body.decode("utf-8"))
    gen_cfg = body_json["generationConfig"]
    assert gen_cfg["responseMimeType"] == "application/json"
    schema = gen_cfg["responseJsonSchema"]
    assert "$defs" not in schema
    assert "$ref" not in json.dumps(schema)
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"role", "status", "summary", "artifacts", "findings"}
    assert schema["properties"]["artifacts"] == {"type": "array", "items": {"type": "string"}}
    assert schema["properties"]["findings"]["type"] == "array"
    assert "proposed_patch" not in schema["required"]
    patch_schema = schema["properties"]["proposed_patch"]["anyOf"]
    assert patch_schema[0]["type"] == "object"
    assert patch_schema[0]["additionalProperties"] is False
    assert patch_schema[0]["required"] == ["unified_diff"]
    assert patch_schema[1] == {"type": "null"}
    assert schema["properties"]["role"]["enum"] == [r.value for r in AgentRole]
    assert schema["properties"]["status"]["enum"] == [s.value for s in ResultStatus]
    assert response.request_id == "req-gem-001"
    assert response.provider_name == "gemini"
    assert response.model_name == "gemini-3.5-flash-lite"
    assert response.agent_result == expected_result
    assert response.raw_response_id == "resp-123"
    assert response.usage is not None
    assert response.usage.input_tokens == 40
    assert response.usage.output_tokens == 15


@pytest.mark.parametrize("bad_artifacts", [None, "single-file.py", {"a": 1}, [123]])
def test_execute_rejects_malformed_artifacts_without_coercion(bad_artifacts: Any) -> None:
    malformed = {
        "role": "architect",
        "status": "success",
        "summary": "Plan with bad artifacts field",
        "artifacts": bad_artifacts,
        "findings": [],
    }
    raw_body = json.dumps(
        {
            "responseId": "resp-bad-art",
            "candidates": [{"content": {"parts": [{"text": json.dumps(malformed)}]}}],
        }
    ).encode("utf-8")

    provider = GeminiProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        transport=lambda req: GeminiHttpResponse(status_code=200, body=raw_body),
    )
    with pytest.raises(ProviderResponseError) as exc_info:
        provider.execute(_make_request())
    assert exc_info.value.retryable is False
    assert "artifacts" in str(exc_info.value)


def test_settings_gemini_model_default_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kerno.config import Settings

    monkeypatch.delenv("KERNO_GEMINI_MODEL", raising=False)
    assert Settings.from_env().gemini_model == "gemini-3.5-flash-lite"

    monkeypatch.setenv("KERNO_GEMINI_MODEL", "gemini-custom-test")
    assert Settings.from_env().gemini_model == "gemini-custom-test"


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
    redirect_target: str,
) -> None:
    observed: list[tuple[str, int, str, dict[str, str]]] = []

    class FakeResp:
        def __init__(self) -> None:
            self.status = 302

        def getheaders(self) -> list[tuple[str, str]]:
            return [("Location", redirect_target)]

        def read(self, amt: int = -1) -> bytes:
            return b""

    class FakeConn:
        sock = None

        def __init__(self, host: str, port: int, timeout: float) -> None:
            self._host = host
            self._port = port

        def request(
            self,
            method: str,
            url: str,
            body: bytes | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            observed.append((self._host, self._port, url, dict(headers or {})))

        def getresponse(self) -> FakeResp:
            return FakeResp()

        def close(self) -> None:
            pass

    gem_req = GeminiHttpRequest(
        method="GET",
        url="https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash",
        headers={"x-goog-api-key": TEST_SECRET_PLACEHOLDER, "Accept": "application/json"},
        body=None,
        timeout_seconds=5.0,
    )
    with pytest.raises(ProviderResponseError, match="Blocked redirect") as exc_info:
        _default_transport(gem_req, connection_factory=FakeConn)  # type: ignore[arg-type]

    assert exc_info.value.retryable is False
    assert TEST_SECRET_PLACEHOLDER not in str(exc_info.value)
    assert len(observed) == 1
    assert observed[0][0] == "generativelanguage.googleapis.com"
    assert observed[0][1] == 443


def test_same_origin_https_redirect_is_allowed() -> None:
    observed_paths: list[str] = []

    class FakeResp:
        def __init__(self, status: int, headers: list[tuple[str, str]], data: bytes) -> None:
            self.status = status
            self._headers = headers
            self._buf = io.BytesIO(data)

        def getheaders(self) -> list[tuple[str, str]]:
            return self._headers

        def read(self, amt: int = -1) -> bytes:
            return self._buf.read(amt)

    class FakeConn:
        sock = None

        def __init__(self, host: str, port: int, timeout: float) -> None:
            assert host == "generativelanguage.googleapis.com"
            assert port == 443

        def request(
            self,
            method: str,
            url: str,
            body: bytes | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            observed_paths.append(url)

        def getresponse(self) -> FakeResp:
            if len(observed_paths) == 1:
                return FakeResp(
                    302,
                    [("Location", "https://generativelanguage.googleapis.com/v1beta/models/b")],
                    b"",
                )
            return FakeResp(200, [], b'{"name": "models/b"}')

        def close(self) -> None:
            pass

    gem_req = GeminiHttpRequest(
        method="GET",
        url="https://generativelanguage.googleapis.com/v1beta/models/a",
        headers={"x-goog-api-key": TEST_SECRET_PLACEHOLDER},
        body=None,
        timeout_seconds=5.0,
    )
    resp = _default_transport(gem_req, connection_factory=FakeConn)  # type: ignore[arg-type]
    assert resp.status_code == 200
    assert observed_paths == ["/v1beta/models/a", "/v1beta/models/b"]


def test_default_transport_cancels_inflight_real_tcp_socket_promptly() -> None:
    request_received = threading.Event()
    release_server = threading.Event()

    class SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_len = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(content_len)
            request_received.set()
            release_server.wait(timeout=10.0)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        provider = GeminiProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            base_url=f"https://127.0.0.1:{port}/v1beta",
            connection_factory=lambda host, p, timeout: http.client.HTTPConnection(
                host, p, timeout=timeout
            ),
        )
        token = CancellationToken()
        outcome: list[BaseException] = []

        def run_call() -> None:
            try:
                provider.execute_cancellable(_make_request(), token)
            except BaseException as exc:
                outcome.append(exc)

        worker = threading.Thread(target=run_call)
        worker.start()
        assert request_received.wait(timeout=5.0)

        cancel_started = time.perf_counter()
        token.cancel()
        worker.join(timeout=3.0)
        elapsed = time.perf_counter() - cancel_started

        assert not worker.is_alive(), "In-flight socket read did not stop promptly on cancel()"
        assert elapsed < 2.0
        assert len(outcome) == 1
        assert isinstance(outcome[0], ProviderCancelledError)
        assert outcome[0].retryable is False
        assert TEST_SECRET_PLACEHOLDER not in str(outcome[0])
    finally:
        release_server.set()
        server.shutdown()
        server.server_close()


def test_default_https_transport_cancels_stalled_tls_handshake_promptly() -> None:
    """M1A-CANCEL-001: real HTTPSConnection stalled in TLS handshake cancels promptly."""
    accepted = threading.Event()
    release_server = threading.Event()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def stall_tls_server() -> None:
        try:
            conn, _addr = listener.accept()
            try:
                accepted.set()
                # Never reply with TLS ServerHello; hold connection open.
                release_server.wait(timeout=10.0)
            finally:
                conn.close()
        except OSError:
            pass

    server_thread = threading.Thread(target=stall_tls_server, daemon=True)
    server_thread.start()
    baseline_threads = threading.active_count()

    try:
        # Uses the real default HTTPSConnection factory (no HTTPConnection override).
        provider = GeminiProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            base_url=f"https://127.0.0.1:{port}/v1beta",
            timeout_seconds=30.0,
        )
        token = CancellationToken()
        outcome: list[BaseException] = []

        def run_call() -> None:
            try:
                provider.execute_cancellable(_make_request(), token)
            except BaseException as exc:
                outcome.append(exc)

        worker = threading.Thread(target=run_call)
        worker.start()
        assert accepted.wait(timeout=5.0), "Client did not establish TCP connection to listener"

        cancel_started = time.perf_counter()
        token.cancel()
        worker.join(timeout=2.0)
        elapsed = time.perf_counter() - cancel_started

        assert not worker.is_alive(), "Worker still stalled in TLS handshake after cancel()"
        assert elapsed < 2.0
        assert len(outcome) == 1
        assert isinstance(outcome[0], ProviderCancelledError)
        assert outcome[0].retryable is False
        assert TEST_SECRET_PLACEHOLDER not in str(outcome[0])
        assert threading.active_count() <= baseline_threads
    finally:
        release_server.set()
        listener.close()
        server_thread.join(timeout=2.0)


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


def test_gemini_scrubs_unprefixed_raw_secret_echoed_in_error() -> None:
    def echo_transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        body = {"error": {"message": f"Rejected credential: {TEST_SECRET_PLACEHOLDER}"}}
        return GeminiHttpResponse(status_code=403, body=json.dumps(body).encode("utf-8"))

    provider = GeminiProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=echo_transport)
    with pytest.raises(ProviderAuthenticationError) as exc_info:
        provider.execute(_make_request())
    assert TEST_SECRET_PLACEHOLDER not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)

    report = provider.check_connectivity(live=True)
    assert report.status == "auth_failed"
    assert TEST_SECRET_PLACEHOLDER not in report.message
