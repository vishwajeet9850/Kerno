"""Integration tests for the official OpenAIProvider adapter (Milestone 1-A)."""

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
    CancellationToken,
    EventType,
    OpenAIProvider,
    Orchestrator,
    ProviderAuthenticationError,
    ProviderCancelledError,
    ResultStatus,
    RetryPolicy,
    SQLiteTaskEventStore,
    WorkflowState,
)
from autofoundry.cli import main as cli_main
from autofoundry.providers.openai import OpenAIHttpRequest, OpenAIHttpResponse

pytestmark = pytest.mark.integration

TEST_SECRET_PLACEHOLDER = "placeholder-openai-integration-secret"  # noqa: S105


def _setup_planning_task(
    tmp_path: Path, name: str, task_id: str
) -> tuple[SQLiteTaskEventStore, Path]:
    db_path = tmp_path / name
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    orch = Orchestrator(store)
    orch.create_task("OpenAI M1-A Task", "Verify OpenAI adapter", task_id=task_id)
    orch.transition_task(task_id, WorkflowState.PLANNING)
    return store, db_path


def test_openai_end_to_end_usage_missing_usage_and_secret_hygiene(tmp_path: Path) -> None:
    store, db_path = _setup_planning_task(tmp_path, "oai_e2e.db", "oai-1")
    try:
        plan_result = AgentResult(
            role=AgentRole.ARCHITECT,
            status=ResultStatus.SUCCESS,
            summary="OpenAI planning done",
            recommended_next_state=WorkflowState.IMPLEMENTING,
        )
        dev_result = AgentResult(
            role=AgentRole.DEVELOPER,
            status=ResultStatus.SUCCESS,
            summary="Dev step without usage",
            recommended_next_state=WorkflowState.REVIEWING,
        )
        call_idx = 0

        def fake_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                body = {
                    "id": "resp_oai_01",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {"type": "output_text", "text": plan_result.model_dump_json()}
                            ],
                        }
                    ],
                    "usage": {"input_tokens": 44, "output_tokens": 16},
                }
            else:
                body = {
                    "id": "resp_oai_02",
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {"type": "output_text", "text": dev_result.model_dump_json()}
                            ],
                        }
                    ],
                }
            return OpenAIHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

        openai_provider = OpenAIProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            model_name="gpt-4.1",
            transport=fake_transport,
        )
        orch = Orchestrator(store, providers={"openai": openai_provider})
        t1, r1 = orch.execute_provider_step(
            "oai-1", AgentRole.ARCHITECT, "Plan", provider_name="openai"
        )
        assert t1.state == WorkflowState.IMPLEMENTING
        assert r1.raw_response_id == "resp_oai_01"

        t2, r2 = orch.execute_provider_step(
            "oai-1", AgentRole.DEVELOPER, "Implement", provider_name="openai"
        )
        assert t2.state == WorkflowState.REVIEWING
        assert r2.usage is None

        summary = orch.get_task_usage_summary("oai-1")
        assert summary == {
            "input_tokens": 44,
            "output_tokens": 16,
            "total_tokens": 60,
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


def test_openai_retry_and_non_retryable_auth_failure(tmp_path: Path) -> None:
    store, _ = _setup_planning_task(tmp_path, "oai_retry.db", "oai-r1")
    try:
        calls = 0
        ok_result = AgentResult(
            role=AgentRole.ARCHITECT,
            status=ResultStatus.SUCCESS,
            summary="Recovered after 503",
            recommended_next_state=WorkflowState.IMPLEMENTING,
        )

        def flaky_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                return OpenAIHttpResponse(
                    status_code=503,
                    body=b'{"error":{"message":"Temporary outage"}}',
                )
            body = {
                "id": "resp_ok",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": ok_result.model_dump_json()}],
                    }
                ],
                "usage": {"input_tokens": 20, "output_tokens": 10},
            }
            return OpenAIHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

        auth_calls = 0

        def auth_fail_transport(req: OpenAIHttpRequest) -> OpenAIHttpResponse:
            nonlocal auth_calls
            auth_calls += 1
            return OpenAIHttpResponse(
                status_code=401,
                body=json.dumps(
                    {"error": {"message": f"Invalid Bearer {TEST_SECRET_PLACEHOLDER}"}}
                ).encode("utf-8"),
            )

        orch = Orchestrator(
            store,
            providers={
                "openai": OpenAIProvider(
                    api_key=SecretStr(TEST_SECRET_PLACEHOLDER), transport=flaky_transport
                ),
                "openai_badauth": OpenAIProvider(
                    provider_name="openai_badauth",
                    api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
                    transport=auth_fail_transport,
                ),
            },
            retry_policy=RetryPolicy(max_attempts=3, backoff_seconds=0.0),
        )

        with pytest.raises(ProviderAuthenticationError):
            orch.execute_provider_step(
                "oai-r1", AgentRole.ARCHITECT, "Plan", provider_name="openai_badauth"
            )
        assert auth_calls == 1
        assert orch.get_task("oai-r1").state == WorkflowState.PLANNING

        updated, _ = orch.execute_provider_step(
            "oai-r1", AgentRole.ARCHITECT, "Plan", provider_name="openai"
        )
        assert calls == 2
        assert updated.state == WorkflowState.IMPLEMENTING
        assert orch.get_task_token_usage("oai-r1").total_tokens == 30
    finally:
        store.close()


