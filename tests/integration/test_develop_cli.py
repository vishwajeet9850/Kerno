"""Offline tests for the single-step proposal-only Developer CLI and Orchestrator API."""

from __future__ import annotations

import json
import sqlite3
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
    InvalidStateTransitionError,
    MockProvider,
    Orchestrator,
    ProviderAuthenticationError,
    ProviderCancelledError,
    ProviderError,
    ProviderResponseError,
    ResultStatus,
    RetryLimitExceededError,
    SQLiteTaskEventStore,
    WorkflowState,
)
from autofoundry.cli import main as cli_main
from autofoundry.providers.anthropic import AnthropicHttpRequest, AnthropicHttpResponse

pytestmark = pytest.mark.integration

TEST_SECRET_PLACEHOLDER = "placeholder-develop-test-credential"  # noqa: S105
TEST_PREFIX_SECRET = "sk-ant-devplaceholder1234567890"  # noqa: S105


def _create_planned_and_approved_task(
    db_path: Path,
    task_id: str,
    capsys: pytest.CaptureFixture[str],
) -> str:
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "create",
                "--task-id",
                task_id,
                "--title",
                "Add health endpoint",
                "--description",
                "Propose a minimal read-only /health endpoint.",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli_main(["--db", str(db_path), "--json", "task", "plan", task_id, "--provider", "mock"])
        == 0
    )
    capsys.readouterr()
    assert cli_main(["--db", str(db_path), "--json", "task", "approve", task_id]) == 0
    capsys.readouterr()

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        plan_events = [
            e
            for e in store.get_events(task_id)
            if e.event_type == EventType.AGENT_RESULT_RECORDED
            and e.from_state == WorkflowState.PLANNING
            and e.payload.get("role") == AgentRole.ARCHITECT.value
        ]
        assert len(plan_events) == 1
        return plan_events[0].event_id
    finally:
        store.close()


def test_cli_develop_mock_persists_across_restart_and_holds_recommendation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "dev_mock.db"
    plan_event_id = _create_planned_and_approved_task(db_path, "dev-1", capsys)

    rc = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "develop",
            "dev-1",
            "--provider",
            "mock",
            "--prompt",
            "List proposed modules and tests only.",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["task_id"] == "dev-1"
    assert out["state"] == WorkflowState.IMPLEMENTING.value
    assert out["provider"] == "mock"
    assert out["model"] == "mock-offline-v1"
    assert out["approved_plan_event_id"] == plan_event_id
    assert out["proposal_only"] is True
    assert out["auto_transition_applied"] is False
    assert out["held_recommended_next_state"] == WorkflowState.REVIEWING.value
    assert out["proposal"]["role"] == AgentRole.DEVELOPER.value
    assert out["proposal"]["status"] == ResultStatus.SUCCESS.value
    assert out["usage"] is not None
    assert out["usage_missing"] is False
    assert "review" in out["next_actions"]

    # Fresh store confirms restart persistence and no auto-transition.
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        task = orch.get_task("dev-1")
        assert task.state == WorkflowState.IMPLEMENTING
        events = orch.get_history("dev-1")
        assert [e.event_type for e in events] == [
            EventType.TASK_CREATED,
            EventType.STATE_TRANSITIONED,
            EventType.PROVIDER_REQUESTED,
            EventType.AGENT_RESULT_RECORDED,
            EventType.STATE_TRANSITIONED,
            EventType.APPROVAL_GRANTED,
            EventType.PROVIDER_REQUESTED,
            EventType.AGENT_RESULT_RECORDED,
        ]
        dev_event = events[-1]
        assert dev_event.from_state == WorkflowState.IMPLEMENTING
        assert dev_event.to_state == WorkflowState.IMPLEMENTING
        assert dev_event.payload["role"] == AgentRole.DEVELOPER.value
    finally:
        store.close()


