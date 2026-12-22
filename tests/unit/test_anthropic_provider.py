"""Offline unit tests for the Milestone 1-A AnthropicProvider adapter."""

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
    AnthropicHttpRequest,
    AnthropicHttpResponse,
    AnthropicProvider,
    CancellableProviderAdapter,
    CancellationToken,
    ProviderAdapter,
    ProviderDiagnostics,
)
from autofoundry.providers._http import default_https_transport

pytestmark = pytest.mark.unit

TEST_SECRET_PLACEHOLDER = "placeholder-anthropic-unit-credential"  # noqa: S105


def _make_request() -> ProviderRequest:
    return ProviderRequest(
        request_id="req-ant-001",
        task_id="task-ant-1",
        role=AgentRole.REVIEWER,
        prompt="Produce structured review JSON.",
        system_instruction="Return strictly valid JSON.",
        max_output_tokens=512,
        timeout_seconds=12.0,
    )


def _ok_body(
    result: AgentResult,
    *,
    usage: Any = "DEFAULT",
    response_id: str | None = "msg_ant_123",
    stop_reason: str | None = "end_turn",
    role: str | None = "assistant",
) -> bytes:
    payload: dict[str, Any] = {
        "type": "message",
        "content": [
            {"type": "thinking", "thinking": "Internal reasoning block"},
            {"type": "text", "text": result.model_dump_json()},
        ],
    }
    if response_id is not None:
        payload["id"] = response_id
    if stop_reason is not None:
        payload["stop_reason"] = stop_reason
    if role is not None:
        payload["role"] = role
    if usage == "DEFAULT":
        payload["usage"] = {"input_tokens": 60, "output_tokens": 25}
    elif usage is not None:
        payload["usage"] = usage
    return json.dumps(payload).encode("utf-8")


def test_anthropic_provider_protocols_and_safe_repr() -> None:
    provider = AnthropicProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER))
    assert isinstance(provider, ProviderAdapter)
    assert isinstance(provider, CancellableProviderAdapter)
    assert isinstance(provider, ProviderDiagnostics)
    assert provider.name == "anthropic"
    assert provider.model_name == "claude-sonnet-4-20250514"
    assert TEST_SECRET_PLACEHOLDER not in repr(provider)
    assert TEST_SECRET_PLACEHOLDER not in str(provider)


def test_check_connectivity_separates_config_validation_from_live_probe() -> None:
    called = False

    def fail_if_called(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        nonlocal called
        called = True
        raise AssertionError("Transport must not be called when live=False")

    missing = AnthropicProvider(api_key=None, transport=fail_if_called).check_connectivity()
    assert missing.config_valid is False
    assert missing.live_checked is False
    assert missing.live_connected is None
    assert missing.status == "config_invalid"

    blank = AnthropicProvider(
        api_key=SecretStr("   "), transport=fail_if_called
    ).check_connectivity()
    assert blank.status == "config_invalid"

    bad_model = AnthropicProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        model_name="../escape",
        transport=fail_if_called,
    ).check_connectivity()
    assert bad_model.status == "config_invalid"

    bad_version = AnthropicProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        api_version="invalid-version",
        transport=fail_if_called,
    ).check_connectivity()
    assert bad_version.status == "config_invalid"

    insecure = AnthropicProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        base_url="http://api.anthropic.com/v1",
        transport=fail_if_called,
    ).check_connectivity()
    assert insecure.status == "config_invalid"

    valid = AnthropicProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=fail_if_called
    ).check_connectivity(live=False)
    assert valid.config_valid is True
    assert valid.live_checked is False
    assert valid.live_connected is None
    assert valid.status == "config_only"
    assert TEST_SECRET_PLACEHOLDER not in valid.model_dump_json()
    assert not called


