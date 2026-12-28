"""Offline tests for M1-B read-only projection-vs-event-log integrity checks."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from kerno import (
    AgentResult,
    AgentRole,
    EventType,
    MockProvider,
    Orchestrator,
    ResultStatus,
    SQLiteTaskEventStore,
    TaskEvent,
    TaskNotFoundError,
    TaskRecord,
    VerificationCheck,
    VerificationCheckEvidence,
    VerificationResultPayload,
    WorkflowState,
)
from kerno.cli import main as cli_main
from kerno.models import utc_now

pytestmark = pytest.mark.integration


def test_integrity_check_healthy_task_retry_editable_fields_and_restart(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "int_healthy.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store, providers={"mock": MockProvider()})
        orch.create_task("Healthy task", "End-to-end check", max_retries=2, task_id="ok-1")
        orch.plan_task("ok-1", provider_name="mock")
        orch.approve_task("ok-1")
        orch.develop_task("ok-1", provider_name="mock")
        orch.review_task("ok-1", provider_name="mock")
        # Perform a legitimate retry REVIEWING -> IMPLEMENTING (retry_count = 1).
        orch.transition_task("ok-1", WorkflowState.IMPLEMENTING)
        orch.develop_task("ok-1", provider_name="mock")
        orch.review_task("ok-1", provider_name="mock")
        orch.transition_task("ok-1", WorkflowState.VERIFYING)
        orch.record_agent_result(
            "ok-1",
            AgentResult(
                role=AgentRole.VERIFIER,
                status=ResultStatus.SUCCESS,
                summary="Verified offline",
                recommended_next_state=WorkflowState.COMPLETED,
            ),
            apply_recommended_transition=True,
        )

        # Legitimate editable-field update (AUD-022) must NOT trigger drift.
        current = orch.get_task("ok-1")
        edited = current.model_copy(
            update={
                "title": "Edited healthy task",
                "description": "Updated description",
                "max_retries": 3,
                "metadata": {"note": "updated"},
                "updated_at": utc_now(),
            }
        )
        store.update_task_and_append_event(
            edited,
            TaskEvent(
                event_id="evt_edit_note",
                task_id="ok-1",
                event_type=EventType.AGENT_RESULT_RECORDED,
                from_state=WorkflowState.COMPLETED,
                to_state=WorkflowState.COMPLETED,
                actor="human",
                payload={"note": "metadata updated"},
                created_at=edited.updated_at,
            ),
            expected_task=current,
        )
    finally:
        store.close()

    # Restart with a fresh store & orchestrator.
    store2 = SQLiteTaskEventStore(db_path)
    store2.initialize()
    try:
        orch2 = Orchestrator(store2)
        report = orch2.check_task_integrity("ok-1")
        assert report.healthy is True
        assert report.stored_state == WorkflowState.COMPLETED
        assert report.derived_state == WorkflowState.COMPLETED
        assert report.stored_retry_count == 1
        assert report.derived_retry_count == 1
        assert report.issues == []

        store_rep = orch2.check_store_integrity()
        assert store_rep.healthy is True
        assert store_rep.checked_tasks == 1
        assert store_rep.healthy_tasks == 1
        assert store_rep.corrupted_tasks == 0
    finally:
        store2.close()

    assert cli_main(["--db", str(db_path), "--json", "task", "integrity"]) == 0
    cli_store = json.loads(capsys.readouterr().out)
    assert cli_store["healthy"] is True

    assert cli_main(["--db", str(db_path), "--json", "task", "integrity", "ok-1"]) == 0
    cli_task = json.loads(capsys.readouterr().out)
    assert cli_task["healthy"] is True


def test_integrity_check_detects_corrupted_projection_without_repairing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "int_corrupt.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store, providers={"mock": MockProvider()})
        orch.create_task("Healthy sibling", "Unmodified", task_id="clean-1")
        orch.create_task("Corrupt me", "Will be tampered", max_retries=1, task_id="bad-1")
        orch.transition_task("bad-1", WorkflowState.PLANNING)
        orch.transition_task("bad-1", WorkflowState.IMPLEMENTING)
        events_before = len(orch.get_history("bad-1"))
    finally:
        store.close()

    # Deliberately tamper with the materialized projection row directly in SQLite.
    raw = sqlite3.connect(str(db_path))
    raw.execute(
        """
        UPDATE tasks
           SET state = 'COMPLETED',
               retry_count = 5,
               created_at = '2020-01-01T00:00:00+00:00',
               updated_at = '2019-12-31T00:00:00+00:00'
         WHERE task_id = 'bad-1'
        """
    )
    raw.commit()
    raw.close()

    store2 = SQLiteTaskEventStore(db_path)
    store2.initialize()
    try:
        orch2 = Orchestrator(store2)
        bad_report = orch2.check_task_integrity("bad-1")
        assert bad_report.healthy is False
        assert bad_report.stored_state == WorkflowState.COMPLETED
        assert bad_report.derived_state == WorkflowState.IMPLEMENTING
        assert bad_report.stored_retry_count == 5
        assert bad_report.derived_retry_count == 0
        codes = {issue.code for issue in bad_report.issues}
        assert {
            "state_mismatch",
            "retry_count_mismatch",
            "retry_count_exceeds_max_retries",
            "created_at_mismatch",
            "updated_at_before_last_transition",
            "updated_at_before_created_at",
        }.issubset(codes)

        # Must NOT have silently repaired the task or altered the event log.
        still_bad = orch2.get_task("bad-1")
        assert still_bad.state == WorkflowState.COMPLETED
        assert still_bad.retry_count == 5
        assert len(orch2.get_history("bad-1")) == events_before

        store_report = orch2.check_store_integrity()
        assert store_report.healthy is False
        assert store_report.checked_tasks == 2
        assert store_report.healthy_tasks == 1
        assert store_report.corrupted_tasks == 1

        with pytest.raises(TaskNotFoundError):
            orch2.check_task_integrity("missing-id")
    finally:
        store2.close()

    assert cli_main(["--db", str(db_path), "--json", "task", "integrity"]) == 1
    out_all = json.loads(capsys.readouterr().out)
    assert out_all["healthy"] is False
    assert out_all["corrupted_tasks"] == 1

    assert cli_main(["--db", str(db_path), "--json", "task", "integrity", "bad-1"]) == 1
    out_one = json.loads(capsys.readouterr().out)
    assert out_one["healthy"] is False
    assert out_one["task_id"] == "bad-1"


def test_integrity_check_detects_event_ordering_and_chain_anomalies() -> None:
    t0 = utc_now()
    t1 = t0 + timedelta(seconds=1)
    t2 = t0 + timedelta(seconds=2)

    class StaticStore:
        def __init__(self, task: TaskRecord, events: list[TaskEvent]) -> None:
            self._task = task
            self._events = events

        def get_task(self, task_id: str) -> TaskRecord | None:
            return self._task if task_id == self._task.task_id else None

        def list_tasks(self, state: WorkflowState | None = None) -> list[TaskRecord]:
            return [self._task]

        def get_events(self, task_id: str) -> list[TaskEvent]:
            return list(self._events)

    # 1. Missing events
    base_task = TaskRecord(
        task_id="t-empty",
        title="Empty",
        description="desc",
        created_at=t0,
        updated_at=t0,
    )
    rep_empty = Orchestrator(StaticStore(base_task, [])).check_task_integrity("t-empty")  # type: ignore[arg-type]
    assert rep_empty.healthy is False
    assert [i.code for i in rep_empty.issues] == ["event_history_missing"]

    # 2. Bad initial event, duplicate task.created, bad sequence_id, out-of-order timestamp,
    #    invalid transition, state-chain mismatch, and retry_count payload mismatch.
    task = TaskRecord(
        task_id="t-anom",
        title="Anom",
        description="desc",
        state=WorkflowState.IMPLEMENTING,
        retry_count=0,
        max_retries=2,
        created_at=t0,
        updated_at=t2,
    )
    bad_events = [
        TaskEvent(
            sequence_id=5,
            event_id="e1",
            task_id="t-anom",
            event_type=EventType.STATE_TRANSITIONED,
            from_state=WorkflowState.PENDING,
            to_state=WorkflowState.PLANNING,
            actor="orch",
            created_at=t0,
        ),
        TaskEvent(
            sequence_id=4,  # non-increasing sequence_id
            event_id="e2",
            task_id="t-anom",
            event_type=EventType.TASK_CREATED,  # duplicate/misplaced
            from_state=None,
            to_state=WorkflowState.PENDING,
            actor="human",
            created_at=t0 - timedelta(seconds=5),  # backwards timestamp
        ),
        TaskEvent(
            sequence_id=6,
            event_id="e3",
            task_id="t-anom",
            event_type=EventType.STATE_TRANSITIONED,
            from_state=WorkflowState.PENDING,  # mismatches derived PLANNING
            to_state=WorkflowState.COMPLETED,  # invalid transition
            actor="orch",
            payload={"retry_count": 9},  # mismatches derived 0
            created_at=t2,
        ),
    ]
    rep_anom = Orchestrator(StaticStore(task, bad_events)).check_task_integrity("t-anom")  # type: ignore[arg-type]
    assert rep_anom.healthy is False
    codes = {i.code for i in rep_anom.issues}
    assert {
        "initial_event_invalid",
        "sequence_order_invalid",
        "event_timestamp_out_of_order",
        "duplicate_task_created",
        "event_state_chain_mismatch",
        "invalid_transition_in_history",
        "event_retry_count_mismatch",
        "state_mismatch",
    }.issubset(codes)

    # 3. PROVIDER_FAILED with (None, None) from ConcurrentModificationError is allowed.
    ok_task = TaskRecord(
        task_id="t-pf",
        title="PF",
        description="desc",
        state=WorkflowState.PLANNING,
        retry_count=0,
        max_retries=2,
        created_at=t0,
        updated_at=t1,
    )
    ok_events = [
        TaskEvent(
            sequence_id=1,
            event_id="p1",
            task_id="t-pf",
            event_type=EventType.TASK_CREATED,
            from_state=None,
            to_state=WorkflowState.PENDING,
            actor="human",
            created_at=t0,
        ),
        TaskEvent(
            sequence_id=2,
            event_id="p2",
            task_id="t-pf",
            event_type=EventType.STATE_TRANSITIONED,
            from_state=WorkflowState.PENDING,
            to_state=WorkflowState.PLANNING,
            actor="orchestrator",
            payload={"retry_count": 0},
            created_at=t1,
        ),
        TaskEvent(
            sequence_id=3,
            event_id="p3",
            task_id="t-pf",
            event_type=EventType.PROVIDER_FAILED,
            from_state=None,
            to_state=None,
            actor="mock:mock-offline-v1",
            payload={"dispatched_from_state": "PENDING"},
            created_at=t2,
        ),
    ]
    rep_ok = Orchestrator(StaticStore(ok_task, ok_events)).check_task_integrity("t-pf")  # type: ignore[arg-type]
    assert rep_ok.healthy is True

    # 4. Semantic approval/rejection/task.failed checks, bool retry_count, half-null
    #    non-transition events, and naive-vs-aware timestamps must all be reported cleanly.
    sem_task = TaskRecord(
        task_id="t-sem",
        title="Semantic",
        description="desc",
        state=WorkflowState.FAILED,
        retry_count=0,
        max_retries=2,
        created_at=t0.replace(tzinfo=None),  # naive vs aware event
        updated_at=t2,
    )
    sem_events = [
        TaskEvent(
            sequence_id=1,
            event_id="s1",
            task_id="t-sem",
            event_type=EventType.TASK_CREATED,
            from_state=None,
            to_state=WorkflowState.PENDING,
            actor="human",
            created_at=t0,
        ),
        TaskEvent(
            sequence_id=2,
            event_id="s2",
            task_id="t-sem",
            event_type=EventType.STATE_TRANSITIONED,
            from_state=WorkflowState.PENDING,
            to_state=WorkflowState.PLANNING,
            actor="orchestrator",
            payload={"retry_count": False},  # bool must be rejected
            created_at=t1,
        ),
        TaskEvent(
            sequence_id=3,
            event_id="s3",
            task_id="t-sem",
            event_type=EventType.APPROVAL_GRANTED,  # must originate from AWAITING_APPROVAL
            from_state=WorkflowState.PLANNING,
            to_state=WorkflowState.IMPLEMENTING,
            actor="human",
            created_at=t1,
        ),
        TaskEvent(
            sequence_id=4,
            event_id="s4",
            task_id="t-sem",
            event_type=EventType.AGENT_RESULT_RECORDED,  # (None, None) disallowed here
            from_state=None,
            to_state=None,
            actor="mock:v1",
            created_at=t1,
        ),
        TaskEvent(
            sequence_id=5,
            event_id="s5",
            task_id="t-sem",
            event_type=EventType.TASK_FAILED,  # must target FAILED
            from_state=WorkflowState.IMPLEMENTING,
            to_state=WorkflowState.AWAITING_APPROVAL,
            actor="orchestrator",
            created_at=t2,
        ),
        TaskEvent(
            sequence_id=6,
            event_id="s6",
            task_id="t-sem",
            event_type=EventType.APPROVAL_REJECTED,  # must target PLANNING or CANCELLED
            from_state=WorkflowState.AWAITING_APPROVAL,
            to_state=WorkflowState.IMPLEMENTING,
            actor="human",
            created_at=t2,
        ),
    ]
    rep_sem = Orchestrator(StaticStore(sem_task, sem_events)).check_task_integrity("t-sem")  # type: ignore[arg-type]
    assert rep_sem.healthy is False
    sem_codes = {i.code for i in rep_sem.issues}
    assert {
        "event_retry_count_mismatch",
        "invalid_transition_in_history",
        "event_state_chain_mismatch",
        "timestamp_timezone_mismatch",
    }.issubset(sem_codes)
    # Specifically verify all 3 semantic transition issues fired.
    invalid_msgs = [i.message for i in rep_sem.issues if i.code == "invalid_transition_in_history"]
    assert any("approval_granted" in m for m in invalid_msgs)
    assert any("task.failed" in m for m in invalid_msgs)
    assert any("approval_rejected" in m for m in invalid_msgs)


def test_cli_integrity_missing_db_does_not_create_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_db = tmp_path / "does_not_exist.db"
    rc = cli_main(["--db", str(missing_db), "task", "integrity"])
    assert rc == 1
    assert "does not exist" in capsys.readouterr().err
    assert not missing_db.exists()


def _valid_verification_payload() -> VerificationResultPayload:
    return VerificationResultPayload(
        verification_id="ver-int-1",
        image="kerno-test-runner:local",
        user="65534:65534",
        worktree_branch="kerno/ver-ok",
        head_commit="abc123",
        passed=True,
        timed_out=False,
        total_duration_seconds=0.4,
        checks=[
            VerificationCheckEvidence(
                check=VerificationCheck.PYTEST,
                command=["python", "-m", "pytest", "-p", "no:cacheprovider"],
                status="passed",
                exit_code=0,
                passed=True,
                timed_out=False,
                duration_seconds=0.4,
                stdout_excerpt="1 passed\n",
                stderr_excerpt="",
                message="Passed.",
            )
        ],
        summary="1/1 verification checks passed.",
    )


def test_integrity_check_accepts_healthy_verification_event_and_flags_corruption(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "int_verify.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        orch.create_task("Healthy verify", "Record verification event", task_id="ver-ok")
        orch.transition_task("ver-ok", WorkflowState.PLANNING)
        orch.transition_task("ver-ok", WorkflowState.IMPLEMENTING)
        orch.transition_task("ver-ok", WorkflowState.REVIEWING)
        orch.transition_task("ver-ok", WorkflowState.VERIFYING)
        task = orch.get_task("ver-ok")
        orch.record_verification_result(
            "ver-ok",
            _valid_verification_payload(),
            expected_state=task.state,
            expected_retry_count=task.retry_count,
        )

        report = orch.check_task_integrity("ver-ok")
        assert report.healthy is True
        assert report.issues == []
        store_report = orch.check_store_integrity()
        assert store_report.healthy is True
        assert store_report.checked_tasks == 1
    finally:
        store.close()

    # StaticStore checks for corrupted payload, wrong actor, and non-VERIFYING states.
    t0 = utc_now()
    t1 = t0 + timedelta(seconds=1)
    t2 = t0 + timedelta(seconds=2)

    class StaticStore:
        def __init__(self, task_rec: TaskRecord, events: list[TaskEvent]) -> None:
            self._task = task_rec
            self._events = events

        def get_task(self, task_id: str) -> TaskRecord | None:
            return self._task if task_id == self._task.task_id else None

        def list_tasks(self, state: WorkflowState | None = None) -> list[TaskRecord]:
            return [self._task]

        def get_events(self, task_id: str) -> list[TaskEvent]:
            return list(self._events)

    base_task = TaskRecord(
        task_id="t-vbad",
        title="Bad verify",
        description="Corrupted verification event",
        state=WorkflowState.VERIFYING,
        created_at=t0,
        updated_at=t2,
    )
    prefix = [
        TaskEvent(
            sequence_id=1,
            event_id="v1",
            task_id="t-vbad",
            event_type=EventType.TASK_CREATED,
            from_state=None,
            to_state=WorkflowState.PENDING,
            actor="human",
            created_at=t0,
        ),
        TaskEvent(
            sequence_id=2,
            event_id="v2",
            task_id="t-vbad",
            event_type=EventType.STATE_TRANSITIONED,
            from_state=WorkflowState.PENDING,
            to_state=WorkflowState.PLANNING,
            actor="orchestrator",
            created_at=t0,
        ),
        TaskEvent(
            sequence_id=3,
            event_id="v3",
            task_id="t-vbad",
            event_type=EventType.STATE_TRANSITIONED,
            from_state=WorkflowState.PLANNING,
            to_state=WorkflowState.IMPLEMENTING,
            actor="orchestrator",
            created_at=t0,
        ),
        TaskEvent(
            sequence_id=4,
            event_id="v4",
            task_id="t-vbad",
            event_type=EventType.STATE_TRANSITIONED,
            from_state=WorkflowState.IMPLEMENTING,
            to_state=WorkflowState.REVIEWING,
            actor="orchestrator",
            created_at=t1,
        ),
        TaskEvent(
            sequence_id=5,
            event_id="v5",
            task_id="t-vbad",
            event_type=EventType.STATE_TRANSITIONED,
            from_state=WorkflowState.REVIEWING,
            to_state=WorkflowState.VERIFYING,
            actor="orchestrator",
            created_at=t1,
        ),
    ]
    valid_dict = _valid_verification_payload().model_dump(mode="json")

    bad_cases = [
        # 1. Corrupted payload
        TaskEvent(
            sequence_id=6,
            event_id="v-bad-payload",
            task_id="t-vbad",
            event_type=EventType.VERIFICATION_RECORDED,
            from_state=WorkflowState.VERIFYING,
            to_state=WorkflowState.VERIFYING,
            actor="verifier:docker",
            payload={"passed": True, "checks": []},
            created_at=t2,
        ),
        # 2. Wrong actor
        TaskEvent(
            sequence_id=6,
            event_id="v-bad-actor",
            task_id="t-vbad",
            event_type=EventType.VERIFICATION_RECORDED,
            from_state=WorkflowState.VERIFYING,
            to_state=WorkflowState.VERIFYING,
            actor="developer",
            payload=valid_dict,
            created_at=t2,
        ),
        # 3. Non-VERIFYING from_state/to_state
        TaskEvent(
            sequence_id=6,
            event_id="v-bad-state",
            task_id="t-vbad",
            event_type=EventType.VERIFICATION_RECORDED,
            from_state=WorkflowState.IMPLEMENTING,
            to_state=WorkflowState.IMPLEMENTING,
            actor="verifier:docker",
            payload=valid_dict,
            created_at=t2,
        ),
    ]
    for bad_evt in bad_cases:
        rep = Orchestrator(StaticStore(base_task, [*prefix, bad_evt])).check_task_integrity(  # type: ignore[arg-type]
            "t-vbad"
        )
        assert rep.healthy is False
        assert any(i.code == "verification_payload_invalid" for i in rep.issues)
