"""Integration tests verifying Orchestrator workflows, restart recovery, and CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from autofoundry import (
    AgentResult,
    AgentRole,
    EventType,
    InvalidStateTransitionError,
    MockProvider,
    Orchestrator,
    ResultStatus,
    SQLiteTaskEventStore,
    WorkflowState,
)
from autofoundry.cli import main as cli_main

pytestmark = pytest.mark.integration


def test_restart_recovery_preserves_state_and_events(tmp_path: Path) -> None:
    db_path = tmp_path / "recovery.db"

    # Process / session 1
    store1 = SQLiteTaskEventStore(db_path)
    store1.initialize()
    orch1 = Orchestrator(store1, providers={"mock": MockProvider()})
    created = orch1.create_task(
        "Implement auth adapter",
        "Design modular provider interface",
        task_id="rec-001",
    )
    orch1.transition_task(created.task_id, WorkflowState.PLANNING, reason="Begin planning")
    orch1.record_agent_result(
        created.task_id,
        AgentResult(
            role=AgentRole.ARCHITECT,
            status=ResultStatus.SUCCESS,
            summary="Architecture plan ready.",
            artifacts=["docs/ARCHITECTURE.md"],
        ),
    )

    with pytest.raises(InvalidStateTransitionError):
        orch1.transition_task(created.task_id, WorkflowState.COMPLETED)

    store1.close()

    # Process / session 2 (clean restart)
    store2 = SQLiteTaskEventStore(db_path)
    store2.initialize()
    orch2 = Orchestrator(store2, providers={"mock": MockProvider()})
    recovered = orch2.get_task("rec-001")
    history = orch2.get_history("rec-001")

    assert recovered.state == WorkflowState.PLANNING
    assert [e.event_type for e in history] == [
        EventType.TASK_CREATED,
        EventType.STATE_TRANSITIONED,
        EventType.AGENT_RESULT_RECORDED,
    ]

    completed = orch2.run_mock_lifecycle("rec-001")
    assert completed.state == WorkflowState.COMPLETED
    assert len(orch2.get_history("rec-001")) > len(history)
    store2.close()


def test_untrusted_invalid_recommendation_does_not_corrupt_state(tmp_path: Path) -> None:
    db_path = tmp_path / "untrusted.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        bad_provider = MockProvider(
            scripted_results=[
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Trying to skip straight to COMPLETED.",
                    recommended_next_state=WorkflowState.COMPLETED,
                )
            ]
        )
        orch = Orchestrator(store, providers={"mock": bad_provider})
        task = orch.create_task("Untrusted output test", "Verify state protection", task_id="u-1")
        orch.transition_task(task.task_id, WorkflowState.PLANNING)

        with pytest.raises(InvalidStateTransitionError):
            orch.execute_provider_step(
                task.task_id,
                AgentRole.ARCHITECT,
                "Plan task",
                apply_transition=True,
            )

        # Task state must remain PLANNING, rejected output audited as AGENT_RESULT_REJECTED.
        persisted = orch.get_task(task.task_id)
        assert persisted.state == WorkflowState.PLANNING
        events = orch.get_history(task.task_id)
        assert any(e.event_type == EventType.AGENT_RESULT_REJECTED for e in events)
        assert not any(e.event_type == EventType.AGENT_RESULT_RECORDED for e in events)
    finally:
        store.close()


def test_retry_exhaustion_halts_mock_lifecycle_in_failed(tmp_path: Path) -> None:
    db_path = tmp_path / "retries.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        always_reject = AgentResult(
            role=AgentRole.REVIEWER,
            status=ResultStatus.CHANGES_REQUESTED,
            summary="Needs another fix.",
            recommended_next_state=WorkflowState.IMPLEMENTING,
        )
        provider = MockProvider(
            scripted_results=[
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Planned",
                    recommended_next_state=WorkflowState.IMPLEMENTING,
                ),
                AgentResult(
                    role=AgentRole.DEVELOPER,
                    status=ResultStatus.SUCCESS,
                    summary="Attempt 1",
                    recommended_next_state=WorkflowState.REVIEWING,
                ),
                always_reject,
                AgentResult(
                    role=AgentRole.DEVELOPER,
                    status=ResultStatus.SUCCESS,
                    summary="Attempt 2",
                    recommended_next_state=WorkflowState.REVIEWING,
                ),
                always_reject,
            ]
        )
        orch = Orchestrator(store, providers={"mock": provider})
        task = orch.create_task("Retry cap test", "Test loop protection", max_retries=1)

        final_task = orch.run_mock_lifecycle(task.task_id)
        assert final_task.state == WorkflowState.FAILED
        assert final_task.retry_count == 1
        events = orch.get_history(task.task_id)
        assert events[-1].event_type == EventType.TASK_FAILED
    finally:
        store.close()


def test_cli_end_to_end_and_subprocess_restart(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "cli.db"

    assert cli_main(["--db", str(db_path), "--json", "doctor"]) == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["status"] == "ok"

    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "create",
                "--task-id",
                "cli-1",
                "--title",
                "CLI Task",
                "--description",
                "Run full CLI path",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["state"] == "PENDING"

    # Invalid transition via CLI must return non-zero exit code
    rc_invalid = cli_main(
        ["--db", str(db_path), "task", "transition", "cli-1", "--to", "COMPLETED"]
    )
    assert rc_invalid == 1
    _ = capsys.readouterr()

    # Subprocess restart reading the exact same SQLite DB file
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "autofoundry.cli",
            "--db",
            str(db_path),
            "--json",
            "task",
            "run-mock",
            "cli-1",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    completed = json.loads(proc.stdout)
    assert completed["state"] == "COMPLETED"

    assert cli_main(["--db", str(db_path), "--json", "task", "history", "cli-1"]) == 0
    history = json.loads(capsys.readouterr().out)
    assert len(history) >= 6
