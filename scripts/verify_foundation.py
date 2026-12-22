"""End-to-end offline foundation verification script (Task E).

Exercises every Milestone 0 capability against a temporary SQLite database:
1. Create a project task and verify initial persistence.
2. Record an explicit agent event.
3. Transition between valid workflow states.
4. Reject an invalid state transition without corrupting state.
5. Close and recreate store + orchestrator to verify restart state recovery.
6. Execute full MockProvider lifecycle to COMPLETED.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from autofoundry import (
    AgentResult,
    AgentRole,
    InvalidStateTransitionError,
    MockProvider,
    Orchestrator,
    ResultStatus,
    SQLiteTaskEventStore,
    WorkflowState,
)


def run_verification() -> None:
    """Run Task E verification assertions in an isolated temp workspace."""
    with tempfile.TemporaryDirectory(prefix="autofoundry_verify_") as tmp:
        db_path = Path(tmp) / "foundation.db"

        # Session 1: Create task, record agent event, valid transition, invalid rejection
        store_one = SQLiteTaskEventStore(db_path)
        store_one.initialize()
        orch_one = Orchestrator(store_one, providers={"mock": MockProvider()})

        created = orch_one.create_task(
            "Verify AUTOFOUNDRY foundation",
            "End-to-end check of deterministic workflow and persistent SQLite event log.",
            task_id="verify-task-001",
        )
        assert created.state == WorkflowState.PENDING

        planning = orch_one.transition_task(
            created.task_id,
            WorkflowState.PLANNING,
            actor="orchestrator",
            reason="Start planning phase",
        )
        assert planning.state == WorkflowState.PLANNING

        orch_one.record_agent_result(
            created.task_id,
            AgentResult(
                role=AgentRole.ARCHITECT,
                status=ResultStatus.SUCCESS,
                summary="Initial plan drafted offline.",
                artifacts=["docs/ARCHITECTURE.md"],
            ),
        )

        # Invalid jump PLANNING -> COMPLETED must be rejected deterministically
        rejected = False
        try:
            orch_one.transition_task(created.task_id, WorkflowState.COMPLETED)
        except InvalidStateTransitionError:
            rejected = True
        assert rejected, "Expected InvalidStateTransitionError for PLANNING -> COMPLETED"
        store_one.close()

        # Session 2: Simulate full application restart with fresh store & orchestrator
        store_two = SQLiteTaskEventStore(db_path)
        store_two.initialize()
        orch_two = Orchestrator(store_two, providers={"mock": MockProvider()})

        recovered = orch_two.get_task("verify-task-001")
        assert recovered.state == WorkflowState.PLANNING
        prior_events = orch_two.get_history("verify-task-001")
        assert len(prior_events) == 3  # task.created + state_transitioned + agent.result_recorded
        assert orch_two.check_task_integrity("verify-task-001").healthy is True

        completed = orch_two.run_mock_lifecycle("verify-task-001")
        assert completed.state == WorkflowState.COMPLETED
        final_events = orch_two.get_history("verify-task-001")
        assert len(final_events) >= 7
        store_report = orch_two.check_store_integrity()
        assert store_report.healthy is True
        assert store_report.corrupted_tasks == 0
        store_two.close()

        print(
            f"OK: Task '{completed.task_id}' verified across restart -> "
            f"state={completed.state.value}, total_events={len(final_events)}"
        )


if __name__ == "__main__":
    run_verification()
