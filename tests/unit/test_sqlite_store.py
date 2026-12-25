"""Unit tests for SQLiteTaskEventStore persistence and append-only invariants."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from kerno.errors import (
    ConcurrentModificationError,
    PersistenceError,
    RetryLimitExceededError,
    TaskAlreadyExistsError,
    TaskNotFoundError,
)
from kerno.models import EventType, TaskEvent, TaskRecord, WorkflowState, utc_now
from kerno.storage import SQLiteTaskEventStore

pytestmark = pytest.mark.unit


def _make_store(db_path: Path | str = ":memory:") -> SQLiteTaskEventStore:
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    return store


def test_create_and_fetch_task_with_initial_event() -> None:
    store = _make_store()
    try:
        task = TaskRecord(
            task_id="task-100",
            title="Init store",
            description="Test SQLite storage",
        )
        evt = TaskEvent(
            event_id="evt-1",
            task_id="task-100",
            event_type=EventType.TASK_CREATED,
            to_state=WorkflowState.PENDING,
            actor="human",
        )
        store.create_task(task, evt)

        loaded = store.get_task("task-100")
        assert loaded is not None
        assert loaded.title == "Init store"
        assert loaded.state == WorkflowState.PENDING

        events = store.get_events("task-100")
        assert len(events) == 1
        assert events[0].sequence_id == 1
        assert events[0].event_type == EventType.TASK_CREATED
    finally:
        store.close()


def test_duplicate_task_rejected() -> None:
    store = _make_store()
    try:
        task = TaskRecord(task_id="dup-1", title="T", description="D")
        evt1 = TaskEvent(
            event_id="e1",
            task_id="dup-1",
            event_type=EventType.TASK_CREATED,
            actor="human",
        )
        evt2 = TaskEvent(
            event_id="e2",
            task_id="dup-1",
            event_type=EventType.TASK_CREATED,
            actor="human",
        )
        store.create_task(task, evt1)
        with pytest.raises(TaskAlreadyExistsError):
            store.create_task(task, evt2)
    finally:
        store.close()


def test_missing_task_errors_on_update_and_append() -> None:
    store = _make_store()
    try:
        missing = TaskRecord(task_id="missing", title="T", description="D")
        evt = TaskEvent(
            event_id="e1",
            task_id="missing",
            event_type=EventType.STATE_TRANSITIONED,
            actor="orchestrator",
        )
        with pytest.raises(TaskNotFoundError):
            store.update_task_and_append_event(missing, evt, expected_task=missing)
        with pytest.raises(TaskNotFoundError):
            store.append_event(evt)
    finally:
        store.close()


def test_list_tasks_filters_by_state() -> None:
    store = _make_store()
    try:
        t1 = TaskRecord(task_id="t1", title="One", description="D1", state=WorkflowState.PENDING)
        t2 = TaskRecord(task_id="t2", title="Two", description="D2", state=WorkflowState.PLANNING)
        store.create_task(
            t1,
            TaskEvent(
                event_id="e1",
                task_id="t1",
                event_type=EventType.TASK_CREATED,
                actor="human",
            ),
        )
        store.create_task(
            t2,
            TaskEvent(
                event_id="e2",
                task_id="t2",
                event_type=EventType.TASK_CREATED,
                actor="human",
            ),
        )

        assert [t.task_id for t in store.list_tasks()] == ["t1", "t2"]
        assert [t.task_id for t in store.list_tasks(state=WorkflowState.PLANNING)] == ["t2"]
    finally:
        store.close()


def test_event_log_append_only_triggers_block_mutation(tmp_path: Path) -> None:
    db_file = tmp_path / "immutable.db"
    store = _make_store(db_file)
    try:
        task = TaskRecord(task_id="t-imm", title="Immutable", description="Check triggers")
        store.create_task(
            task,
            TaskEvent(
                event_id="e-imm",
                task_id="t-imm",
                event_type=EventType.TASK_CREATED,
                actor="human",
            ),
        )
    finally:
        store.close()

    # Verify directly against SQLite that UPDATE and DELETE on task_events fail.
    raw_conn = sqlite3.connect(str(db_file))
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            raw_conn.execute("UPDATE task_events SET actor = 'attacker' WHERE event_id = 'e-imm'")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            raw_conn.execute("DELETE FROM task_events WHERE event_id = 'e-imm'")
    finally:
        raw_conn.close()


def test_append_event_if_task_matches_preserves_newer_task_fields_and_checks_retry(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "cas_append.db"
    store = _make_store(db_file)
    try:
        task = TaskRecord(
            task_id="cas-1",
            title="CAS append",
            description="Check state + retry_count",
            state=WorkflowState.IMPLEMENTING,
            retry_count=0,
            max_retries=2,
            metadata={"owner": "initial"},
        )
        created = store.create_task(
            task,
            TaskEvent(
                event_id="e-0",
                task_id="cas-1",
                event_type=EventType.TASK_CREATED,
                actor="human",
            ),
        )
        # Update metadata only (keeping state=IMPLEMENTING, retry_count=0)
        newer_task = created.model_copy(
            update={"metadata": {"owner": "newer-worker"}, "updated_at": utc_now()}
        )
        store.update_task_and_append_event(
            newer_task,
            TaskEvent(
                event_id="e-meta",
                task_id="cas-1",
                event_type=EventType.STATE_TRANSITIONED,
                from_state=WorkflowState.IMPLEMENTING,
                to_state=WorkflowState.IMPLEMENTING,
                actor="orchestrator",
            ),
            expected_task=created,
        )

        # Matching state+retry succeeds without overwriting newer metadata
        appended = store.append_event_if_task_matches(
            TaskEvent(
                event_id="e-ok",
                task_id="cas-1",
                event_type=EventType.AGENT_RESULT_RECORDED,
                from_state=WorkflowState.IMPLEMENTING,
                to_state=WorkflowState.IMPLEMENTING,
                actor="developer",
            ),
            expected_state=WorkflowState.IMPLEMENTING,
            expected_retry_count=0,
        )
        assert appended.sequence_id == 3
        loaded = store.get_task("cas-1")
        assert loaded is not None
        assert loaded.metadata == {"owner": "newer-worker"}

        # Retry-count drift while state stays IMPLEMENTING must be rejected
        store.transition_task_and_append_events(
            "cas-1",
            expected_state=WorkflowState.IMPLEMENTING,
            expected_retry_count=0,
            to_state=WorkflowState.IMPLEMENTING,
            new_retry_count=1,
            updated_at=utc_now(),
            events=[
                TaskEvent(
                    event_id="e-retry",
                    task_id="cas-1",
                    event_type=EventType.STATE_TRANSITIONED,
                    from_state=WorkflowState.REVIEWING,
                    to_state=WorkflowState.IMPLEMENTING,
                    actor="reviewer",
                )
            ],
        )
        with pytest.raises(ConcurrentModificationError) as exc_info:
            store.append_event_if_task_matches(
                TaskEvent(
                    event_id="e-stale-retry",
                    task_id="cas-1",
                    event_type=EventType.AGENT_RESULT_RECORDED,
                    actor="developer",
                ),
                expected_state=WorkflowState.IMPLEMENTING,
                expected_retry_count=0,
            )
        assert exc_info.value.actual_retry_count == 1
        assert [e.event_id for e in store.get_events("cas-1")] == [
            "e-0",
            "e-meta",
            "e-ok",
            "e-retry",
        ]
    finally:
        store.close()


def test_full_projection_cas_and_narrow_transition_semantics(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "full_cas.db")
    try:
        initial = store.create_task(
            TaskRecord(
                task_id="proj-1",
                title="Original title",
                description="Original description",
                state=WorkflowState.REVIEWING,
                retry_count=0,
                max_retries=1,
                metadata={"tag": "v1"},
            ),
            TaskEvent(
                event_id="e-create",
                task_id="proj-1",
                event_type=EventType.TASK_CREATED,
                actor="human",
            ),
        )

        # Immutable created_at cannot be mutated via full-projection update.
        with pytest.raises(PersistenceError, match="created_at"):
            store.update_task_and_append_event(
                initial.model_copy(
                    update={"created_at": initial.created_at + timedelta(seconds=10)}
                ),
                TaskEvent(
                    event_id="e-bad-created",
                    task_id="proj-1",
                    event_type=EventType.STATE_TRANSITIONED,
                    actor="human",
                ),
                expected_task=initial,
            )

        # First full-projection edit updates editable fields while preserving state/retry.
        edited_1 = initial.model_copy(
            update={
                "title": "Updated title",
                "metadata": {"tag": "v2"},
                "updated_at": initial.updated_at + timedelta(seconds=1),
            }
        )
        store.update_task_and_append_event(
            edited_1,
            TaskEvent(
                event_id="e-edit-1",
                task_id="proj-1",
                event_type=EventType.STATE_TRANSITIONED,
                from_state=WorkflowState.REVIEWING,
                to_state=WorkflowState.REVIEWING,
                actor="human",
            ),
            expected_task=initial,
        )

        # Second writer with stale `initial` snapshot is rejected even though state/retry match.
        with pytest.raises(ConcurrentModificationError) as conflict:
            store.update_task_and_append_event(
                initial.model_copy(update={"description": "Overwrite attempt"}),
                TaskEvent(
                    event_id="e-edit-stale",
                    task_id="proj-1",
                    event_type=EventType.STATE_TRANSITIONED,
                    actor="human",
                ),
                expected_task=initial,
            )
        assert set(conflict.value.changed_fields) == {"title", "metadata", "updated_at"}

        # Shrink max_retries to 0 via edited_1 snapshot, then narrow retry increment is blocked.
        zero_retry = edited_1.model_copy(
            update={"max_retries": 0, "updated_at": edited_1.updated_at + timedelta(seconds=1)}
        )
        store.update_task_and_append_event(
            zero_retry,
            TaskEvent(
                event_id="e-edit-2",
                task_id="proj-1",
                event_type=EventType.STATE_TRANSITIONED,
                from_state=WorkflowState.REVIEWING,
                to_state=WorkflowState.REVIEWING,
                actor="human",
            ),
            expected_task=edited_1,
        )
        with pytest.raises(RetryLimitExceededError):
            store.transition_task_and_append_events(
                "proj-1",
                expected_state=WorkflowState.REVIEWING,
                expected_retry_count=0,
                to_state=WorkflowState.IMPLEMENTING,
                new_retry_count=1,
                updated_at=utc_now(),
                events=[
                    TaskEvent(
                        event_id="e-retry-over",
                        task_id="proj-1",
                        event_type=EventType.STATE_TRANSITIONED,
                        from_state=WorkflowState.REVIEWING,
                        to_state=WorkflowState.IMPLEMENTING,
                        actor="reviewer",
                    )
                ],
            )
        persisted = store.get_task("proj-1")
        assert persisted is not None
        assert persisted.state == WorkflowState.REVIEWING
        assert persisted.retry_count == 0
        assert [e.event_id for e in store.get_events("proj-1")] == [
            "e-create",
            "e-edit-1",
            "e-edit-2",
        ]
    finally:
        store.close()


def test_transaction_rolls_back_and_propagates_base_exceptions(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "base_exc.db")
    try:
        store.create_task(
            TaskRecord(task_id="be-1", title="Original", description="Rollback check"),
            TaskEvent(
                event_id="e-init",
                task_id="be-1",
                event_type=EventType.TASK_CREATED,
                actor="human",
            ),
        )

        # Simulate KeyboardInterrupt and asyncio.CancelledError mid-transaction.
        for exc_cls in (KeyboardInterrupt, asyncio.CancelledError):
            with pytest.raises(exc_cls), store._transaction() as conn:
                assert conn.in_transaction
                conn.execute("UPDATE tasks SET title = 'UNCOMMITTED' WHERE task_id = 'be-1'")
                raise exc_cls()

            assert store._conn is not None
            assert not store._conn.in_transaction
            current = store.get_task("be-1")
            assert current is not None
            assert current.title == "Original"

        # Verify subsequent transaction succeeds cleanly on the same connection.
        after_task, _ = store.transition_task_and_append_events(
            "be-1",
            expected_state=WorkflowState.PENDING,
            expected_retry_count=0,
            to_state=WorkflowState.PLANNING,
            new_retry_count=0,
            updated_at=utc_now(),
            events=[
                TaskEvent(
                    event_id="e-next",
                    task_id="be-1",
                    event_type=EventType.STATE_TRANSITIONED,
                    from_state=WorkflowState.PENDING,
                    to_state=WorkflowState.PLANNING,
                    actor="orchestrator",
                )
            ],
        )
        assert after_task.state == WorkflowState.PLANNING
        assert after_task.title == "Original"

        # Real asyncio Task cancellation mid-transaction also rolls back and unlocks connection.
        async def cancelled_coro() -> None:
            with store._transaction() as conn:
                conn.execute("UPDATE tasks SET title = 'CANCELLED_TX' WHERE task_id = 'be-1'")
                raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(cancelled_coro())

        assert not store._conn.in_transaction
        assert store.get_task("be-1").title == "Original"  # type: ignore[union-attr]
    finally:
        store.close()


def test_update_task_and_append_events_enforces_field_ownership_and_retry_budget(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path / "aud22_ownership.db")
    try:
        pending = store.create_task(
            TaskRecord(
                task_id="own-1",
                title="Initial title",
                description="Initial description",
                state=WorkflowState.PENDING,
                retry_count=0,
                max_retries=2,
                metadata={"phase": "init"},
            ),
            TaskEvent(
                event_id="e-init",
                task_id="own-1",
                event_type=EventType.TASK_CREATED,
                actor="human",
            ),
        )

        # A. Direct PENDING -> COMPLETED is rejected on both single- and multi-event APIs.
        evt_bad_state = TaskEvent(
            event_id="e-bad-state",
            task_id="own-1",
            event_type=EventType.STATE_TRANSITIONED,
            from_state=WorkflowState.PENDING,
            to_state=WorkflowState.COMPLETED,
            actor="attacker",
        )
        with pytest.raises(PersistenceError, match="Workflow-owned field 'state'"):
            store.update_task_and_append_event(
                pending.model_copy(update={"state": WorkflowState.COMPLETED}),
                evt_bad_state,
                expected_task=pending,
            )
        with pytest.raises(PersistenceError, match="Workflow-owned field 'state'"):
            store.update_task_and_append_events(
                pending.model_copy(update={"state": WorkflowState.COMPLETED}),
                [evt_bad_state],
                expected_task=pending,
            )
        assert store.get_task("own-1") == pending
        assert [e.event_id for e in store.get_events("own-1")] == ["e-init"]

        # Advance retry_count to 1 via the narrow workflow transition API.
        retried, _ = store.transition_task_and_append_events(
            "own-1",
            expected_state=WorkflowState.PENDING,
            expected_retry_count=0,
            to_state=WorkflowState.IMPLEMENTING,
            new_retry_count=1,
            updated_at=pending.updated_at + timedelta(seconds=1),
            events=[
                TaskEvent(
                    event_id="e-retry-1",
                    task_id="own-1",
                    event_type=EventType.STATE_TRANSITIONED,
                    from_state=WorkflowState.PENDING,
                    to_state=WorkflowState.IMPLEMENTING,
                    actor="orchestrator",
                )
            ],
        )
        assert retried.retry_count == 1

        # C. Direct retry_count edits (within max_retries and exceeding max_retries) are rejected.
        for bad_retry in (2, 3):
            evt_bad_retry = TaskEvent(
                event_id=f"e-bad-retry-{bad_retry}",
                task_id="own-1",
                event_type=EventType.STATE_TRANSITIONED,
                from_state=WorkflowState.IMPLEMENTING,
                to_state=WorkflowState.IMPLEMENTING,
                actor="attacker",
            )
            with pytest.raises(PersistenceError, match="Workflow-owned field 'retry_count'"):
                store.update_task_and_append_event(
                    retried.model_copy(update={"retry_count": bad_retry}),
                    evt_bad_retry,
                    expected_task=retried,
                )
        assert store.get_task("own-1") == retried
        assert [e.event_id for e in store.get_events("own-1")] == ["e-init", "e-retry-1"]

        # E. Reducing max_retries below current retry_count is rejected.
        with pytest.raises(PersistenceError, match="Cannot reduce max_retries"):
            store.update_task_and_append_events(
                retried.model_copy(update={"max_retries": 0}),
                [
                    TaskEvent(
                        event_id="e-bad-budget",
                        task_id="own-1",
                        event_type=EventType.STATE_TRANSITIONED,
                        from_state=WorkflowState.IMPLEMENTING,
                        to_state=WorkflowState.IMPLEMENTING,
                        actor="human",
                    )
                ],
                expected_task=retried,
            )
        assert store.get_task("own-1") == retried
        assert [e.event_id for e in store.get_events("own-1")] == ["e-init", "e-retry-1"]

        # D. Valid editable-field updates succeed, including max_retries == retry_count.
        new_updated_at = retried.updated_at + timedelta(seconds=5)
        edited = retried.model_copy(
            update={
                "title": "Updated title",
                "description": "Updated description",
                "max_retries": 1,
                "metadata": {"phase": "edited", "ticket": "AUD-022"},
                "updated_at": new_updated_at,
            }
        )
        persisted, _ = store.update_task_and_append_event(
            edited,
            TaskEvent(
                event_id="e-valid-edit",
                task_id="own-1",
                event_type=EventType.STATE_TRANSITIONED,
                from_state=WorkflowState.IMPLEMENTING,
                to_state=WorkflowState.IMPLEMENTING,
                actor="human",
            ),
            expected_task=retried,
        )
        assert persisted.title == "Updated title"
        assert persisted.description == "Updated description"
        assert persisted.max_retries == 1
        assert persisted.retry_count == 1
        assert persisted.state == WorkflowState.IMPLEMENTING
        assert persisted.metadata == {"phase": "edited", "ticket": "AUD-022"}
        assert persisted.updated_at == new_updated_at
        assert [e.event_id for e in store.get_events("own-1")] == [
            "e-init",
            "e-retry-1",
            "e-valid-edit",
        ]
    finally:
        store.close()


def test_verification_recorded_append_cas_and_immutability(tmp_path: Path) -> None:
    db_file = tmp_path / "verify_evt.db"
    store = _make_store(db_file)
    try:
        task = TaskRecord(
            task_id="ver-1",
            title="Verify task",
            description="Check immutable verification event",
            state=WorkflowState.VERIFYING,
            retry_count=1,
            max_retries=3,
        )
        store.create_task(
            task,
            TaskEvent(
                event_id="e-ver-init",
                task_id="ver-1",
                event_type=EventType.TASK_CREATED,
                to_state=WorkflowState.VERIFYING,
                actor="human",
            ),
        )
        ver_evt = TaskEvent(
            event_id="e-ver-ok",
            task_id="ver-1",
            event_type=EventType.VERIFICATION_RECORDED,
            from_state=WorkflowState.VERIFYING,
            to_state=WorkflowState.VERIFYING,
            actor="verifier:docker",
            payload={"passed": True, "summary": "All checks passed."},
        )
        appended = store.append_event_if_task_matches(
            ver_evt,
            expected_state=WorkflowState.VERIFYING,
            expected_retry_count=1,
        )
        assert appended.sequence_id == 2
        loaded = store.get_task("ver-1")
        assert loaded is not None
        assert loaded.state == WorkflowState.VERIFYING
        assert loaded.retry_count == 1

        # Stale state or retry_count must be rejected without writing the event.
        stale_evt = TaskEvent(
            event_id="e-ver-stale",
            task_id="ver-1",
            event_type=EventType.VERIFICATION_RECORDED,
            from_state=WorkflowState.VERIFYING,
            to_state=WorkflowState.VERIFYING,
            actor="verifier:docker",
            payload={"passed": False, "summary": "Stale result."},
        )
        with pytest.raises(ConcurrentModificationError):
            store.append_event_if_task_matches(
                stale_evt,
                expected_state=WorkflowState.VERIFYING,
                expected_retry_count=0,
            )
        with pytest.raises(ConcurrentModificationError):
            store.append_event_if_task_matches(
                stale_evt,
                expected_state=WorkflowState.IMPLEMENTING,
                expected_retry_count=1,
            )
        assert [e.event_id for e in store.get_events("ver-1")] == ["e-ver-init", "e-ver-ok"]
    finally:
        store.close()

    # Append-only SQLite triggers block UPDATE and DELETE on verification events.
    raw_conn = sqlite3.connect(str(db_file))
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            raw_conn.execute(
                "UPDATE task_events SET actor = 'attacker' WHERE event_id = 'e-ver-ok'"
            )
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            raw_conn.execute("DELETE FROM task_events WHERE event_id = 'e-ver-ok'")
    finally:
        raw_conn.close()
