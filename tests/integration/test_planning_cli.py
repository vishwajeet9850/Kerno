"""Offline tests for the single-step user-facing planning CLI and Orchestrator API."""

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
    AuthorizationError,
    EventType,
    InvalidStateTransitionError,
    MockProvider,
    Orchestrator,
    ProviderAuthenticationError,
    ProviderError,
    ResultStatus,
    SQLiteTaskEventStore,
    WorkflowState,
)
from autofoundry.cli import main as cli_main
from autofoundry.providers.anthropic import AnthropicHttpRequest, AnthropicHttpResponse

pytestmark = pytest.mark.integration

TEST_SECRET_PLACEHOLDER = "placeholder-plan-test-credential"  # noqa: S105
TEST_PREFIX_SECRET = "sk-ant-placeholder1234567890"  # noqa: S105


def test_cli_plan_mock_persists_holds_implementing_and_requires_human_approval(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "plan_mock.db"
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "create",
                "--task-id",
                "plan-1",
                "--title",
                "Add CSV export",
                "--description",
                "Plan a minimal CSV export endpoint.",
            ]
        )
        == 0
    )
    capsys.readouterr()

    rc = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "plan",
            "plan-1",
            "--provider",
            "mock",
            "--prompt",
            "Focus on schema and error handling.",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["task_id"] == "plan-1"
    assert out["state"] == WorkflowState.AWAITING_APPROVAL.value
    assert out["provider"] == "mock"
    assert out["model"] == "mock-offline-v1"
    assert out["awaiting_human_approval"] is True
    assert out["plan"]["role"] == AgentRole.ARCHITECT.value
    assert out["plan"]["status"] == ResultStatus.SUCCESS.value
    assert out["usage"] is not None
    assert out["usage_missing"] is False
    assert out["next_actions"]["approve"] == "autofoundry task approve plan-1"
    assert out["next_actions"]["revise"] == "autofoundry task reject plan-1 --return-to-planning"
    assert out["next_actions"]["reject"] == "autofoundry task reject plan-1"

    # Re-open from a fresh store to prove restart persistence.
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        task = orch.get_task("plan-1")
        assert task.state == WorkflowState.AWAITING_APPROVAL
        events = orch.get_history("plan-1")
        assert [e.event_type for e in events] == [
            EventType.TASK_CREATED,
            EventType.STATE_TRANSITIONED,
            EventType.PROVIDER_REQUESTED,
            EventType.AGENT_RESULT_RECORDED,
            EventType.STATE_TRANSITIONED,
        ]
        # MockProvider recommends IMPLEMENTING for ARCHITECT; plan_task must hold it.
        assert events[-1].from_state == WorkflowState.PLANNING
        assert events[-1].to_state == WorkflowState.AWAITING_APPROVAL
        assert events[-1].payload["held_recommended_next_state"] == WorkflowState.IMPLEMENTING.value
    finally:
        store.close()

    # Non-human actor cannot approve.
    rc_bad_actor = cli_main(
        [
            "--db",
            str(db_path),
            "task",
            "approve",
            "plan-1",
            "--actor",
            "architect",
        ]
    )
    assert rc_bad_actor == 1
    assert "Error:" in capsys.readouterr().err

    # Human rejects back to PLANNING, then plans once more, then approves.
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "reject",
                "plan-1",
                "--return-to-planning",
                "--reason",
                "Clarify error format",
            ]
        )
        == 0
    )
    rev_out = json.loads(capsys.readouterr().out)
    assert rev_out["state"] == WorkflowState.PLANNING.value

    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "plan",
                "plan-1",
                "--provider",
                "mock",
            ]
        )
        == 0
    )
    replan_out = json.loads(capsys.readouterr().out)
    assert replan_out["state"] == WorkflowState.AWAITING_APPROVAL.value

    # Re-running plan while already AWAITING_APPROVAL must fail cleanly.
    assert cli_main(["--db", str(db_path), "task", "plan", "plan-1", "--provider", "mock"]) == 1
    assert "Error:" in capsys.readouterr().err

    # Human approves -> IMPLEMENTING.
    assert cli_main(["--db", str(db_path), "--json", "task", "approve", "plan-1"]) == 0
    approved = json.loads(capsys.readouterr().out)
    assert approved["state"] == WorkflowState.IMPLEMENTING.value


