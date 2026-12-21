"""Abstract persistence boundary for AUTOFOUNDRY tasks and append-only event logs."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol, runtime_checkable

from autofoundry.models import TaskEvent, TaskRecord, WorkflowState


@runtime_checkable
class TaskEventStore(Protocol):
    """Repository protocol decoupling orchestration logic from SQLite/PostgreSQL engines."""

    def initialize(self) -> None:
        """Create required schemas or verify persistence readiness."""

    def create_task(self, task: TaskRecord, initial_event: TaskEvent) -> TaskRecord:
        """Atomically persist a new task record and its initial creation event."""

    def transition_task_and_append_events(
        self,
        task_id: str,
        *,
        expected_state: WorkflowState,
        expected_retry_count: int,
        to_state: WorkflowState,
        new_retry_count: int,
        updated_at: datetime,
        events: Sequence[TaskEvent],
    ) -> tuple[TaskRecord, list[TaskEvent]]:
        """Atomically update workflow-owned fields and append ordered events.

        Updates only ``state``, ``retry_count``, and ``updated_at`` when
        ``(expected_state, expected_retry_count)`` match, preserving concurrent edits
        to editable task fields (``title``, ``description``, ``max_retries``,
        ``metadata``). Returns the current persisted task projection and events.
        """

    def update_task_and_append_event(
        self,
        task: TaskRecord,
        event: TaskEvent,
        *,
        expected_task: TaskRecord,
        expected_state: WorkflowState | None = None,
        expected_retry_count: int | None = None,
    ) -> tuple[TaskRecord, TaskEvent]:
        """Atomically update editable task fields with full-snapshot CAS and one event.

        Delegates to ``update_task_and_append_events`` and inherits its strict field
        ownership and retry-budget invariants.
        """

    def update_task_and_append_events(
        self,
        task: TaskRecord,
        events: Sequence[TaskEvent],
        *,
        expected_task: TaskRecord,
        expected_state: WorkflowState | None = None,
        expected_retry_count: int | None = None,
    ) -> tuple[TaskRecord, list[TaskEvent]]:
        """Atomically update editable task fields and append ordered events.

        Field ownership (AUD-022):
        - Editable: ``title``, ``description``, ``max_retries``, ``metadata``.
        - Workflow-owned (immutable here): ``state``, ``retry_count`` (modifiable
          only via ``transition_task_and_append_events``).
        - Immutable: ``task_id``, ``created_at``.
        - Shared audit timestamp: ``updated_at`` is updated by both workflow
          transitions and editable-field projection updates.

        Implementations must:
        - Reject any attempt to change ``state`` or ``retry_count`` with
          ``PersistenceError`` before modifying storage or appending events.
        - Reject edits that reduce ``max_retries`` below current ``retry_count``
          with ``PersistenceError`` so ``retry_count <= max_retries`` holds.
        - Enforce complete expected-snapshot CAS against ``expected_task`` (plus
          any explicit ``expected_state`` / ``expected_retry_count`` checks) and
          raise ``ConcurrentModificationError`` on any conflicting projection edit
          without appending any events.
        """

    def append_event(self, event: TaskEvent) -> TaskEvent:
        """Append an event for an existing task without mutating workflow state."""

    def append_event_if_task_matches(
        self,
        event: TaskEvent,
        *,
        expected_state: WorkflowState,
        expected_retry_count: int,
    ) -> TaskEvent:
        """Atomically append ``event`` only if task state and retry count still match.

        Must execute the comparison and insertion within one atomic transaction
        without modifying the task row, raising ``TaskNotFoundError`` if absent
        or ``ConcurrentModificationError`` on mismatch.
        """

    def get_task(self, task_id: str) -> TaskRecord | None:
        """Fetch a task record by identifier, returning None if absent."""

    def list_tasks(self, state: WorkflowState | None = None) -> list[TaskRecord]:
        """Return tasks ordered deterministically by creation time and task_id."""

    def get_events(self, task_id: str) -> list[TaskEvent]:
        """Return all events for ``task_id`` ordered by ascending sequence_id."""

    def close(self) -> None:
        """Release underlying database connections."""