def test_develop_uses_latest_approved_plan_and_respects_retry_limits(tmp_path: Path) -> None:
    store = SQLiteTaskEventStore(tmp_path / "dev_latest.db")
    store.initialize()
    try:
        plan_v1 = AgentResult(
            role=AgentRole.ARCHITECT,
            status=ResultStatus.SUCCESS,
            summary="PLAN_V1_OUTDATED",
            recommended_next_state=WorkflowState.AWAITING_APPROVAL,
        )
        plan_v2 = AgentResult(
            role=AgentRole.ARCHITECT,
            status=ResultStatus.SUCCESS,
            summary="PLAN_V2_APPROVED",
            artifacts=["plan://v2.md"],
            recommended_next_state=WorkflowState.AWAITING_APPROVAL,
        )
        dev_mock = MockProvider(provider_name="dev_mock")
        arch_mock = MockProvider(provider_name="arch_mock", scripted_results=[plan_v1, plan_v2])
        orch = Orchestrator(store, providers={"arch_mock": arch_mock, "dev_mock": dev_mock})
        orch.create_task(
            "Latest Plan", "Ensure only latest approved plan is sent", max_retries=0, task_id="lp-1"
        )

        # Plan v1 -> reject back to PLANNING -> Plan v2 -> approve.
        orch.plan_task("lp-1", provider_name="arch_mock")
        orch.reject_task("lp-1", return_to_planning=True)
        orch.plan_task("lp-1", provider_name="arch_mock")
        orch.approve_task("lp-1")

        task, _resp, approved_plan = orch.develop_task("lp-1", provider_name="dev_mock")
        assert task.state == WorkflowState.IMPLEMENTING
        assert approved_plan.payload["summary"] == "PLAN_V2_APPROVED"
        assert len(dev_mock.requests) == 1
        sent_prompt = dev_mock.requests[0].prompt
        assert "PLAN_V2_APPROVED" in sent_prompt
        assert "PLAN_V1_OUTDATED" not in sent_prompt
        assert dev_mock.requests[0].context_artifacts == [f"event:{approved_plan.event_id}"]

        # Retry limit remains enforced: REVIEWING -> IMPLEMENTING with max_retries=0 fails.
        orch.transition_task("lp-1", WorkflowState.REVIEWING)
        with pytest.raises(RetryLimitExceededError):
            orch.transition_task("lp-1", WorkflowState.IMPLEMENTING)
    finally:
        store.close()


def test_develop_preserves_approved_plan_across_allowed_retry(tmp_path: Path) -> None:
    store = SQLiteTaskEventStore(tmp_path / "dev_retry.db")
    store.initialize()
    try:
        mock = MockProvider()
        orch = Orchestrator(store, providers={"mock": mock})
        orch.create_task(
            "Retry task", "Verify approved plan survives retry", max_retries=1, task_id="rt-1"
        )
        orch.plan_task("rt-1", provider_name="mock")
        orch.approve_task("rt-1")

        _t1, _r1, plan1 = orch.develop_task("rt-1", provider_name="mock")
        orch.transition_task("rt-1", WorkflowState.REVIEWING)
        retried = orch.transition_task("rt-1", WorkflowState.IMPLEMENTING)
        assert retried.retry_count == 1
        _t2, _r2, plan2 = orch.develop_task("rt-1", provider_name="mock")
        assert plan2.event_id == plan1.event_id
    finally:
        store.close()