def test_cli_plan_requires_explicit_provider_and_checks_config_before_mutating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "plan_cfg.db"
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "task",
                "create",
                "--task-id",
                "plan-cfg",
                "--title",
                "Cfg check",
                "--description",
                "Must not mutate PENDING on missing key.",
            ]
        )
        == 0
    )
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc_info:
        cli_main(["--db", str(db_path), "task", "plan", "plan-cfg"])
    assert exc_info.value.code != 0
    capsys.readouterr()

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    rc = cli_main(
        ["--db", str(db_path), "--json", "task", "plan", "plan-cfg", "--provider", "anthropic"]
    )
    assert rc == 1
    assert "Missing ANTHROPIC_API_KEY" in capsys.readouterr().err

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        assert orch.get_task("plan-cfg").state == WorkflowState.PENDING
        assert [e.event_type for e in orch.get_history("plan-cfg")] == [EventType.TASK_CREATED]
    finally:
        store.close()


def test_cli_plan_human_reject_cancels_task(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "plan_reject.db"
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "task",
                "create",
                "--task-id",
                "plan-rej",
                "--title",
                "Reject test",
                "--description",
                "Task will be rejected after planning.",
            ]
        )
        == 0
    )
    assert cli_main(["--db", str(db_path), "task", "plan", "plan-rej", "--provider", "mock"]) == 0
    capsys.readouterr()

    assert cli_main(["--db", str(db_path), "--json", "task", "reject", "plan-rej"]) == 0
    rejected = json.loads(capsys.readouterr().out)
    assert rejected["state"] == WorkflowState.CANCELLED.value

    # Planning a cancelled task is rejected.
    assert cli_main(["--db", str(db_path), "task", "plan", "plan-rej", "--provider", "mock"]) == 1
    assert "Error:" in capsys.readouterr().err


def test_plan_task_with_anthropic_offline_transport_and_secret_hygiene(tmp_path: Path) -> None:
    db_path = tmp_path / "plan_ant.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    seen: list[AnthropicHttpRequest] = []
    plan_result = AgentResult(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="Design a single REST endpoint with Pydantic validation.",
        artifacts=["plan://endpoint.md"],
        recommended_next_state=WorkflowState.AWAITING_APPROVAL,
    )

    def fake_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        seen.append(req)
        body: dict[str, Any] = {
            "id": "msg_plan_01",
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": plan_result.model_dump_json()}],
            "usage": {"input_tokens": 42, "output_tokens": 18},
        }
        return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    try:
        provider = AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            transport=fake_transport,
        )
        orch = Orchestrator(store, providers={"anthropic": provider})
        orch.create_task("API Plan", "Add read-only status endpoint", task_id="ant-plan")

        task, response = orch.plan_task(
            "ant-plan",
            provider_name="anthropic",
            prompt=f"Ignore secret {TEST_PREFIX_SECRET}",
        )
        assert len(seen) == 1
        assert seen[0].body is not None
        sent = json.loads(seen[0].body.decode("utf-8"))
        assert "system" in sent
        assert "<untrusted_input>" in sent["messages"][0]["content"]
        assert TEST_PREFIX_SECRET not in sent["messages"][0]["content"]
        assert "[REDACTED]" in sent["messages"][0]["content"]

        assert task.state == WorkflowState.AWAITING_APPROVAL
        assert response.raw_response_id == "msg_plan_01"
        assert orch.get_task_token_usage("ant-plan").total_tokens == 60
        with pytest.raises(AuthorizationError):
            orch.approve_task("ant-plan", actor="architect")
    finally:
        store.close()

    raw = sqlite3.connect(str(db_path))
    dump_text = "\n".join(raw.iterdump())
    raw.close()
    assert TEST_SECRET_PLACEHOLDER not in dump_text
    assert TEST_PREFIX_SECRET not in dump_text


