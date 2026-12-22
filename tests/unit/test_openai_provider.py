"""Offline unit tests for the Milestone 1-A OpenAIProvider adapter."""

from __future__ import annotations

import http.client
import http.server
import json
import socket
import threading
import time
import urllib.error
from typing import Any

import pytest
from pydantic import SecretStr

from autofoundry.errors import (
    ProviderAuthenticationError,
    ProviderCancelledError,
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
    CancellableProviderAdapter,
    CancellationToken,
    OpenAIHttpRequest,
    OpenAIHttpResponse,
    OpenAIProvider,
    ProviderAdapter,
    ProviderDiagnostics,
)
from autofoundry.providers._http import default_https_transport

pytestmark = pytest.mark.unit

TEST_SECRET_PLACEHOLDER = "placeholder-openai-unit-credential"  # noqa: S105


def _make_request() -> ProviderRequest:
    return ProviderRequest(
        request_id="req-oai-001",
        task_id="task-oai-1",
        role=AgentRole.ARCHITECT,
        prompt="Produce structured planning JSON.",
        system_instruction="Return strictly valid JSON.",
        max_output_tokens=512,
        timeout_seconds=12.0,
    )


def _ok_body(
    result: AgentResult,
    *,
    usage: Any = "DEFAULT",
    response_id: str | None = "resp_oai_123",
    status: str = "completed",
) -> bytes:
    payload: dict[str, Any] = {
        "status": status,
        "output": [
            {
                "type": "reasoning",
                "summary": [],
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": result.model_dump_json(),
                    }
                ],
            },
        ],
    }
    if response_id is not None:
        payload["id"] = response_id
    if usage == "DEFAULT":
        payload["usage"] = {"input_tokens": 55, "output_tokens": 20, "total_tokens": 75}
    elif usage is not None:
        payload["usage"] = usage
    return json.dumps(payload).encode("utf-8")


def test_openai_provider_protocols_and_safe_repr() -> None:
    provider = OpenAIProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER))
    assert isinstance(provider, ProviderAdapter)
    assert isinstance(provider, CancellableProviderAdapter)
    assert isinstance(provider, ProviderDiagnostics)
    assert provider.name == "openai"
    assert provider.model_name == "gpt-4.1"
    assert TEST_SECRET_PLACEHOLDER not in repr(provider)
    assert TEST_SECRET_PLACEHOLDER not in str(provider)


def test_check_connectivity_separates_config_validation_from_live_probe() -> None:
    called = False

    def fail_if_called(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        nonlocal called
        called = True
        raise AssertionError("Transport must not be called when live=False")

    missing = OpenAIProvider(api_key=None, transport=fail_if_called).check_connectivity(live=False)
    assert missing.config_valid is False
    assert missing.live_checked is False
    assert missing.live_connected is None
    assert missing.status == "config_invalid"

    blank = OpenAIProvider(api_key=SecretStr("  "), transport=fail_if_called).check_connectivity()
    assert blank.status == "config_invalid"

    bad_model = OpenAIProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        model_name="../bad-model",
        transport=fail_if_called,
    ).check_connectivity()
    assert bad_model.status == "config_invalid"

    insecure = OpenAIProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        base_url="http://api.openai.com/v1",
        transport=fail_if_called,
    ).check_connectivity()
    assert insecure.status == "config_invalid"

    valid = OpenAIProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=fail_if_called
    ).check_connectivity(live=False)
    assert valid.config_valid is True
    assert valid.live_checked is False
    assert valid.live_connected is None
    assert valid.status == "config_only"
    assert TEST_SECRET_PLACEHOLDER not in valid.model_dump_json()
    assert not called