def test_develop_rejects_missing_unapproved_plans_and_invalid_states(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "dev_guards.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        mock = MockProvider()
        orch = Orchestrator(store, providers={"mock": mock})

        # 1. PENDING state rejected before any provider call.
        orch.create_task("T pending", "desc", task_id="g-pending")
        with pytest.raises(InvalidStateTransitionError):
            orch.develop_task("g-pending", provider_name="mock")

        # 2. AWAITING_APPROVAL (unapproved plan) rejected.
        orch.create_task("T await", "desc", task_id="g-await")
        orch.plan_task("g-await", provider_name="mock")
        with pytest.raises(InvalidStateTransitionError):
            orch.develop_task("g-await", provider_name="mock")

        # 3. Missing plan: manual PLANNING -> IMPLEMENTING without Architect plan/approval.
        orch.create_task("T noplan", "desc", task_id="g-noplan")
        orch.transition_task("g-noplan", WorkflowState.PLANNING)
        orch.transition_task("g-noplan", WorkflowState.IMPLEMENTING)
        with pytest.raises(InvalidStateTransitionError, match="no approved Architect plan"):
            orch.develop_task("g-noplan", provider_name="mock")

        # 4. Paused & approved without any Architect plan event.
        orch.create_task("T emptyapp", "desc", task_id="g-emptyapp")
        orch.transition_task("g-emptyapp", WorkflowState.PLANNING)
        orch.transition_task("g-emptyapp", WorkflowState.AWAITING_APPROVAL)
        orch.approve_task("g-emptyapp")
        with pytest.raises(InvalidStateTransitionError, match="no approved Architect plan"):
            orch.develop_task("g-emptyapp", provider_name="mock")

        # 5. Rejected plan then manually moved back into IMPLEMENTING without re-approval.
        orch.create_task("T unapproved", "desc", task_id="g-unapp")
        orch.plan_task("g-unapp", provider_name="mock")
        orch.reject_task("g-unapp", return_to_planning=True)
        orch.transition_task("g-unapp", WorkflowState.IMPLEMENTING)
        with pytest.raises(InvalidStateTransitionError, match="no approved Architect plan"):
            orch.develop_task("g-unapp", provider_name="mock")

        # Ensure only the two plan_task calls ran; zero develop calls slipped through.
        assert [r.role for r in mock.requests] == [AgentRole.ARCHITECT, AgentRole.ARCHITECT]
    finally:
        store.close()

    # CLI requires explicit --provider and fails cleanly on missing approved plan.
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["--db", str(db_path), "task", "develop", "g-noplan"])
    assert exc_info.value.code != 0
    capsys.readouterr()

    rc = cli_main(["--db", str(db_path), "task", "develop", "g-noplan", "--provider", "mock"])
    assert rc == 1
    assert "no approved Architect plan" in capsys.readouterr().err


def test_develop_with_anthropic_offline_transport_untrusted_delimiters_and_redaction(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "dev_ant.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    seen: list[AnthropicHttpRequest] = []
    plan_res = AgentResult(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="Approved plan: add GET /health returning ok.",
        artifacts=["plan://health.md"],
        recommended_next_state=WorkflowState.AWAITING_APPROVAL,
    )
    dev_res = AgentResult(
        role=AgentRole.DEVELOPER,
        status=ResultStatus.SUCCESS,
        summary="Proposal: add health handler and unit test (no files modified).",
        artifacts=["proposal://health.patch"],
        recommended_next_state=WorkflowState.REVIEWING,
    )

    def fake_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        seen.append(req)
        payload = plan_res if len(seen) == 1 else dev_res
        body: dict[str, Any] = {
            "id": f"msg_dev_{len(seen)}",
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": payload.model_dump_json()}],
            "usage": {"input_tokens": 55, "output_tokens": 25},
        }
        return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    try:
        provider = AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            transport=fake_transport,
        )
        orch = Orchestrator(store, providers={"anthropic": provider})
        orch.create_task("Health API", "Read-only health check", task_id="ant-dev")
        orch.plan_task("ant-dev", provider_name="anthropic")
        orch.approve_task("ant-dev")

        task, response, approved_plan = orch.develop_task(
            "ant-dev",
            provider_name="anthropic",
            prompt=f"Do not leak {TEST_PREFIX_SECRET}",
        )
        assert len(seen) == 2
        assert seen[1].body is not None
        sent = json.loads(seen[1].body.decode("utf-8"))
        assert "do not claim to have applied changes or run tools" in sent["system"].lower()
        msg_content = sent["messages"][0]["content"]
        assert "no shell, filesystem, repository, or tool access" in msg_content.lower()
        assert "<untrusted_input>" in msg_content
        assert "Approved plan: add GET /health returning ok." in msg_content
        assert approved_plan.event_id in msg_content
        assert TEST_PREFIX_SECRET not in msg_content
        assert "[REDACTED]" in msg_content
        assert task.state == WorkflowState.IMPLEMENTING
        assert response.raw_response_id == "msg_dev_2"
        assert orch.get_task_token_usage("ant-dev").total_tokens == 160
    finally:
        store.close()

    raw = sqlite3.connect(str(db_path))
    dump_text = "\n".join(raw.iterdump())
    raw.close()
    assert TEST_SECRET_PLACEHOLDER not in dump_text
    assert TEST_PREFIX_SECRET not in dump_text


