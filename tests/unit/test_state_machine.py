"""Unit tests for the deterministic WorkflowStateMachine."""

from __future__ import annotations

import pytest

from kerno.errors import InvalidStateTransitionError, RetryLimitExceededError
from kerno.models import TaskRecord, WorkflowState
from kerno.state_machine import ALLOWED_TRANSITIONS, TERMINAL_STATES, WorkflowStateMachine

pytestmark = pytest.mark.unit


def _task(
    state: WorkflowState,
    *,
    retry_count: int = 0,
    max_retries: int = 3,
) -> TaskRecord:
    return TaskRecord(
        task_id="t-1",
        title="Sample task",
        description="State machine test task",
        state=state,
        retry_count=retry_count,
        max_retries=max_retries,
    )


def test_happy_path_transitions_preserve_retry_count() -> None:
    sm = WorkflowStateMachine()
    chain = [
        (WorkflowState.PENDING, WorkflowState.PLANNING),
        (WorkflowState.PLANNING, WorkflowState.IMPLEMENTING),
        (WorkflowState.IMPLEMENTING, WorkflowState.REVIEWING),
        (WorkflowState.REVIEWING, WorkflowState.VERIFYING),
        (WorkflowState.VERIFYING, WorkflowState.COMPLETED),
    ]
    for src, dst in chain:
        assert sm.can_transition(src, dst)
        assert sm.validate_transition(_task(src), dst) == 0


def test_human_approval_gate_transitions() -> None:
    sm = WorkflowStateMachine()
    assert (
        sm.validate_transition(_task(WorkflowState.PLANNING), WorkflowState.AWAITING_APPROVAL) == 0
    )
    assert (
        sm.validate_transition(_task(WorkflowState.AWAITING_APPROVAL), WorkflowState.IMPLEMENTING)
        == 0
    )
    assert (
        sm.validate_transition(_task(WorkflowState.IMPLEMENTING), WorkflowState.AWAITING_APPROVAL)
        == 0
    )
    assert (
        sm.validate_transition(_task(WorkflowState.AWAITING_APPROVAL), WorkflowState.CANCELLED) == 0
    )


@pytest.mark.parametrize(
    ("from_state", "to_state"),
    [
        (WorkflowState.PENDING, WorkflowState.COMPLETED),
        (WorkflowState.PENDING, WorkflowState.IMPLEMENTING),
        (WorkflowState.PLANNING, WorkflowState.VERIFYING),
        (WorkflowState.PLANNING, WorkflowState.COMPLETED),
        (WorkflowState.IMPLEMENTING, WorkflowState.COMPLETED),
        (WorkflowState.REVIEWING, WorkflowState.COMPLETED),
        (WorkflowState.VERIFYING, WorkflowState.PLANNING),
    ],
)
def test_invalid_transitions_rejected(
    from_state: WorkflowState,
    to_state: WorkflowState,
) -> None:
    sm = WorkflowStateMachine()
    assert not sm.can_transition(from_state, to_state)
    with pytest.raises(InvalidStateTransitionError):
        sm.validate_transition(_task(from_state), to_state)


@pytest.mark.parametrize("terminal", sorted(TERMINAL_STATES, key=lambda s: s.value))
def test_terminal_states_allow_no_outgoing_transitions(terminal: WorkflowState) -> None:
    sm = WorkflowStateMachine()
    assert ALLOWED_TRANSITIONS[terminal] == frozenset()
    for target in WorkflowState:
        assert not sm.can_transition(terminal, target)
        with pytest.raises(InvalidStateTransitionError):
            sm.validate_transition(_task(terminal), target)


@pytest.mark.parametrize("retry_source", [WorkflowState.REVIEWING, WorkflowState.VERIFYING])
def test_retry_increments_and_enforces_ceiling(retry_source: WorkflowState) -> None:
    sm = WorkflowStateMachine()

    next_count = sm.validate_transition(
        _task(retry_source, retry_count=1, max_retries=2),
        WorkflowState.IMPLEMENTING,
    )
    assert next_count == 2

    assert not sm.can_transition(
        retry_source,
        WorkflowState.IMPLEMENTING,
        retry_count=2,
        max_retries=2,
    )
    with pytest.raises(RetryLimitExceededError) as exc_info:
        sm.validate_transition(
            _task(retry_source, retry_count=2, max_retries=2),
            WorkflowState.IMPLEMENTING,
        )
    assert exc_info.value.retry_count == 2
    assert exc_info.value.max_retries == 2


def test_verified_approval_transitions_and_consumes_retry_flag() -> None:
    sm = WorkflowStateMachine()
    assert (
        sm.validate_transition(_task(WorkflowState.VERIFYING), WorkflowState.AWAITING_APPROVAL) == 0
    )
    assert (
        sm.validate_transition(_task(WorkflowState.AWAITING_APPROVAL), WorkflowState.COMPLETED) == 0
    )
    assert (
        sm.validate_transition(
            _task(WorkflowState.AWAITING_APPROVAL, retry_count=1, max_retries=2),
            WorkflowState.IMPLEMENTING,
            consumes_retry=True,
        )
        == 2
    )
    with pytest.raises(RetryLimitExceededError):
        sm.validate_transition(
            _task(WorkflowState.AWAITING_APPROVAL, retry_count=2, max_retries=2),
            WorkflowState.IMPLEMENTING,
            consumes_retry=True,
        )