def test_check_connectivity_live_uses_readonly_get_with_required_headers() -> None:
    seen: list[AnthropicHttpRequest] = []

    def ok_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        seen.append(req)
        return AnthropicHttpResponse(
            status_code=200,
            body=json.dumps({"id": "claude-sonnet-4-20250514", "type": "model"}).encode("utf-8"),
        )

    provider = AnthropicProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=ok_transport)
    report = provider.check_connectivity(live=True, timeout_seconds=5.0)
    assert report.config_valid is True
    assert report.live_checked is True
    assert report.live_connected is True
    assert report.status == "ok"
    assert report.latency_ms is not None
    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert seen[0].url == "https://api.anthropic.com/v1/models/claude-sonnet-4-20250514"
    assert seen[0].body is None
    assert seen[0].headers["x-api-key"] == TEST_SECRET_PLACEHOLDER
    assert seen[0].headers["anthropic-version"] == "2023-06-01"
    assert TEST_SECRET_PLACEHOLDER not in report.model_dump_json()


@pytest.mark.parametrize(
    ("status_code", "expected_status"),
    [
        (401, "auth_failed"),
        (403, "auth_failed"),
        (529, "connection_failed"),
    ],
)
def test_check_connectivity_live_error_statuses(status_code: int, expected_status: str) -> None:
    def err_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        return AnthropicHttpResponse(
            status_code=status_code,
            body=json.dumps(
                {"type": "error", "error": {"message": f"Rejected key: {TEST_SECRET_PLACEHOLDER}"}}
            ).encode("utf-8"),
        )

    report = AnthropicProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=err_transport
    ).check_connectivity(live=True)
    assert report.live_checked is True
    assert report.live_connected is False
    assert report.status == expected_status
    assert TEST_SECRET_PLACEHOLDER not in report.message


def test_check_connectivity_live_timeout_and_malformed_json() -> None:
    def timeout_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        raise TimeoutError("deadline")

    def bad_json_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        return AnthropicHttpResponse(status_code=200, body=b"{bad")

    def missing_id_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        return AnthropicHttpResponse(status_code=200, body=b'{"type":"model"}')

    assert (
        AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=timeout_t
        ).check_connectivity(live=True)
    ).status == "timeout"
    assert (
        AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=bad_json_t
        ).check_connectivity(live=True)
    ).status == "connection_failed"
    assert (
        AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=missing_id_t
        ).check_connectivity(live=True)
    ).status == "connection_failed"


def test_execute_success_parses_messages_api_payload_and_usage() -> None:
    seen: list[AnthropicHttpRequest] = []
    expected_result = AgentResult(
        role=AgentRole.REVIEWER,
        status=ResultStatus.SUCCESS,
        summary="Review approved",
        recommended_next_state=WorkflowState.VERIFYING,
    )

    def ok_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        seen.append(req)
        return AnthropicHttpResponse(status_code=200, body=_ok_body(expected_result))

    provider = AnthropicProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=ok_transport)
    response = provider.execute(_make_request())

    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert seen[0].url == "https://api.anthropic.com/v1/messages"
    assert seen[0].headers["x-api-key"] == TEST_SECRET_PLACEHOLDER
    assert seen[0].headers["anthropic-version"] == "2023-06-01"
    assert seen[0].body is not None
    sent = json.loads(seen[0].body.decode("utf-8"))
    assert sent["model"] == "claude-sonnet-4-20250514"
    assert sent["max_tokens"] == 512
    assert sent["system"] == "Return strictly valid JSON."
    assert sent["messages"] == [{"role": "user", "content": "Produce structured review JSON."}]

    assert response.request_id == "req-ant-001"
    assert response.provider_name == "anthropic"
    assert response.model_name == "claude-sonnet-4-20250514"
    assert response.agent_result == expected_result
    assert response.raw_response_id == "msg_ant_123"
    assert response.usage is not None
    assert response.usage.input_tokens == 60
    assert response.usage.output_tokens == 25


def test_execute_missing_usage_returns_none() -> None:
    result = AgentResult(
        role=AgentRole.REVIEWER,
        status=ResultStatus.SUCCESS,
        summary="No usage returned",
    )

    def transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        return AnthropicHttpResponse(status_code=200, body=_ok_body(result, usage=None))

    resp = AnthropicProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=transport
    ).execute(_make_request())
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
        role=AgentRole.REVIEWER,
        status=ResultStatus.SUCCESS,
        summary="Malformed usage",
    )

    def transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        return AnthropicHttpResponse(status_code=200, body=_ok_body(result, usage=bad_usage))

    with pytest.raises(ProviderResponseError):
        AnthropicProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=transport).execute(
            _make_request()
        )


