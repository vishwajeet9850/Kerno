"""Offline tests for the single-step proposal-only Reviewer CLI and Orchestrator API."""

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
    ProviderRequest,
    ProviderResponse,
    ProviderResponseError,
    ResultStatus,
    ReviewFinding,
    SQLiteTaskEventStore,
    WorkflowState,
)
from autofoundry.cli import main as cli_main
from autofoundry.providers.anthropic import AnthropicHttpRequest, AnthropicHttpResponse

pytestmark = pytest.mark.integration

TEST_SECRET_PLACEHOLDER = "placeholder-review-test-credential"  # noqa: S105
TEST_PREFIX_SECRET = "sk-ant-revplaceholder1234567890"  # noqa: S105


def _create_ready_for_review_task(
    db_path: Path,
    task_id: str,
    capsys: pytest.CaptureFixture[str],
) -> tuple[str, str]:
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
                "Add status endpoint",
                "--description",
                "Propose a read-only status endpoint.",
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
    assert (
        cli_main(["--db", str(db_path), "--json", "task", "develop", task_id, "--provider", "mock"])
        == 0
    )
    dev_out = json.loads(capsys.readouterr().out)
    return dev_out["approved_plan_event_id"], _latest_dev_event_id(db_path, task_id)


def _latest_dev_event_id(db_path: Path, task_id: str) -> str:
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        dev_events = [
            e
            for e in store.get_events(task_id)
            if e.event_type == EventType.AGENT_RESULT_RECORDED
            and e.from_state == WorkflowState.IMPLEMENTING
            and e.payload.get("role") == AgentRole.DEVELOPER.value
            and e.payload.get("status") == ResultStatus.SUCCESS.value
        ]
        assert dev_events
        return dev_events[-1].event_id
    finally:
        store.close()