def test_check_connectivity_live_uses_readonly_get_with_bearer_header() -> None:
    seen: list[OpenAIHttpRequest] = []

    def ok_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        seen.append(req)
        return OpenAIHttpResponse(
            status_code=200,
            body=json.dumps({"id": "gpt-4.1", "object": "model"}).encode("utf-8"),
        )

    provider = OpenAIProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=ok_transport)
    report = provider.check_connectivity(live=True, timeout_seconds=5.0)
    assert report.config_valid is True
    assert report.live_checked is True
    assert report.live_connected is True
    assert report.status == "ok"
    assert report.latency_ms is not None
    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert seen[0].url == "https://api.openai.com/v1/models/gpt-4.1"
    assert seen[0].body is None
    assert seen[0].headers["Authorization"] == f"Bearer {TEST_SECRET_PLACEHOLDER}"
    assert TEST_SECRET_PLACEHOLDER not in report.model_dump_json()


@pytest.mark.parametrize(
    ("status_code", "expected_status"),
    [
        (401, "auth_failed"),
        (403, "auth_failed"),
        (503, "connection_failed"),
    ],
)
def test_check_connectivity_live_error_statuses(status_code: int, expected_status: str) -> None:
    def err_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        return OpenAIHttpResponse(
            status_code=status_code,
            body=json.dumps(
                {"error": {"message": f"Rejected Bearer {TEST_SECRET_PLACEHOLDER}"}}
            ).encode("utf-8"),
        )

    report = OpenAIProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=err_transport
    ).check_connectivity(live=True)
    assert report.live_checked is True
    assert report.live_connected is False
    assert report.status == expected_status
    assert TEST_SECRET_PLACEHOLDER not in report.message


def test_check_connectivity_live_timeout_and_invalid_json() -> None:
    def timeout_t(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        raise TimeoutError("deadline")

    def bad_json_t(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        return OpenAIHttpResponse(status_code=200, body=b"{bad")

    def missing_id_t(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        return OpenAIHttpResponse(status_code=200, body=b'{"object":"model"}')

    assert (
        OpenAIProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=timeout_t
        ).check_connectivity(live=True)
    ).status == "timeout"
    assert (
        OpenAIProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=bad_json_t
        ).check_connectivity(live=True)
    ).status == "connection_failed"
    assert (
        OpenAIProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=missing_id_t
        ).check_connectivity(live=True)
    ).status == "connection_failed"


def test_execute_success_parses_responses_api_payload_and_usage() -> None:
    seen: list[OpenAIHttpRequest] = []
    expected_result = AgentResult(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="OpenAI plan complete",
        recommended_next_state=WorkflowState.IMPLEMENTING,
    )

    def ok_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        seen.append(req)
        return OpenAIHttpResponse(status_code=200, body=_ok_body(expected_result))

    provider = OpenAIProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=ok_transport)
    response = provider.execute(_make_request())

    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert seen[0].url == "https://api.openai.com/v1/responses"
    assert seen[0].headers["Authorization"] == f"Bearer {TEST_SECRET_PLACEHOLDER}"
    assert seen[0].body is not None
    sent_json = json.loads(seen[0].body.decode("utf-8"))
    assert sent_json["model"] == "gpt-4.1"
    assert sent_json["input"] == "Produce structured planning JSON."
    assert sent_json["instructions"] == "Return strictly valid JSON."
    assert sent_json["max_output_tokens"] == 512
    assert sent_json["text"]["format"]["type"] == "json_object"

    assert response.request_id == "req-oai-001"
    assert response.provider_name == "openai"
    assert response.model_name == "gpt-4.1"
    assert response.agent_result == expected_result
    assert response.raw_response_id == "resp_oai_123"
    assert response.usage is not None
    assert response.usage.input_tokens == 55
    assert response.usage.output_tokens == 20


def test_execute_missing_usage_returns_none() -> None:
    result = AgentResult(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="Missing usage field",
    )

    def transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        return OpenAIHttpResponse(status_code=200, body=_ok_body(result, usage=None))

    resp = OpenAIProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=transport).execute(
        _make_request()
    )
    assert resp.usage is None