def test_execute_refusal_and_non_end_turn_stop_reasons() -> None:
    def refusal_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        body = {
            "id": "msg_ref",
            "role": "assistant",
            "stop_reason": "refusal",
            "stop_details": {"explanation": f"Blocked with {TEST_SECRET_PLACEHOLDER}"},
            "content": [],
        }
        return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    with pytest.raises(ProviderResponseError, match="refused") as ref_exc:
        AnthropicProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=refusal_t).execute(
            _make_request()
        )
    assert ref_exc.value.retryable is False
    assert TEST_SECRET_PLACEHOLDER not in str(ref_exc.value)

    def max_tok_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        body = {
            "id": "msg_max",
            "role": "assistant",
            "stop_reason": "max_tokens",
            "content": [{"type": "text", "text": "{}"}],
        }
        return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    with pytest.raises(ProviderResponseError, match="max_tokens") as max_exc:
        AnthropicProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=max_tok_t).execute(
            _make_request()
        )
    assert max_exc.value.retryable is False


def test_execute_refusal_category_fallback_and_secret_redaction_in_malformed_fields() -> None:
    def refusal_category_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        body = {
            "id": "msg_ref_cat",
            "role": "assistant",
            "stop_reason": "refusal",
            "stop_details": {
                "explanation": "   ",
                "category": f"policy_block_{TEST_SECRET_PLACEHOLDER}",
            },
            "content": [],
        }
        return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    with pytest.raises(ProviderResponseError, match="policy_block_") as cat_exc:
        AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=refusal_category_t
        ).execute(_make_request())
    assert TEST_SECRET_PLACEHOLDER not in str(cat_exc.value)

    def refusal_nonstring_expl_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        body = {
            "id": "msg_ref_nonstring",
            "role": "assistant",
            "stop_reason": "refusal",
            "stop_details": {
                "explanation": {"nested": True},
                "category": "safety_guardrail",
            },
            "content": [],
        }
        return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    with pytest.raises(ProviderResponseError, match="safety_guardrail"):
        AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=refusal_nonstring_expl_t
        ).execute(_make_request())

    def leaked_role_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        body = {
            "role": f"bad_{TEST_SECRET_PLACEHOLDER}",
            "stop_reason": "end_turn",
            "content": [],
        }
        return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    with pytest.raises(ProviderResponseError) as role_exc:
        AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=leaked_role_t
        ).execute(_make_request())
    assert TEST_SECRET_PLACEHOLDER not in str(role_exc.value)

    def leaked_stop_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        body = {
            "role": "assistant",
            "stop_reason": f"stop_{TEST_SECRET_PLACEHOLDER}",
            "content": [],
        }
        return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    with pytest.raises(ProviderResponseError) as stop_exc:
        AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=leaked_stop_t
        ).execute(_make_request())
    assert TEST_SECRET_PLACEHOLDER not in str(stop_exc.value)


def test_validate_config_rejects_control_chars_and_redacts_secret_in_invalid_fields() -> None:
    called = False

    def fail_if_called(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        nonlocal called
        called = True
        raise AssertionError("Transport must not be called for invalid config")

    crlf_key = f"{TEST_SECRET_PLACEHOLDER}\r\nX-Injected: 1"
    report_crlf = AnthropicProvider(
        api_key=SecretStr(crlf_key), transport=fail_if_called
    ).check_connectivity(live=True)
    assert report_crlf.config_valid is False
    assert report_crlf.status == "config_invalid"
    assert "control characters" in report_crlf.message
    assert TEST_SECRET_PLACEHOLDER not in report_crlf.message

    with pytest.raises(ProviderAuthenticationError) as auth_exc:
        AnthropicProvider(api_key=SecretStr(crlf_key), transport=fail_if_called).execute(
            _make_request()
        )
    assert auth_exc.value.retryable is False
    assert TEST_SECRET_PLACEHOLDER not in str(auth_exc.value)

    report_model = AnthropicProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        model_name=f"bad/{TEST_SECRET_PLACEHOLDER}",
        transport=fail_if_called,
    ).check_connectivity()
    assert report_model.status == "config_invalid"
    assert TEST_SECRET_PLACEHOLDER not in report_model.message

    report_ver = AnthropicProvider(
        api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
        api_version=f"v/{TEST_SECRET_PLACEHOLDER}",
        transport=fail_if_called,
    ).check_connectivity()
    assert report_ver.status == "config_invalid"
    assert TEST_SECRET_PLACEHOLDER not in report_ver.message
    assert not called