def test_develop_provider_failures_malformed_results_and_cancellation(tmp_path: Path) -> None:
    store = SQLiteTaskEventStore(tmp_path / "dev_failures.db")
    store.initialize()
    try:
        plan_mock = MockProvider(provider_name="plan_mock")
        no_key = AnthropicProvider(api_key=None)
        auth_fail = AnthropicProvider(
            provider_name="ant_401",
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            transport=lambda req: AnthropicHttpResponse(
                status_code=401,
                body=json.dumps(
                    {"error": {"message": f"bad key {TEST_SECRET_PLACEHOLDER}"}}
                ).encode("utf-8"),
            ),
        )
        malformed = AnthropicProvider(
            provider_name="ant_bad",
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            transport=lambda req: AnthropicHttpResponse(
                status_code=200,
                body=b'{"id":"m1","role":"assistant","stop_reason":"end_turn","content":[{"type":"text","text":"{not-json"}]}',
            ),
        )
        wrong_role = MockProvider(
            provider_name="wrong_role",
            scripted_results=[
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Returned wrong role",
                )
            ],
        )
        bad_rec = MockProvider(
            provider_name="bad_rec",
            scripted_results=[
                AgentResult(
                    role=AgentRole.DEVELOPER,
                    status=ResultStatus.SUCCESS,
                    summary="Tried to jump directly to COMPLETED",
                    recommended_next_state=WorkflowState.COMPLETED,
                )
            ],
        )
        orch = Orchestrator(
            store,
            providers={
                "plan_mock": plan_mock,
                "anthropic": no_key,
                "ant_401": auth_fail,
                "ant_bad": malformed,
                "wrong_role": wrong_role,
                "bad_rec": bad_rec,
            },
        )
        orch.create_task("Fail cases", "Verify failure isolation", task_id="df-1")
        orch.plan_task("df-1", provider_name="plan_mock")
        orch.approve_task("df-1")
        baseline_tokens = orch.get_task_token_usage("df-1").total_tokens

        with pytest.raises(ProviderError, match="explicit provider_name"):
            orch.develop_task("df-1", provider_name="   ")

        with pytest.raises(ProviderAuthenticationError):
            orch.develop_task("df-1", provider_name="anthropic")

        with pytest.raises(ProviderAuthenticationError) as e401:
            orch.develop_task("df-1", provider_name="ant_401")
        assert TEST_SECRET_PLACEHOLDER not in str(e401.value)

        with pytest.raises(ProviderResponseError):
            orch.develop_task("df-1", provider_name="ant_bad")

        with pytest.raises(ProviderError, match="Mismatched agent role"):
            orch.develop_task("df-1", provider_name="wrong_role")

        with pytest.raises(InvalidStateTransitionError):
            orch.develop_task("df-1", provider_name="bad_rec")

        token = CancellationToken()
        token.cancel()
        with pytest.raises(ProviderCancelledError):
            orch.develop_task("df-1", provider_name="plan_mock", cancel_token=token)

        assert orch.get_task("df-1").state == WorkflowState.IMPLEMENTING
        assert orch.get_task_token_usage("df-1").total_tokens == baseline_tokens
        history = orch.get_history("df-1")
        assert any(e.event_type == EventType.AGENT_RESULT_REJECTED for e in history)
        failed_events = [e for e in history if e.event_type == EventType.PROVIDER_FAILED]
        assert len(failed_events) == 4
        assert failed_events[-1].payload["failure"]["error_code"] == "cancelled"
    finally:
        store.close()


