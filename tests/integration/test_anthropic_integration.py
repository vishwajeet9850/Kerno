"""Integration tests for the official AnthropicProvider adapter (Milestone 1-A)."""

from __future__ import annotations

import http.client
import http.server
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from autofoundry import (
    AgentResult,
    AgentRole,
    AnthropicProvider,
    CancellationToken,
    EventType,
    Orchestrator,
    ProviderAuthenticationError,
    ProviderCancelledError,
    ResultStatus,
    RetryPolicy,
    SQLiteTaskEventStore,
    WorkflowState,
)
from autofoundry.cli import main as cli_main
from autofoundry.providers.anthropic import AnthropicHttpRequest, AnthropicHttpResponse

pytestmark = pytest.mark.integration

TEST_SECRET_PLACEHOLDER = "placeholder-anthropic-integration-secret"  # noqa: S105


def _setup_reviewing_task(
    tmp_path: Path, name: str, task_id: str
) -> tuple[SQLiteTaskEventStore, Path]:
    db_path = tmp_path / name
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    orch = Orchestrator(store)
    orch.create_task("Anthropic M1-A Task", "Verify Anthropic adapter", task_id=task_id)
    for st in (WorkflowState.PLANNING, WorkflowState.IMPLEMENTING, WorkflowState.REVIEWING):
        orch.transition_task(task_id, st)
    return store, db_path


def test_anthropic_end_to_end_usage_missing_usage_and_secret_hygiene(tmp_path: Path) -> None:
    store, db_path = _setup_reviewing_task(tmp_path, "ant_e2e.db", "ant-1")
    try:
        rev_result = AgentResult(
            role=AgentRole.REVIEWER,
            status=ResultStatus.SUCCESS,
            summary="Review complete",
            recommended_next_state=WorkflowState.VERIFYING,
        )
        ver_result = AgentResult(
            role=AgentRole.VERIFIER,
            status=ResultStatus.SUCCESS,
            summary="Verify step without usage",
            recommended_next_state=WorkflowState.COMPLETED,
        )
        call_idx = 0

        def fake_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                body = {
                    "id": "msg_ant_01",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": rev_result.model_dump_json()}],
                    "usage": {"input_tokens": 50, "output_tokens": 22},
                }
            else:
                body = {
                    "id": "msg_ant_02",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": ver_result.model_dump_json()}],
                }
            return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

        provider = AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            model_name="claude-sonnet-4-20250514",
            transport=fake_transport,
        )
        orch = Orchestrator(store, providers={"anthropic": provider})
        t1, r1 = orch.execute_provider_step(
            "ant-1", AgentRole.REVIEWER, "Review diff", provider_name="anthropic"
        )
        assert t1.state == WorkflowState.VERIFYING
        assert r1.raw_response_id == "msg_ant_01"

        t2, r2 = orch.execute_provider_step(
            "ant-1", AgentRole.VERIFIER, "Verify result", provider_name="anthropic"
        )
        assert t2.state == WorkflowState.COMPLETED
        assert r2.usage is None

        assert orch.get_task_usage_summary("ant-1") == {
            "input_tokens": 50,
            "output_tokens": 22,
            "total_tokens": 72,
            "recorded_results": 2,
            "events_with_usage": 1,
            "events_missing_usage": 1,
        }
    finally:
        store.close()

    raw = sqlite3.connect(str(db_path))
    dump_text = "\n".join(raw.iterdump())
    raw.close()
    assert TEST_SECRET_PLACEHOLDER not in dump_text


def test_anthropic_retries_529_overloaded_and_never_retries_401(tmp_path: Path) -> None:
    store, _ = _setup_reviewing_task(tmp_path, "ant_retry.db", "ant-r1")
    try:
        calls = 0
        ok_result = AgentResult(
            role=AgentRole.REVIEWER,
            status=ResultStatus.SUCCESS,
            summary="Recovered after 529",
            recommended_next_state=WorkflowState.VERIFYING,
        )

        def flaky_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                return AnthropicHttpResponse(
                    status_code=529,
                    body=b'{"type":"error","error":{"message":"Overloaded"}}',
                )
            body = {
                "id": "msg_ok",
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": ok_result.model_dump_json()}],
                "usage": {"input_tokens": 18, "output_tokens": 12},
            }
            return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

        auth_calls = 0

        def auth_fail_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
            nonlocal auth_calls
            auth_calls += 1
            return AnthropicHttpResponse(
                status_code=401,
                body=json.dumps(
                    {
                        "type": "error",
                        "error": {"message": f"Invalid key: {TEST_SECRET_PLACEHOLDER}"},
                    }
                ).encode("utf-8"),
            )

        orch = Orchestrator(
            store,
            providers={
                "anthropic": AnthropicProvider(
                    api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=flaky_transport
                ),
                "anthropic_badauth": AnthropicProvider(
                    provider_name="anthropic_badauth",
                    api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
                    transport=auth_fail_transport,
                ),
            },
            retry_policy=RetryPolicy(max_attempts=3, backoff_seconds=0.0),
        )

        with pytest.raises(ProviderAuthenticationError):
            orch.execute_provider_step(
                "ant-r1", AgentRole.REVIEWER, "Review", provider_name="anthropic_badauth"
            )
        assert auth_calls == 1
        assert orch.get_task("ant-r1").state == WorkflowState.REVIEWING

        updated, _ = orch.execute_provider_step(
            "ant-r1", AgentRole.REVIEWER, "Review", provider_name="anthropic"
        )
        assert calls == 2
        assert updated.state == WorkflowState.VERIFYING
        assert orch.get_task_token_usage("ant-r1").total_tokens == 30
    finally:
        store.close()