def test_openai_inflight_cancellation_records_single_failure_and_keeps_store_healthy(
    tmp_path: Path,
) -> None:
    store, _ = _setup_planning_task(tmp_path, "oai_cancel.db", "oai-cx-1")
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
        provider = OpenAIProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            base_url=f"https://127.0.0.1:{port}/v1",
            connection_factory=lambda h, p, t: http.client.HTTPConnection(h, p, timeout=t),
        )
        orch = Orchestrator(
            store,
            providers={"openai": provider},
            retry_policy=RetryPolicy(max_attempts=3, backoff_seconds=0.0),
        )
        token = CancellationToken()
        outcome: list[BaseException] = []

        def run() -> None:
            try:
                orch.execute_provider_step(
                    "oai-cx-1",
                    AgentRole.ARCHITECT,
                    "Plan",
                    provider_name="openai",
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
        assert orch.get_task("oai-cx-1").state == WorkflowState.PLANNING
        failed = [
            e for e in orch.get_history("oai-cx-1") if e.event_type == EventType.PROVIDER_FAILED
        ]
        assert len(failed) == 1
        assert failed[0].payload["failure"]["error_code"] == "cancelled"
        assert failed[0].payload["failure"]["retryable"] is False
        assert orch.get_task_token_usage("oai-cx-1").total_tokens == 0
        assert (
            orch.transition_task("oai-cx-1", WorkflowState.AWAITING_APPROVAL).state
            == WorkflowState.AWAITING_APPROVAL
        )
    finally:
        release_srv.set()
        server.shutdown()
        server.server_close()
        store.close()


def test_cli_doctor_openai_config_only_and_missing_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "doctor_openai.db"

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    rc_missing = cli_main(["--db", str(db_path), "--json", "doctor", "--provider", "openai"])
    assert rc_missing == 1
    out_missing = json.loads(capsys.readouterr().out)
    assert out_missing["status"] == "error"
    assert out_missing["provider_diagnostic"]["status"] == "config_invalid"
    assert out_missing["provider_diagnostic"]["live_checked"] is False
    assert out_missing["provider_diagnostic"]["live_connected"] is None

    monkeypatch.setenv("OPENAI_API_KEY", TEST_SECRET_PLACEHOLDER)
    rc_cfg = cli_main(["--db", str(db_path), "--json", "doctor", "--provider", "openai"])
    assert rc_cfg == 0
    raw_out = capsys.readouterr().out
    assert TEST_SECRET_PLACEHOLDER not in raw_out
    out_cfg = json.loads(raw_out)
    assert out_cfg["status"] == "ok"
    assert out_cfg["provider_diagnostic"]["config_valid"] is True
    assert out_cfg["provider_diagnostic"]["live_checked"] is False
    assert out_cfg["provider_diagnostic"]["live_connected"] is None
    assert out_cfg["provider_diagnostic"]["status"] == "config_only"
