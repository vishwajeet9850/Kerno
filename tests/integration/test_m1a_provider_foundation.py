"""Integration tests for Milestone 1-A provider contract, retries, usage, and CLI."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from pydantic import SecretStr

from autofoundry import (
    AgentResult,
    AgentRole,
    EventType,
    GeminiProvider,
    Orchestrator,
    ProviderAuthenticationError,
    ProviderConnectionError,
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    ProviderTimeoutError,
    ResultStatus,
    RetryPolicy,
    SQLiteTaskEventStore,
    TokenUsage,
    WorkflowState,
)
from autofoundry.cli import main as cli_main
from autofoundry.providers.gemini import GeminiHttpRequest, GeminiHttpResponse

pytestmark = pytest.mark.integration

TEST_SECRET_PLACEHOLDER = "placeholder-integration-test-secret"  # noqa: S105


def _setup_planning_task(
    tmp_path: Path, name: str, task_id: str
) -> tuple[SQLiteTaskEventStore, Path]:
    db_path = tmp_path / name
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    orch = Orchestrator(store)
    orch.create_task("M1-A Task", "Verify provider foundation", task_id=task_id)
    orch.transition_task(task_id, WorkflowState.PLANNING)
    return store, db_path


@pytest.mark.parametrize(
    ("bad_provider", "bad_model", "bad_role", "bad_req_id", "match_text"),
    [
        ("wrong-provider", "expected-v1", AgentRole.ARCHITECT, None, "provider_name"),
        ("expected", "wrong-model", AgentRole.ARCHITECT, None, "model_name"),
        ("expected", "expected-v1", AgentRole.DEVELOPER, None, "agent role"),
        ("expected", "expected-v1", AgentRole.ARCHITECT, "wrong-req-id", "request_id"),
    ],
)
def test_preflight_rejects_mismatched_response_identity(
    tmp_path: Path,
    bad_provider: str,
    bad_model: str,
    bad_role: AgentRole,
    bad_req_id: str | None,
    match_text: str,
) -> None:
    store, _ = _setup_planning_task(tmp_path, f"pf_{match_text}.db", "pf-1")
    try:

        class MismatchedAdapter:
            name = "expected"
            model_name = "expected-v1"

            def execute(self, request: ProviderRequest) -> ProviderResponse:
                return ProviderResponse(
                    request_id=bad_req_id or request.request_id,
                    provider_name=bad_provider,
                    model_name=bad_model,
                    agent_result=AgentResult(
                        role=bad_role,
                        status=ResultStatus.SUCCESS,
                        summary="Mismatched metadata",
                        recommended_next_state=WorkflowState.IMPLEMENTING,
                    ),
                    usage=TokenUsage(input_tokens=10, output_tokens=5),
                )

        orch = Orchestrator(store, providers={"expected": MismatchedAdapter()})
        with pytest.raises(ProviderError, match=match_text) as exc_info:
            orch.execute_provider_step(
                "pf-1",
                AgentRole.ARCHITECT,
                "Plan",
                provider_name="expected",
            )
        assert exc_info.value.retryable is False
        assert orch.get_task("pf-1").state == WorkflowState.PLANNING
        events = orch.get_history("pf-1")
        assert events[-1].event_type == EventType.PROVIDER_FAILED
        assert not any(e.event_type == EventType.AGENT_RESULT_RECORDED for e in events)
        assert orch.get_task_token_usage("pf-1").total_tokens == 0
    finally:
        store.close()


def test_retry_policy_retries_transient_errors_without_double_counting_usage(
    tmp_path: Path,
) -> None:
    store, _ = _setup_planning_task(tmp_path, "retry_ok.db", "rt-1")
    try:
        calls = 0

        class FlakyAdapter:
            name = "flaky"
            model_name = "flaky-v1"

            def execute(self, request: ProviderRequest) -> ProviderResponse:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise ProviderConnectionError(
                        self.name, "Temporary 503 outage", status_code=503
                    )
                return ProviderResponse(
                    request_id=request.request_id,
                    provider_name=self.name,
                    model_name=self.model_name,
                    agent_result=AgentResult(
                        role=request.role,
                        status=ResultStatus.SUCCESS,
                        summary="Recovered on retry",
                        recommended_next_state=WorkflowState.IMPLEMENTING,
                    ),
                    usage=TokenUsage(input_tokens=30, output_tokens=12),
                )

        orch = Orchestrator(
            store,
            providers={"flaky": FlakyAdapter()},
            retry_policy=RetryPolicy(max_attempts=3, backoff_seconds=0.0),
        )
        updated, _ = orch.execute_provider_step(
            "rt-1", AgentRole.ARCHITECT, "Plan", provider_name="flaky"
        )
        assert calls == 2
        assert updated.state == WorkflowState.IMPLEMENTING
        recorded = [
            e for e in orch.get_history("rt-1") if e.event_type == EventType.AGENT_RESULT_RECORDED
        ]
        assert len(recorded) == 1
        assert recorded[0].payload["attempts"] == 2
        usage = orch.get_task_token_usage("rt-1")
        assert usage.input_tokens == 30
        assert usage.output_tokens == 12
    finally:
        store.close()


def test_retry_policy_bounds_timeout_and_never_retries_auth_errors(tmp_path: Path) -> None:
    store, _ = _setup_planning_task(tmp_path, "retry_limits.db", "rl-1")
    try:
        timeout_calls = 0
        auth_calls = 0

        class AlwaysTimeout:
            name = "slow"
            model_name = "slow-v1"

            def execute(self, request: ProviderRequest) -> ProviderResponse:
                nonlocal timeout_calls
                timeout_calls += 1
                raise ProviderTimeoutError(self.name, "Exceeded deadline")

        class BadAuth:
            name = "badauth"
            model_name = "badauth-v1"

            def execute(self, request: ProviderRequest) -> ProviderResponse:
                nonlocal auth_calls
                auth_calls += 1
                raise ProviderAuthenticationError(self.name, "Invalid API key", status_code=401)

        orch = Orchestrator(
            store,
            providers={"slow": AlwaysTimeout(), "badauth": BadAuth()},
            retry_policy=RetryPolicy(max_attempts=3, backoff_seconds=0.0),
        )

        with pytest.raises(ProviderTimeoutError):
            orch.execute_provider_step("rl-1", AgentRole.ARCHITECT, "Plan", provider_name="slow")
        assert timeout_calls == 3
        last_fail = orch.get_history("rl-1")[-1]
        assert last_fail.event_type == EventType.PROVIDER_FAILED
        assert last_fail.payload["failure"]["attempts"] == 3
        assert last_fail.payload["failure"]["retryable"] is True

        with pytest.raises(ProviderAuthenticationError):
            orch.execute_provider_step("rl-1", AgentRole.ARCHITECT, "Plan", provider_name="badauth")
        assert auth_calls == 1
        auth_fail = orch.get_history("rl-1")[-1]
        assert auth_fail.event_type == EventType.PROVIDER_FAILED
        assert auth_fail.payload["failure"]["attempts"] == 1
        assert auth_fail.payload["failure"]["retryable"] is False
        assert orch.get_task("rl-1").state == WorkflowState.PLANNING
    finally:
        store.close()


def test_cancellation_records_provider_failed_and_reraises_base_exception(tmp_path: Path) -> None:
    store, _ = _setup_planning_task(tmp_path, "cancel.db", "cx-1")
    try:
        calls = 0

        class CancellingAdapter:
            name = "cancel"
            model_name = "cancel-v1"

            def execute(self, request: ProviderRequest) -> ProviderResponse:
                nonlocal calls
                calls += 1
                raise asyncio.CancelledError()

        orch = Orchestrator(
            store,
            providers={"cancel": CancellingAdapter()},
            retry_policy=RetryPolicy(max_attempts=3, backoff_seconds=0.0),
        )
        with pytest.raises(asyncio.CancelledError):
            orch.execute_provider_step("cx-1", AgentRole.ARCHITECT, "Plan", provider_name="cancel")
        assert calls == 1
        assert orch.get_task("cx-1").state == WorkflowState.PLANNING
        last_evt = orch.get_history("cx-1")[-1]
        assert last_evt.event_type == EventType.PROVIDER_FAILED
        assert last_evt.payload["failure"]["error_code"] == "cancelled"
        assert last_evt.payload["failure"]["retryable"] is False
    finally:
        store.close()


def test_missing_usage_is_tracked_explicitly_and_secret_never_hits_sqlite(tmp_path: Path) -> None:
    store, db_path = _setup_planning_task(tmp_path, "missing_usage.db", "mu-1")
    try:
        result = AgentResult(
            role=AgentRole.ARCHITECT,
            status=ResultStatus.SUCCESS,
            summary="Structured plan without usageMetadata",
            recommended_next_state=WorkflowState.IMPLEMENTING,
        )

        def fake_transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
            payload = {
                "responseId": "gem-resp-99",
                "candidates": [{"content": {"parts": [{"text": result.model_dump_json()}]}}],
            }
            return GeminiHttpResponse(status_code=200, body=json.dumps(payload).encode("utf-8"))

        gemini = GeminiProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            model_name="gemini-2.5-flash",
            transport=fake_transport,
        )
        orch = Orchestrator(store, providers={"gemini": gemini})
        updated, resp = orch.execute_provider_step(
            "mu-1", AgentRole.ARCHITECT, "Plan", provider_name="gemini"
        )
        assert updated.state == WorkflowState.IMPLEMENTING
        assert resp.usage is None

        recorded = [
            e for e in orch.get_history("mu-1") if e.event_type == EventType.AGENT_RESULT_RECORDED
        ]
        assert len(recorded) == 1
        assert recorded[0].payload["usage"] is None
        assert recorded[0].payload["usage_missing"] is True

        summary = orch.get_task_usage_summary("mu-1")
        assert summary == {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "recorded_results": 1,
            "events_with_usage": 0,
            "events_missing_usage": 1,
        }
    finally:
        store.close()

    raw = sqlite3.connect(str(db_path))
    dump_text = "\n".join(raw.iterdump())
    raw.close()
    assert TEST_SECRET_PLACEHOLDER not in dump_text


def test_cli_doctor_gemini_config_only_and_missing_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "doctor_m1a.db"

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    rc_missing = cli_main(["--db", str(db_path), "--json", "doctor", "--provider", "gemini"])
    assert rc_missing == 1
    out_missing = json.loads(capsys.readouterr().out)
    assert out_missing["status"] == "error"
    assert out_missing["provider_diagnostic"]["status"] == "config_invalid"
    assert out_missing["provider_diagnostic"]["live_checked"] is False
    assert out_missing["provider_diagnostic"]["live_connected"] is None

    monkeypatch.setenv("GEMINI_API_KEY", TEST_SECRET_PLACEHOLDER)
    rc_cfg = cli_main(["--db", str(db_path), "--json", "doctor", "--provider", "gemini"])
    assert rc_cfg == 0
    raw_out = capsys.readouterr().out
    assert TEST_SECRET_PLACEHOLDER not in raw_out
    out_cfg = json.loads(raw_out)
    assert out_cfg["status"] == "ok"
    assert out_cfg["provider_diagnostic"]["config_valid"] is True
    assert out_cfg["provider_diagnostic"]["live_checked"] is False
    assert out_cfg["provider_diagnostic"]["live_connected"] is None
    assert out_cfg["provider_diagnostic"]["status"] == "config_only"