@pytest.mark.parametrize(
    "bad_usage",
    [
        "not-an-object",
        {"input_tokens": -1, "output_tokens": 5},
        {"input_tokens": True, "output_tokens": 5},
        {"input_tokens": "10", "output_tokens": 5},
        {"input_tokens": 10},
    ],
)
def test_execute_malformed_usage_raises_response_error(bad_usage: Any) -> None:
    result = AgentResult(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="Bad usage payload",
    )

    def transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        return OpenAIHttpResponse(status_code=200, body=_ok_body(result, usage=bad_usage))

    with pytest.raises(ProviderResponseError):
        OpenAIProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=transport).execute(
            _make_request()
        )


@pytest.mark.parametrize(
    "raw_body",
    [
        b"{not-valid-json",
        json.dumps([]).encode("utf-8"),
        json.dumps({"status": "incomplete", "output": []}).encode("utf-8"),
        json.dumps({"status": "failed", "output": []}).encode("utf-8"),
        json.dumps({"status": "completed", "output": "bad"}).encode("utf-8"),
        json.dumps({"status": "completed", "output": []}).encode("utf-8"),
        json.dumps({"status": "completed", "output": [None]}).encode("utf-8"),
        json.dumps({"status": "completed", "output": [{"type": "reasoning"}]}).encode("utf-8"),
        json.dumps({"status": "completed", "output": [{"type": "message", "content": []}]}).encode(
            "utf-8"
        ),
        json.dumps(
            {"status": "completed", "output": [{"type": "message", "content": [None]}]}
        ).encode("utf-8"),
        json.dumps(
            {
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": 123}]}],
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "status": "completed",
                "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": "{bad"}]}
                ],
            }
        ).encode("utf-8"),
    ],
)
def test_execute_malformed_nested_payloads_raise_provider_response_error(raw_body: bytes) -> None:
    def bad_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        return OpenAIHttpResponse(status_code=200, body=raw_body)

    with pytest.raises(ProviderResponseError) as exc_info:
        OpenAIProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=bad_transport).execute(
            _make_request()
        )
    assert exc_info.value.retryable is False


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
def test_execute_http_error_mapping_and_redaction(
    status_code: int,
    expected_exc: type[Exception],
    expected_retryable: bool,
) -> None:
    def err_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        return OpenAIHttpResponse(
            status_code=status_code,
            body=json.dumps(
                {"error": {"message": f"Denied api_key={TEST_SECRET_PLACEHOLDER}"}}
            ).encode("utf-8"),
        )

    with pytest.raises(expected_exc) as exc_info:
        OpenAIProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=err_transport).execute(
            _make_request()
        )
    assert getattr(exc_info.value, "retryable", None) is expected_retryable
    assert TEST_SECRET_PLACEHOLDER not in str(exc_info.value)


def test_execute_timeout_and_connection_errors() -> None:
    def timeout_t(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        raise TimeoutError("deadline exceeded")

    def conn_t(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        raise urllib.error.URLError("connection refused")

    with pytest.raises(ProviderTimeoutError) as t_exc:
        OpenAIProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=timeout_t).execute(
            _make_request()
        )
    assert t_exc.value.retryable is True

    with pytest.raises(ProviderConnectionError) as c_exc:
        OpenAIProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=conn_t).execute(
            _make_request()
        )
    assert c_exc.value.retryable is True


def test_openai_transport_blocks_cross_origin_redirect_without_forwarding_auth() -> None:
    observed: list[tuple[str, int, str]] = []

    class FakeResp:
        status = 302

        def getheaders(self) -> list[tuple[str, str]]:
            return [("Location", "https://evil.example/capture")]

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
            observed.append((self._host, self._port, url))

        def getresponse(self) -> FakeResp:
            return FakeResp()

        def close(self) -> None:
            pass

    req = OpenAIHttpRequest(
        method="GET",
        url="https://api.openai.com/v1/models/gpt-4.1",
        headers={"Authorization": f"Bearer {TEST_SECRET_PLACEHOLDER}"},
        body=None,
        timeout_seconds=5.0,
    )
    with pytest.raises(ProviderResponseError, match="Blocked redirect") as exc_info:
        default_https_transport(
            req,
            provider_name="openai",
            connection_factory=FakeConn,  # type: ignore[arg-type]
        )
    assert exc_info.value.retryable is False
    assert TEST_SECRET_PLACEHOLDER not in str(exc_info.value)
    assert observed == [("api.openai.com", 443, "/v1/models/gpt-4.1")]