@pytest.mark.parametrize(
    "raw_body",
    [
        b"{not-valid-json",
        json.dumps([]).encode("utf-8"),
        json.dumps({"role": "user", "stop_reason": "end_turn", "content": []}).encode("utf-8"),
        json.dumps({"role": "assistant", "stop_reason": "end_turn", "content": "bad"}).encode(
            "utf-8"
        ),
        json.dumps({"role": "assistant", "stop_reason": "end_turn", "content": []}).encode("utf-8"),
        json.dumps({"role": "assistant", "stop_reason": "end_turn", "content": [None]}).encode(
            "utf-8"
        ),
        json.dumps(
            {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "thinking", "thinking": "only thinking"}],
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": 123}],
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "{bad-json"}],
            }
        ).encode("utf-8"),
    ],
)
def test_execute_malformed_nested_payloads_raise_provider_response_error(raw_body: bytes) -> None:
    def bad_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        return AnthropicHttpResponse(status_code=200, body=raw_body)

    with pytest.raises(ProviderResponseError) as exc_info:
        AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=bad_transport
        ).execute(_make_request())
    assert exc_info.value.retryable is False


@pytest.mark.parametrize(
    ("status_code", "expected_exc", "expected_retryable"),
    [
        (401, ProviderAuthenticationError, False),
        (403, ProviderAuthenticationError, False),
        (429, ProviderRateLimitError, True),
        (529, ProviderConnectionError, True),
        (503, ProviderConnectionError, True),
        (400, ProviderResponseError, False),
    ],
)
def test_execute_http_error_mapping_and_raw_secret_redaction(
    status_code: int,
    expected_exc: type[Exception],
    expected_retryable: bool,
) -> None:
    def err_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        return AnthropicHttpResponse(
            status_code=status_code,
            body=json.dumps(
                {
                    "type": "error",
                    "error": {"message": f"Invalid key echoed: {TEST_SECRET_PLACEHOLDER}"},
                }
            ).encode("utf-8"),
        )

    with pytest.raises(expected_exc) as exc_info:
        AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=err_transport
        ).execute(_make_request())
    assert getattr(exc_info.value, "retryable", None) is expected_retryable
    assert TEST_SECRET_PLACEHOLDER not in str(exc_info.value)


def test_execute_timeout_and_connection_errors() -> None:
    def timeout_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        raise TimeoutError("deadline exceeded")

    def conn_t(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        raise urllib.error.URLError("connection refused")

    with pytest.raises(ProviderTimeoutError) as t_exc:
        AnthropicProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=timeout_t).execute(
            _make_request()
        )
    assert t_exc.value.retryable is True

    with pytest.raises(ProviderConnectionError) as c_exc:
        AnthropicProvider(api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=conn_t).execute(
            _make_request()
        )
    assert c_exc.value.retryable is True


def test_anthropic_transport_blocks_cross_origin_redirect_without_forwarding_key() -> None:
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

    req = AnthropicHttpRequest(
        method="GET",
        url="https://api.anthropic.com/v1/models/claude-sonnet-4-20250514",
        headers={
            "x-api-key": TEST_SECRET_PLACEHOLDER,
            "anthropic-version": "2023-06-01",
        },
        body=None,
        timeout_seconds=5.0,
    )
    with pytest.raises(ProviderResponseError, match="Blocked redirect") as exc_info:
        default_https_transport(
            req,
            provider_name="anthropic",
            connection_factory=FakeConn,  # type: ignore[arg-type]
        )
    assert exc_info.value.retryable is False
    assert TEST_SECRET_PLACEHOLDER not in str(exc_info.value)
    assert observed == [("api.anthropic.com", 443, "/v1/models/claude-sonnet-4-20250514")]


def test_anthropic_cancels_stalled_tls_handshake_and_response_promptly() -> None:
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
        provider = AnthropicProvider(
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
        provider_http = AnthropicProvider(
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