def test_cli_develop_failed_status_exits_nonzero_and_keeps_implementing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "dev_cli_fail.db"
    _create_planned_and_approved_task(db_path, "dev-fail", capsys)

    fake_provider = MockProvider(
        provider_name="mock",
        scripted_results=[
            AgentResult(
                role=AgentRole.DEVELOPER,
                status=ResultStatus.FAILED,
                summary="Plan lacked enough detail to propose changes.",
            )
        ],
    )
    monkeypatch.setattr("autofoundry.cli.MockProvider", lambda: fake_provider)

    rc = cli_main(
        ["--db", str(db_path), "--json", "task", "develop", "dev-fail", "--provider", "mock"]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == WorkflowState.IMPLEMENTING.value
    assert out["proposal"]["status"] == ResultStatus.FAILED.value
    assert out["proposal_only"] is True
    assert "review" not in out["next_actions"]
    assert "pause" not in out["next_actions"]
    assert "show" in out["next_actions"]
    assert "history" in out["next_actions"]


def test_develop_plan_approval_edge_cases(tmp_path: Path) -> None:
    store = SQLiteTaskEventStore(tmp_path / "dev_edges.db")
    store.initialize()
    try:
        mock = MockProvider()
        orch = Orchestrator(store, providers={"mock": mock})

        # 1. Pausing IMPLEMENTING -> AWAITING_APPROVAL and resuming via approve preserves plan.
        orch.create_task("Pause resume", "desc", task_id="edge-pause")
        orch.plan_task("edge-pause", provider_name="mock")
        orch.approve_task("edge-pause")
        _t1, _r1, plan1 = orch.develop_task("edge-pause", provider_name="mock")
        orch.transition_task("edge-pause", WorkflowState.AWAITING_APPROVAL)
        orch.approve_task("edge-pause")
        _t2, _r2, plan2 = orch.develop_task("edge-pause", provider_name="mock")
        assert plan2.event_id == plan1.event_id

        # 2. Explicit mismatched planning_request_id must not fall back to an earlier plan.
        orch.create_task("Mismatched req", "desc", task_id="edge-mismatch")
        orch.transition_task("edge-mismatch", WorkflowState.PLANNING)
        orch.record_agent_result(
            "edge-mismatch",
            AgentResult(
                role=AgentRole.ARCHITECT,
                status=ResultStatus.SUCCESS,
                summary="Old plan",
            ),
            provider_metadata={"request_id": "req_old"},
        )
        orch.transition_task(
            "edge-mismatch",
            WorkflowState.AWAITING_APPROVAL,
            payload={"planning_request_id": "req_missing"},
        )
        orch.approve_task("edge-mismatch")
        with pytest.raises(InvalidStateTransitionError, match="no approved Architect plan"):
            orch.develop_task("edge-mismatch", provider_name="mock")

        # 3. A failed planning attempt clears an earlier unapproved plan candidate.
        orch.create_task("Failed supersede", "desc", task_id="edge-fail-sup")
        orch.transition_task("edge-fail-sup", WorkflowState.PLANNING)
        orch.record_agent_result(
            "edge-fail-sup",
            AgentResult(
                role=AgentRole.ARCHITECT,
                status=ResultStatus.SUCCESS,
                summary="Earlier unapproved plan",
            ),
        )
        orch.record_agent_result(
            "edge-fail-sup",
            AgentResult(
                role=AgentRole.ARCHITECT,
                status=ResultStatus.FAILED,
                summary="Later planning failed",
            ),
        )
        orch.transition_task("edge-fail-sup", WorkflowState.AWAITING_APPROVAL)
        orch.approve_task("edge-fail-sup")
        with pytest.raises(InvalidStateTransitionError, match="no approved Architect plan"):
            orch.develop_task("edge-fail-sup", provider_name="mock")
    finally:
        store.close()