def test_openai_cancels_stalled_tls_handshake_and_response_promptly() -> None:
    # 1. Stalled TLS handshake via real default HTTPSConnection
    accepted = threading.Event()
    release_tls = threading.Event()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    tls_port = listener.getsockname()[1]

    def stall_tls() -> None:
        try:
            conn, _addr = listener.accept()
            try:
                accepted.set()
                release_tls.wait(timeout=10.0)
            finally:
                conn.close()
        except OSError:
            pass

    tls_thread = threading.Thread(target=stall_tls, daemon=True)
    tls_thread.start()
    baseline = threading.active_count()

    try:
        provider = OpenAIProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            base_url=f"https://127.0.0.1:{tls_port}/v1",
            timeout_seconds=30.0,
        )
        token = CancellationToken()
        outcome: list[BaseException] = []

        def run_tls() -> None:
            try:
                provider.execute_cancellable(_make_request(), token)
            except BaseException as exc:
                outcome.append(exc)

        w1 = threading.Thread(target=run_tls)
        w1.start()
        assert accepted.wait(timeout=5.0)
        t0 = time.perf_counter()
        token.cancel()
        w1.join(timeout=2.0)
        assert not w1.is_alive()
        assert (time.perf_counter() - t0) < 2.0
        assert len(outcome) == 1
        assert isinstance(outcome[0], ProviderCancelledError)
        assert outcome[0].retryable is False
        assert threading.active_count() <= baseline
    finally:
        release_tls.set()
        listener.close()
        tls_thread.join(timeout=2.0)

    # 2. Stalled HTTP response read
    req_recv = threading.Event()
    release_srv = threading.Event()

    class HangingHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            req_recv.set()
            release_srv.wait(timeout=10.0)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HangingHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        provider_http = OpenAIProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            base_url=f"https://127.0.0.1:{port}/v1",
            connection_factory=lambda h, p, t: http.client.HTTPConnection(h, p, timeout=t),
        )
        token2 = CancellationToken()
        outcome2: list[BaseException] = []

        def run_resp() -> None:
            try:
                provider_http.execute_cancellable(_make_request(), token2)
            except BaseException as exc:
                outcome2.append(exc)

        w2 = threading.Thread(target=run_resp)
        w2.start()
        assert req_recv.wait(timeout=5.0)
        t1 = time.perf_counter()
        token2.cancel()
        w2.join(timeout=2.0)
        assert not w2.is_alive()
        assert (time.perf_counter() - t1) < 2.0
        assert len(outcome2) == 1
        assert isinstance(outcome2[0], ProviderCancelledError)
        assert outcome2[0].retryable is False
    finally:
        release_srv.set()
        server.shutdown()
        server.server_close()


def test_execute_refusal_and_incomplete_reason_raise_response_error() -> None:
    def refusal_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        body = {
            "id": "resp_refusal",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "refusal", "refusal": f"Refused due to {TEST_SECRET_PLACEHOLDER}"}
                    ],
                }
            ],
        }
        return OpenAIHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    with pytest.raises(ProviderResponseError, match="refused") as ref_exc:
        OpenAIProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=refusal_transport
        ).execute(_make_request())
    assert ref_exc.value.retryable is False

    def incomplete_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        body = {
            "id": "resp_inc",
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [],
        }
        return OpenAIHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    with pytest.raises(ProviderResponseError, match="max_output_tokens") as inc_exc:
        OpenAIProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=incomplete_transport
        ).execute(_make_request())
    assert inc_exc.value.retryable is False