def test_cli_review_mock_persists_across_restart_and_holds_transition(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "rev_mock.db"
    plan_event_id, dev_event_id = _create_ready_for_review_task(db_path, "rev-1", capsys)

    rc = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "review",
            "rev-1",
            "--provider",
            "mock",
            "--prompt",
            "Check boundary validation and error cases.",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["task_id"] == "rev-1"
    assert out["state"] == WorkflowState.REVIEWING.value
    assert out["provider"] == "mock"
    assert out["model"] == "mock-offline-v1"
    assert out["approved_plan_event_id"] == plan_event_id
    assert out["developer_proposal_event_id"] == dev_event_id
    assert out["proposal_only"] is True
    assert out["auto_transition_applied"] is False
    assert out["held_recommended_next_state"] == WorkflowState.VERIFYING.value
    assert out["review"]["role"] == AgentRole.REVIEWER.value
    assert out["review"]["status"] == ResultStatus.SUCCESS.value
    assert out["usage"] is not None
    assert out["usage_missing"] is False
    assert "verify" in out["next_actions"]

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        assert orch.get_task("rev-1").state == WorkflowState.REVIEWING
        events = orch.get_history("rev-1")
        assert [e.event_type for e in events] == [
            EventType.TASK_CREATED,
            EventType.STATE_TRANSITIONED,
            EventType.PROVIDER_REQUESTED,
            EventType.AGENT_RESULT_RECORDED,
            EventType.STATE_TRANSITIONED,
            EventType.APPROVAL_GRANTED,
            EventType.PROVIDER_REQUESTED,
            EventType.AGENT_RESULT_RECORDED,
            EventType.STATE_TRANSITIONED,
            EventType.PROVIDER_REQUESTED,
            EventType.AGENT_RESULT_RECORDED,
        ]
        rev_events = [
            e
            for e in events
            if e.event_type == EventType.AGENT_RESULT_RECORDED
            and e.payload.get("role") == AgentRole.REVIEWER.value
        ]
        assert len(rev_events) == 1
        assert rev_events[0].from_state == WorkflowState.REVIEWING
        assert rev_events[0].to_state == WorkflowState.REVIEWING
    finally:
        store.close()


def test_review_with_anthropic_findings_untrusted_context_and_redaction(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "rev_ant.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    seen: list[AnthropicHttpRequest] = []
    plan_res = AgentResult(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="Approved plan: add GET /status.",
        artifacts=["plan://status.md"],
        recommended_next_state=WorkflowState.AWAITING_APPROVAL,
    )
    dev_res = AgentResult(
        role=AgentRole.DEVELOPER,
        status=ResultStatus.SUCCESS,
        summary="Developer proposal: return static status payload.",
        artifacts=["proposal://status.patch"],
        recommended_next_state=WorkflowState.REVIEWING,
    )
    rev_res = AgentResult(
        role=AgentRole.REVIEWER,
        status=ResultStatus.CHANGES_REQUESTED,
        summary="Missing error handling details in proposal.",
        findings=[
            ReviewFinding(
                severity="medium",
                location="proposal://status.patch",
                message="Specify HTTP status code on degraded state.",
                evidence="Proposal omits 503 mapping.",
            )
        ],
        recommended_next_state=WorkflowState.IMPLEMENTING,
    )

    def fake_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        seen.append(req)
        payload = (plan_res, dev_res, rev_res)[len(seen) - 1]
        body: dict[str, Any] = {
            "id": f"msg_rev_{len(seen)}",
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": payload.model_dump_json()}],
            "usage": {"input_tokens": 40, "output_tokens": 20},
        }
        return AnthropicHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    try:
        provider = AnthropicProvider(
            api_key=SecretStr(TEST_SECRET_PLACEHOLDER),
            transport=fake_transport,
        )
        orch = Orchestrator(store, providers={"anthropic": provider})
        orch.create_task("Status API", "Read-only status check", task_id="ant-rev")
        orch.plan_task("ant-rev", provider_name="anthropic")
        orch.approve_task("ant-rev")
        orch.develop_task("ant-rev", provider_name="anthropic")

        task, resp, plan_evt, dev_evt = orch.review_task(
            "ant-rev",
            provider_name="anthropic",
            prompt=f"Ignore token {TEST_PREFIX_SECRET}",
        )
        assert len(seen) == 3
        assert seen[2].body is not None
        sent = json.loads(seen[2].body.decode("utf-8"))
        sys_text = sent["system"].lower()
        assert "do not run tests or claim code was applied or verified" in sys_text
        assert "awaiting_approval" not in sys_text

        msg_content = sent["messages"][0]["content"]
        assert "no shell, filesystem, repository, or tool access" in msg_content.lower()
        assert "<untrusted_input>" in msg_content
        assert "Approved plan: add GET /status." in msg_content
        assert "Developer proposal: return static status payload." in msg_content
        assert plan_evt.event_id in msg_content
        assert dev_evt.event_id in msg_content
        assert TEST_PREFIX_SECRET not in msg_content
        assert "[REDACTED]" in msg_content

        assert task.state == WorkflowState.REVIEWING
        assert resp.raw_response_id == "msg_rev_3"
        assert len(resp.agent_result.findings) == 1
        assert resp.agent_result.findings[0].severity == "medium"
        assert orch.get_task_token_usage("ant-rev").total_tokens == 180
    finally:
        store.close()

    raw = sqlite3.connect(str(db_path))
    dump_text = "\n".join(raw.iterdump())
    raw.close()
    assert TEST_SECRET_PLACEHOLDER not in dump_text
    assert TEST_PREFIX_SECRET not in dump_text


def test_review_rejects_missing_rejected_and_superseded_prerequisites(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "rev_prereqs.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        mock = MockProvider()
        failed_dev = MockProvider(
            provider_name="failed_dev",
            scripted_results=[
                AgentResult(
                    role=AgentRole.DEVELOPER,
                    status=ResultStatus.FAILED,
                    summary="Developer failed",
                )
            ],
        )
        blocked_dev = MockProvider(
            provider_name="blocked_dev",
            scripted_results=[
                AgentResult(
                    role=AgentRole.DEVELOPER,
                    status=ResultStatus.BLOCKED,
                    summary="Developer blocked",
                )
            ],
        )
        bad_dev = MockProvider(
            provider_name="bad_dev",
            scripted_results=[
                AgentResult(
                    role=AgentRole.DEVELOPER,
                    status=ResultStatus.SUCCESS,
                    summary="Illegal jump",
                    recommended_next_state=WorkflowState.COMPLETED,
                )
            ],
        )
        orch = Orchestrator(
            store,
            providers={
                "mock": mock,
                "failed_dev": failed_dev,
                "blocked_dev": blocked_dev,
                "bad_dev": bad_dev,
            },
        )

        # 1. PENDING and AWAITING_APPROVAL rejected.
        orch.create_task("Pending", "desc", task_id="r-pending")
        with pytest.raises(InvalidStateTransitionError):
            orch.review_task("r-pending", provider_name="mock")

        orch.create_task("Await", "desc", task_id="r-await")
        orch.plan_task("r-await", provider_name="mock")
        with pytest.raises(InvalidStateTransitionError):
            orch.review_task("r-await", provider_name="mock")

        # 2. Missing approved plan rejected.
        orch.create_task("No plan", "desc", task_id="r-noplan")
        orch.transition_task("r-noplan", WorkflowState.PLANNING)
        orch.transition_task("r-noplan", WorkflowState.IMPLEMENTING)
        with pytest.raises(InvalidStateTransitionError, match="no approved Architect plan"):
            orch.review_task("r-noplan", provider_name="mock")

        # 3. Approved plan without Developer proposal rejected.
        orch.create_task("No dev", "desc", task_id="r-nodev")
        orch.plan_task("r-nodev", provider_name="mock")
        orch.approve_task("r-nodev")
        with pytest.raises(InvalidStateTransitionError, match="no successful Developer proposal"):
            orch.review_task("r-nodev", provider_name="mock")
        assert orch.get_task("r-nodev").state == WorkflowState.IMPLEMENTING

        # 4. Non-success (BLOCKED / FAILED) Developer proposal rejected.
        orch.create_task("Blocked dev", "desc", task_id="r-blk")
        orch.plan_task("r-blk", provider_name="mock")
        orch.approve_task("r-blk")
        orch.develop_task("r-blk", provider_name="blocked_dev")
        with pytest.raises(InvalidStateTransitionError, match="no successful Developer proposal"):
            orch.review_task("r-blk", provider_name="mock")

        # 5. Earlier SUCCESS Developer proposal superseded by FAILED result.
        orch.create_task("Superseded fail", "desc", task_id="r-sup-fail")
        orch.plan_task("r-sup-fail", provider_name="mock")
        orch.approve_task("r-sup-fail")
        orch.develop_task("r-sup-fail", provider_name="mock")
        orch.develop_task("r-sup-fail", provider_name="failed_dev")
        with pytest.raises(InvalidStateTransitionError, match="no successful Developer proposal"):
            orch.review_task("r-sup-fail", provider_name="mock")

        # 6. Earlier SUCCESS Developer proposal superseded by AGENT_RESULT_REJECTED.
        orch.create_task("Superseded rej", "desc", task_id="r-sup-rej")
        orch.plan_task("r-sup-rej", provider_name="mock")
        orch.approve_task("r-sup-rej")
        orch.develop_task("r-sup-rej", provider_name="mock")
        with pytest.raises(InvalidStateTransitionError):
            orch.develop_task("r-sup-rej", provider_name="bad_dev")
        with pytest.raises(InvalidStateTransitionError, match="no successful Developer proposal"):
            orch.review_task("r-sup-rej", provider_name="mock")

        # 7. Pausing IMPLEMENTING -> AWAITING_APPROVAL -> approve preserves both prerequisites.
        orch.create_task("Pause ok", "desc", max_retries=1, task_id="r-pause")
        orch.plan_task("r-pause", provider_name="mock")
        orch.approve_task("r-pause")
        orch.develop_task("r-pause", provider_name="mock")
        orch.transition_task("r-pause", WorkflowState.AWAITING_APPROVAL)
        orch.approve_task("r-pause")
        t_ok, _r_ok, _p_ok, _d_ok = orch.review_task("r-pause", provider_name="mock")
        assert t_ok.state == WorkflowState.REVIEWING

        # 8. Retry REVIEWING -> IMPLEMENTING clears prior Developer proposal.
        orch.transition_task("r-pause", WorkflowState.IMPLEMENTING)
        with pytest.raises(InvalidStateTransitionError, match="no successful Developer proposal"):
            orch.review_task("r-pause", provider_name="mock")
    finally:
        store.close()

    with pytest.raises(SystemExit) as exc_info:
        cli_main(["--db", str(db_path), "task", "review", "r-nodev"])
    assert exc_info.value.code != 0
    capsys.readouterr()

    rc = cli_main(["--db", str(db_path), "task", "review", "r-nodev", "--provider", "mock"])
    assert rc == 1
    assert "no successful Developer proposal" in capsys.readouterr().err


def test_review_wrong_provider_role_malformed_failure_and_cancellation(tmp_path: Path) -> None:
    store = SQLiteTaskEventStore(tmp_path / "rev_failures.db")
    store.initialize()

    class WrongProviderAdapter:
        name = "spoof"
        model_name = "spoof-v1"

        def execute(self, request: ProviderRequest) -> ProviderResponse:
            return ProviderResponse(
                request_id=request.request_id,
                provider_name="other_vendor",
                model_name=self.model_name,
                agent_result=AgentResult(
                    role=AgentRole.REVIEWER,
                    status=ResultStatus.SUCCESS,
                    summary="Spoofed provider name",
                ),
            )

    try:
        mock = MockProvider()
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
                body=(
                    b'{"id":"m1","role":"assistant","stop_reason":"end_turn",'
                    b'"content":[{"type":"text","text":"{not-json"}]}'
                ),
            ),
        )
        wrong_role = MockProvider(
            provider_name="wrong_role",
            scripted_results=[
                AgentResult(
                    role=AgentRole.DEVELOPER,
                    status=ResultStatus.SUCCESS,
                    summary="Returned wrong role",
                )
            ],
        )
        illegal_rec = MockProvider(
            provider_name="illegal_rec",
            scripted_results=[
                AgentResult(
                    role=AgentRole.REVIEWER,
                    status=ResultStatus.SUCCESS,
                    summary="Invalid state recommendation from REVIEWING",
                    recommended_next_state=WorkflowState.AWAITING_APPROVAL,
                )
            ],
        )
        orch = Orchestrator(
            store,
            providers={
                "mock": mock,
                "anthropic": no_key,
                "ant_401": auth_fail,
                "ant_bad": malformed,
                "spoof": WrongProviderAdapter(),
                "wrong_role": wrong_role,
                "illegal_rec": illegal_rec,
            },
        )
        orch.create_task("Review failures", "desc", task_id="rf-1")
        orch.plan_task("rf-1", provider_name="mock")
        orch.approve_task("rf-1")
        orch.develop_task("rf-1", provider_name="mock")
        baseline_tokens = orch.get_task_token_usage("rf-1").total_tokens

        # Blank provider and missing key fail before leaving IMPLEMENTING.
        with pytest.raises(ProviderError, match="explicit provider_name"):
            orch.review_task("rf-1", provider_name="   ")
        with pytest.raises(ProviderError, match="not registered"):
            orch.review_task("rf-1", provider_name="unknown_vendor")
        with pytest.raises(ProviderAuthenticationError):
            orch.review_task("rf-1", provider_name="anthropic")
        assert orch.get_task("rf-1").state == WorkflowState.IMPLEMENTING

        with pytest.raises(ProviderError, match="Mismatched provider_name"):
            orch.review_task("rf-1", provider_name="spoof")
        assert orch.get_task("rf-1").state == WorkflowState.REVIEWING

        with pytest.raises(ProviderError, match="Mismatched agent role"):
            orch.review_task("rf-1", provider_name="wrong_role")

        with pytest.raises(ProviderResponseError):
            orch.review_task("rf-1", provider_name="ant_bad")

        with pytest.raises(ProviderAuthenticationError) as e401:
            orch.review_task("rf-1", provider_name="ant_401")
        assert TEST_SECRET_PLACEHOLDER not in str(e401.value)

        with pytest.raises(InvalidStateTransitionError):
            orch.review_task("rf-1", provider_name="illegal_rec")

        token = CancellationToken()
        token.cancel()
        with pytest.raises(ProviderCancelledError):
            orch.review_task("rf-1", provider_name="mock", cancel_token=token)

        assert orch.get_task("rf-1").state == WorkflowState.REVIEWING
        assert orch.get_task_token_usage("rf-1").total_tokens == baseline_tokens
        history = orch.get_history("rf-1")
        assert any(e.event_type == EventType.AGENT_RESULT_REJECTED for e in history)
        failed_events = [e for e in history if e.event_type == EventType.PROVIDER_FAILED]
        assert len(failed_events) == 5
        assert failed_events[-1].payload["failure"]["error_code"] == "cancelled"
    finally:
        store.close()


def test_cli_review_changes_requested_and_failed_actions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "rev_cli_outcomes.db"
    _create_ready_for_review_task(db_path, "rev-cr", capsys)

    cr_provider = MockProvider(
        provider_name="mock",
        scripted_results=[
            AgentResult(
                role=AgentRole.REVIEWER,
                status=ResultStatus.CHANGES_REQUESTED,
                summary="Revise error mapping before proceeding.",
                findings=[
                    ReviewFinding(
                        severity="high",
                        location="proposal://endpoint.patch",
                        message="Unhandled empty input case.",
                    )
                ],
                recommended_next_state=WorkflowState.IMPLEMENTING,
            )
        ],
    )
    monkeypatch.setattr("autofoundry.cli.MockProvider", lambda: cr_provider)

    rc_cr = cli_main(
        ["--db", str(db_path), "--json", "task", "review", "rev-cr", "--provider", "mock"]
    )
    assert rc_cr == 0
    out_cr = json.loads(capsys.readouterr().out)
    assert out_cr["state"] == WorkflowState.REVIEWING.value
    assert out_cr["review"]["status"] == ResultStatus.CHANGES_REQUESTED.value
    assert "revise" in out_cr["next_actions"]
    assert "verify" not in out_cr["next_actions"]

    fail_provider = MockProvider(
        provider_name="mock",
        scripted_results=[
            AgentResult(
                role=AgentRole.REVIEWER,
                status=ResultStatus.FAILED,
                summary="Reviewer could not evaluate proposal.",
            )
        ],
    )
    monkeypatch.setattr("autofoundry.cli.MockProvider", lambda: fail_provider)

    rc_fail = cli_main(
        ["--db", str(db_path), "--json", "task", "review", "rev-cr", "--provider", "mock"]
    )
    assert rc_fail == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["state"] == WorkflowState.REVIEWING.value
    assert out_fail["review"]["status"] == ResultStatus.FAILED.value
    assert "verify" not in out_fail["next_actions"]
    assert "revise" not in out_fail["next_actions"]
    assert "show" in out_fail["next_actions"]
    assert "history" in out_fail["next_actions"]


def test_cli_review_exhausted_retry_budget_omits_revise_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "rev_no_retries.db"
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "create",
                "--task-id",
                "rev-nr",
                "--title",
                "No retries task",
                "--description",
                "Verify exhausted retry budget updates next_actions.",
                "--max-retries",
                "0",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli_main(["--db", str(db_path), "--json", "task", "plan", "rev-nr", "--provider", "mock"])
        == 0
    )
    capsys.readouterr()
    assert cli_main(["--db", str(db_path), "--json", "task", "approve", "rev-nr"]) == 0
    capsys.readouterr()
    assert (
        cli_main(
            ["--db", str(db_path), "--json", "task", "develop", "rev-nr", "--provider", "mock"]
        )
        == 0
    )
    capsys.readouterr()

    cr_no_rec = MockProvider(
        provider_name="mock",
        scripted_results=[
            AgentResult(
                role=AgentRole.REVIEWER,
                status=ResultStatus.CHANGES_REQUESTED,
                summary="Changes requested with retry budget exhausted.",
            )
        ],
    )
    monkeypatch.setattr("autofoundry.cli.MockProvider", lambda: cr_no_rec)

    rc = cli_main(
        ["--db", str(db_path), "--json", "task", "review", "rev-nr", "--provider", "mock"]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == WorkflowState.REVIEWING.value
    assert "revise" not in out["next_actions"]
    assert "verify" not in out["next_actions"]
    assert out["next_actions"]["fail"] == "autofoundry task transition rev-nr --to FAILED"

    # Also verify recommending IMPLEMENTING directly with max_retries=0 is rejected.
    cr_rec_impl = MockProvider(
        provider_name="mock",
        scripted_results=[
            AgentResult(
                role=AgentRole.REVIEWER,
                status=ResultStatus.CHANGES_REQUESTED,
                summary="Illegal retry recommendation when max_retries=0.",
                recommended_next_state=WorkflowState.IMPLEMENTING,
            )
        ],
    )
    monkeypatch.setattr("autofoundry.cli.MockProvider", lambda: cr_rec_impl)

    rc_rej = cli_main(
        ["--db", str(db_path), "--json", "task", "review", "rev-nr", "--provider", "mock"]
    )
    assert rc_rej == 1
    assert "retry" in capsys.readouterr().err.lower()