def test_anthropic_inflight_cancellation_records_single_failure_and_keeps_store_healthy(
    tmp_path: Path,
) -> None:
    store, _ = _setup_reviewing_task(tmp_path, "ant_cancel.db", "ant-cx-1")
    req_recv = threading.Event()
    release_srv = threading.Event()
    request_count = 0

    class HangingHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal request_count
            request_count += 1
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
        provider = AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            base_url=f"https://127.0.0.1:{port}/v1",
            connection_factory=lambda h, p, t: http.client.HTTPConnection(h, p, timeout=t),
        )
        orch = Orchestrator(
            store,
            providers={"anthropic": provider},
            retry_policy=RetryPolicy(max_attempts=3, backoff_seconds=0.0),
        )
        token = CancellationToken()
        outcome: list[BaseException] = []

        def run() -> None:
            try:
                orch.execute_provider_step(
                    "ant-cx-1",
                    AgentRole.REVIEWER,
                    "Review",
                    provider_name="anthropic",
                    cancel_token=token,
                )
            except BaseException as exc:
                outcome.append(exc)

        w = threading.Thread(target=run)
        w.start()
        assert req_recv.wait(timeout=5.0)
        t0 = time.perf_counter()
        token.cancel()
        w.join(timeout=2.0)

        assert not w.is_alive()
        assert (time.perf_counter() - t0) < 2.0
        assert len(outcome) == 1
        assert isinstance(outcome[0], ProviderCancelledError)
        assert request_count == 1
        assert orch.get_task("ant-cx-1").state == WorkflowState.REVIEWING
        failed = [
            e for e in orch.get_history("ant-cx-1") if e.event_type == EventType.PROVIDER_FAILED
        ]
        assert len(failed) == 1
        assert failed[0].payload["failure"]["error_code"] == "cancelled"
        assert failed[0].payload["failure"]["retryable"] is False
        assert orch.get_task_token_usage("ant-cx-1").total_tokens == 0
        assert (
            orch.transition_task("ant-cx-1", WorkflowState.VERIFYING).state
            == WorkflowState.VERIFYING
        )
    finally:
        release_srv.set()
        server.shutdown()
        server.server_close()
        store.close()


def test_cli_doctor_anthropic_config_only_and_missing_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "doctor_anthropic.db"

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    rc_missing = cli_main(["--db", str(db_path), "--json", "doctor", "--provider", "anthropic"])
    assert rc_missing == 1
    out_missing = json.loads(capsys.readouterr().out)
    assert out_missing["status"] == "error"
    assert out_missing["provider_diagnostic"]["status"] == "config_invalid"
    assert out_missing["provider_diagnostic"]["live_checked"] is False
    assert out_missing["provider_diagnostic"]["live_connected"] is None

    monkeypatch.setenv("ANTHROPIC_API_KEY", TEST_SECRET_PLACEHOLDER)
    rc_cfg = cli_main(["--db", str(db_path), "--json", "doctor", "--provider", "anthropic"])
    assert rc_cfg == 0
    raw_out = capsys.readouterr().out
    assert TEST_SECRET_PLACEHOLDER not in raw_out
    out_cfg = json.loads(raw_out)
    assert out_cfg["status"] == "ok"
    assert out_cfg["provider_diagnostic"]["config_valid"] is True
    assert out_cfg["provider_diagnostic"]["live_checked"] is False
    assert out_cfg["provider_diagnostic"]["live_connected"] is None
    assert out_cfg["provider_diagnostic"]["status"] == "config_only"