def test_execute_scrubs_unprefixed_raw_secret_echoed_in_error() -> None:
    def echo_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
        body = {"error": {"message": f"Incorrect value provided: {TEST_SECRET_PLACEHOLDER}"}}
        return OpenAIHttpResponse(status_code=401, body=json.dumps(body).encode("utf-8"))

    provider = OpenAIProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=echo_transport)
    with pytest.raises(ProviderAuthenticationError) as exc_info:
        provider.execute(_make_request())
    assert TEST_SECRET_PLACEHOLDER not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)

    report = provider.check_connectivity(live=True)
    assert report.status == "auth_failed"
    assert TEST_SECRET_PLACEHOLDER not in report.message


@pytest.mark.parametrize(
    "bad_location",
    [
        "https://attacker@api.openai.com/v1/models/gpt-4.1",
        "https://api.openai.com:notaport/v1/models/gpt-4.1",
    ],
)
def test_transport_blocks_userinfo_and_malformed_port_redirects(bad_location: str) -> None:
    class FakeResp:
        status = 302

        def getheaders(self) -> list[tuple[str, str]]:
            return [("Location", bad_location)]

        def read(self, amt: int = -1) -> bytes:
            return b""

    class FakeConn:
        sock = None

        def __init__(self, host: str, port: int, timeout: float) -> None:
            pass

        def request(
            self,
            method: str,
            url: str,
            body: bytes | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            pass

        def getresponse(self) -> FakeResp:
            return FakeResp()

        def close(self) -> None:
            pass

    req = OpenAIHttpRequest(
        method="GET",
        url="https://api.openai.com/v1/models/gpt-4.1",
        headers={"Authorization": f"Bearer {TEST_SECRET_PLACEHOLDER}"},
        body=None,
        timeout_seconds=5.0,
    )
    with pytest.raises(ProviderResponseError, match="Blocked redirect") as exc_info:
        default_https_transport(
            req,
            provider_name="openai",
            connection_factory=FakeConn,  # type: ignore[arg-type]
        )
    assert exc_info.value.retryable is False


def test_transport_303_redirect_strips_content_headers_and_switches_to_get() -> None:
    recorded: list[tuple[str, str, bytes | None, dict[str, str]]] = []

    class FakeResp:
        def __init__(self, status: int, headers: list[tuple[str, str]], data: bytes) -> None:
            self.status = status
            self._headers = headers
            self._data = data
            self._done = False

        def getheaders(self) -> list[tuple[str, str]]:
            return self._headers

        def read(self, amt: int = -1) -> bytes:
            if self._done:
                return b""
            self._done = True
            return self._data

    class FakeConn:
        sock = None

        def __init__(self, host: str, port: int, timeout: float) -> None:
            pass

        def request(
            self,
            method: str,
            url: str,
            body: bytes | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            recorded.append((method, url, body, dict(headers or {})))

        def getresponse(self) -> FakeResp:
            if len(recorded) == 1:
                return FakeResp(
                    303,
                    [("Location", "https://api.openai.com/v1/responses/final")],
                    b"",
                )
            return FakeResp(200, [], b'{"ok":true}')

        def close(self) -> None:
            pass

    req = OpenAIHttpRequest(
        method="POST",
        url="https://api.openai.com/v1/responses",
        headers={
            "Authorization": f"Bearer {TEST_SECRET_PLACEHOLDER}",
            "Content-Type": "application/json",
            "Content-Length": "2",
        },
        body=b"{}",
        timeout_seconds=5.0,
    )
    resp = default_https_transport(
        req,
        provider_name="openai",
        connection_factory=FakeConn,  # type: ignore[arg-type]
    )
    assert resp.status_code == 200
    assert len(recorded) == 2
    assert recorded[1][0] == "GET"
    assert recorded[1][2] is None
    lower_keys = {k.lower() for k in recorded[1][3]}
    assert "content-type" not in lower_keys
    assert "content-length" not in lower_keys
    assert "authorization" in lower_keys