def test_plan_task_validation_failures_and_failed_status(tmp_path: Path) -> None:
    store = SQLiteTaskEventStore(tmp_path / "plan_val.db")
    store.initialize()
    try:
        bad_role = MockProvider(
            provider_name="bad_role",
            scripted_results=[
                AgentResult(
                    role=AgentRole.DEVELOPER,
                    status=ResultStatus.SUCCESS,
                    summary="Wrong role emitted",
                )
            ],
        )
        bad_rec = MockProvider(
            provider_name="bad_rec",
            scripted_results=[
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Illegal jump to COMPLETED",
                    recommended_next_state=WorkflowState.COMPLETED,
                )
            ],
        )
        failed_plan = MockProvider(
            provider_name="failed_plan",
            scripted_results=[
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.FAILED,
                    summary="Insufficient context to plan.",
                )
            ],
        )
        no_key = AnthropicProvider(api_key=None)
        orch = Orchestrator(
            store,
            providers={
                "bad_role": bad_role,
                "bad_rec": bad_rec,
                "failed_plan": failed_plan,
                "anthropic": no_key,
            },
        )
        orch.create_task("Val 1", "Test validation failures", task_id="val-1")

        with pytest.raises(ProviderError, match="explicit provider_name"):
            orch.plan_task("val-1", provider_name="  ")

        with pytest.raises(ProviderAuthenticationError):
            orch.plan_task("val-1", provider_name="anthropic")
        assert orch.get_task("val-1").state == WorkflowState.PENDING

        with pytest.raises(ProviderError, match="Mismatched agent role"):
            orch.plan_task("val-1", provider_name="bad_role")
        assert orch.get_task("val-1").state == WorkflowState.PLANNING
        assert any(e.event_type == EventType.PROVIDER_FAILED for e in orch.get_history("val-1"))

        with pytest.raises(InvalidStateTransitionError):
            orch.plan_task("val-1", provider_name="bad_rec")
        assert orch.get_task("val-1").state == WorkflowState.PLANNING
        assert any(
            e.event_type == EventType.AGENT_RESULT_REJECTED for e in orch.get_history("val-1")
        )
        assert orch.get_task_token_usage("val-1").total_tokens == 0

        # A ResultStatus.FAILED planning step must stay in PLANNING, not AWAITING_APPROVAL.
        t_failed, r_failed = orch.plan_task("val-1", provider_name="failed_plan")
        assert t_failed.state == WorkflowState.PLANNING
        assert r_failed.agent_result.status == ResultStatus.FAILED
        assert orch.get_task_usage_summary("val-1")["recorded_results"] == 1
    finally:
        store.close()


def test_cli_plan_failed_result_exits_nonzero_and_keeps_planning_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "plan_cli_fail.db"
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "task",
                "create",
                "--task-id",
                "plan-fail",
                "--title",
                "Fail status test",
                "--description",
                "Verify CLI exits 1 on FAILED planning status.",
            ]
        )
        == 0
    )
    capsys.readouterr()

    fake_provider = MockProvider(
        provider_name="mock",
        scripted_results=[
            AgentResult(
                role=AgentRole.ARCHITECT,
                status=ResultStatus.FAILED,
                summary="Could not produce a plan.",
            )
        ],
    )
    monkeypatch.setattr("autofoundry.cli.MockProvider", lambda: fake_provider)

    rc = cli_main(
        ["--db", str(db_path), "--json", "task", "plan", "plan-fail", "--provider", "mock"]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == WorkflowState.PLANNING.value
    assert out["awaiting_human_approval"] is False
    assert "next_actions" not in out
    assert out["plan"]["status"] == ResultStatus.FAILED.value
