"""Deterministic workflow state machine for KERNO tasks."""

from __future__ import annotations

from kerno.errors import InvalidStateTransitionError, RetryLimitExceededError
from kerno.models import TaskRecord, WorkflowState

TERMINAL_STATES: frozenset[WorkflowState] = frozenset(
    {
        WorkflowState.COMPLETED,
        WorkflowState.FAILED,
        WorkflowState.CANCELLED,
    }
)

# Transitions that re-enter implementation after review or verification failure consume a retry.
RETRY_TRANSITIONS: frozenset[tuple[WorkflowState, WorkflowState]] = frozenset(
    {
        (WorkflowState.REVIEWING, WorkflowState.IMPLEMENTING),
        (WorkflowState.VERIFYING, WorkflowState.IMPLEMENTING),
    }
)

ALLOWED_TRANSITIONS: dict[WorkflowState, frozenset[WorkflowState]] = {
    WorkflowState.PENDING: frozenset(
        {
            WorkflowState.PLANNING,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.PLANNING: frozenset(
        {
            WorkflowState.IMPLEMENTING,
            WorkflowState.AWAITING_APPROVAL,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.AWAITING_APPROVAL: frozenset(
        {
            WorkflowState.IMPLEMENTING,
            WorkflowState.PLANNING,
            WorkflowState.COMPLETED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.IMPLEMENTING: frozenset(
        {
            WorkflowState.REVIEWING,
            WorkflowState.AWAITING_APPROVAL,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.REVIEWING: frozenset(
        {
            WorkflowState.VERIFYING,
            WorkflowState.IMPLEMENTING,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.VERIFYING: frozenset(
        {
            WorkflowState.AWAITING_APPROVAL,
            WorkflowState.COMPLETED,
            WorkflowState.IMPLEMENTING,
            WorkflowState.FAILED,
            WorkflowState.CANCELLED,
        }
    ),
    WorkflowState.COMPLETED: frozenset(),
    WorkflowState.FAILED: frozenset(),
    WorkflowState.CANCELLED: frozenset(),
}


class WorkflowStateMachine:
    """Enforces closed, deterministic workflow state transitions and retry bounds."""

    def can_transition(
        self,
        from_state: WorkflowState,
        to_state: WorkflowState,
        *,
        retry_count: int = 0,
        max_retries: int = 3,
    ) -> bool:
        """Return True iff transitioning ``from_state`` -> ``to_state`` is valid."""
        if from_state in TERMINAL_STATES:
            return False
        if to_state not in ALLOWED_TRANSITIONS[from_state]:
            return False
        return not ((from_state, to_state) in RETRY_TRANSITIONS and retry_count >= max_retries)

    def validate_transition(
        self,
        task: TaskRecord,
        to_state: WorkflowState,
        *,
        consumes_retry: bool = False,
    ) -> int:
        """Validate ``task.state`` -> ``to_state`` and return the resulting ``retry_count``.

        Raises:
            InvalidStateTransitionError: When the transition violates the workflow graph.
            RetryLimitExceededError: When a retry transition exceeds ``task.max_retries``.
        """
        if task.state in TERMINAL_STATES:
            raise InvalidStateTransitionError(
                task.state.value,
                to_state.value,
                "Cannot transition out of a terminal state.",
            )
        if to_state not in ALLOWED_TRANSITIONS[task.state]:
            allowed = ", ".join(sorted(s.value for s in ALLOWED_TRANSITIONS[task.state]))
            raise InvalidStateTransitionError(
                task.state.value,
                to_state.value,
                f"Permitted next states from {task.state.value}: [{allowed}].",
            )
        if (task.state, to_state) in RETRY_TRANSITIONS or consumes_retry:
            if task.retry_count >= task.max_retries:
                raise RetryLimitExceededError(
                    task.task_id,
                    task.retry_count,
                    task.max_retries,
                )
            return task.retry_count + 1
        return task.retry_count
