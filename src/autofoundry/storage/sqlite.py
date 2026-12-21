"""SQLite persistence adapter implementing TaskEventStore with append-only guarantees."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from autofoundry.errors import (
    ConcurrentModificationError,
    PersistenceError,
    RetryLimitExceededError,
    TaskAlreadyExistsError,
    TaskNotFoundError,
)
from autofoundry.models import EventType, TaskEvent, TaskRecord, WorkflowState
from autofoundry.security import contains_secret_token, redact_text, redact_value

_logger = logging.getLogger(__name__)
_CURRENT_SCHEMA_VERSION = 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    state TEXT NOT NULL,
    retry_count INTEGER NOT NULL,
    max_retries INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_events (
    sequence_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    event_type TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    actor TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_events_task_seq
    ON task_events (task_id, sequence_id);

CREATE TRIGGER IF NOT EXISTS trg_task_events_no_update
BEFORE UPDATE ON task_events
BEGIN
    SELECT RAISE(ABORT, 'task_events is append-only and cannot be updated');
END;

CREATE TRIGGER IF NOT EXISTS trg_task_events_no_delete
BEFORE DELETE ON task_events
BEGIN
    SELECT RAISE(ABORT, 'task_events is append-only and cannot be deleted');
END;
"""


class SQLiteTaskEventStore:
    """Thread-safe SQLite-backed TaskEventStore with WAL mode and optimistic CAS."""

    def __init__(self, db_path: Path | str, *, busy_timeout_ms: int = 5000) -> None:
        self._raw_path = str(db_path)
        self._is_memory = self._raw_path == ":memory:"
        self._db_path = Path(db_path) if not self._is_memory else None
        self._busy_timeout_ms = busy_timeout_ms
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is not None:
                return self._conn

            if self._db_path is not None:
                self._db_path.parent.mkdir(parents=True, exist_ok=True)

            conn = sqlite3.connect(
                self._raw_path,
                timeout=self._busy_timeout_ms / 1000.0,
                isolation_level=None,  # Explicit transaction control via BEGIN IMMEDIATE / COMMIT
                check_same_thread=False,  # Guarded exclusively by self._lock
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)};")
            if not self._is_memory:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.execute("PRAGMA synchronous = NORMAL;")
            self._conn = conn
            return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.execute("COMMIT;")
            except BaseException:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK;")
                    except sqlite3.Error as rb_exc:
                        _logger.warning("SQLite rollback failed during unwind: %s", rb_exc)
                raise

    def initialize(self) -> None:
        """Create tables, indexes, and append-only triggers idempotently."""
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA_SQL)
                row = conn.execute(
                    "SELECT MAX(version) AS max_ver FROM schema_migrations"
                ).fetchone()
                max_ver = row["max_ver"] if row is not None else None
                if max_ver is not None and max_ver > _CURRENT_SCHEMA_VERSION:
                    raise PersistenceError(
                        f"Unsupported SQLite schema version {max_ver}; "
                        f"expected <= {_CURRENT_SCHEMA_VERSION}."
                    )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO schema_migrations (version, applied_at)
                    VALUES (?, datetime('now'))
                    """,
                    (_CURRENT_SCHEMA_VERSION,),
                )
            except PersistenceError:
                raise
            except sqlite3.Error as exc:
                raise PersistenceError(
                    f"Failed to initialize SQLite schema: {redact_text(str(exc))}"
                ) from exc

    def create_task(self, task: TaskRecord, initial_event: TaskEvent) -> TaskRecord:
        """Insert a new task and its initial creation event in one atomic transaction."""
        self._validate_identifier_hygiene(task.task_id, "task_id")
        self._assert_matching_task_id(task, initial_event)
        safe_task = self._sanitize_task(task)
        try:
            with self._transaction() as conn:
                existing = conn.execute(
                    "SELECT 1 FROM tasks WHERE task_id = ?",
                    (safe_task.task_id,),
                ).fetchone()
                if existing is not None:
                    raise TaskAlreadyExistsError(safe_task.task_id)

                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, title, description, state,
                        retry_count, max_retries, created_at, updated_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        safe_task.task_id,
                        safe_task.title,
                        safe_task.description,
                        safe_task.state.value,
                        safe_task.retry_count,
                        safe_task.max_retries,
                        safe_task.created_at.isoformat(),
                        safe_task.updated_at.isoformat(),
                        json.dumps(safe_task.metadata, sort_keys=True),
                    ),
                )
                self._insert_event(conn, initial_event)
            return safe_task
        except (TaskAlreadyExistsError, PersistenceError):
            raise
        except (sqlite3.Error, TypeError, ValueError) as exc:
            raise PersistenceError(
                f"Failed to create task '{task.task_id}': {redact_text(str(exc))}"
            ) from exc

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
        """Update only workflow-owned columns and append ordered events atomically."""
        if not events:
            raise PersistenceError("At least one event is required for workflow transition.")
        self._validate_identifier_hygiene(task_id, "task_id")
        for event in events:
            if event.task_id != task_id:
                raise PersistenceError(
                    f"Task/event identifier mismatch: task='{task_id}' != event='{event.task_id}'."
                )
        try:
            with self._transaction() as conn:
                cursor = conn.execute(
                    """
                    UPDATE tasks
                       SET state = ?,
                           retry_count = ?,
                           updated_at = ?
                     WHERE task_id = ?
                       AND state = ?
                       AND retry_count = ?
                    """,
                    (
                        to_state.value,
                        new_retry_count,
                        updated_at.isoformat(),
                        task_id,
                        expected_state.value,
                        expected_retry_count,
                    ),
                )
                if cursor.rowcount == 0:
                    current = conn.execute(
                        "SELECT state, retry_count FROM tasks WHERE task_id = ?",
                        (task_id,),
                    ).fetchone()
                    if current is None:
                        raise TaskNotFoundError(task_id)
                    raise ConcurrentModificationError(
                        task_id,
                        expected_state=expected_state.value,
                        actual_state=current["state"],
                        expected_retry_count=expected_retry_count,
                        actual_retry_count=current["retry_count"],
                    )

                row = conn.execute(
                    "SELECT * FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if row is None:
                    raise TaskNotFoundError(task_id)
                persisted_task = self._row_to_task(row)
                if (
                    new_retry_count > expected_retry_count
                    and persisted_task.retry_count > persisted_task.max_retries
                ):
                    raise RetryLimitExceededError(
                        task_id,
                        persisted_task.retry_count,
                        persisted_task.max_retries,
                    )
                persisted_events = [self._insert_event(conn, evt) for evt in events]
            return persisted_task, persisted_events
        except (
            TaskNotFoundError,
            ConcurrentModificationError,
            RetryLimitExceededError,
            PersistenceError,
        ):
            raise
        except (sqlite3.Error, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise PersistenceError(
                f"Failed to transition task '{task_id}': {redact_text(str(exc))}"
            ) from exc

    def update_task_and_append_event(
        self,
        task: TaskRecord,
        event: TaskEvent,
        *,
        expected_task: TaskRecord,
        expected_state: WorkflowState | None = None,
        expected_retry_count: int | None = None,
    ) -> tuple[TaskRecord, TaskEvent]:
        """Update editable task fields with complete snapshot CAS and append one event."""
        updated_task, persisted_events = self.update_task_and_append_events(
            task,
            [event],
            expected_task=expected_task,
            expected_state=expected_state,
            expected_retry_count=expected_retry_count,
        )
        return updated_task, persisted_events[0]

    def update_task_and_append_events(
        self,
        task: TaskRecord,
        events: Sequence[TaskEvent],
        *,
        expected_task: TaskRecord,
        expected_state: WorkflowState | None = None,
        expected_retry_count: int | None = None,
    ) -> tuple[TaskRecord, list[TaskEvent]]:
        """Update editable task fields with complete snapshot CAS and append ordered events."""
        if not events:
            raise PersistenceError("At least one event is required for atomic task update.")
        self._validate_identifier_hygiene(task.task_id, "task_id")
        if expected_task.task_id != task.task_id:
            raise PersistenceError(
                f"Task/expected_task identifier mismatch: task='{task.task_id}' "
                f"!= expected_task='{expected_task.task_id}'."
            )
        if expected_state is not None and expected_state != expected_task.state:
            raise PersistenceError(
                f"Contradictory expected_state '{expected_state.value}' "
                f"!= expected_task.state '{expected_task.state.value}'."
            )
        if expected_retry_count is not None and expected_retry_count != expected_task.retry_count:
            raise PersistenceError(
                f"Contradictory expected_retry_count {expected_retry_count} "
                f"!= expected_task.retry_count {expected_task.retry_count}."
            )
        for event in events:
            self._assert_matching_task_id(task, event)
        safe_task = self._sanitize_task(task)
        safe_expected = self._sanitize_task(expected_task)
        if safe_task.created_at != safe_expected.created_at:
            raise PersistenceError(f"Immutable created_at mismatch on task '{task.task_id}'.")
        if safe_task.state != safe_expected.state:
            raise PersistenceError(
                f"Workflow-owned field 'state' cannot be modified via "
                f"update_task_and_append_events on task '{task.task_id}' "
                f"('{safe_expected.state.value}' -> '{safe_task.state.value}'). "
                "Use transition_task_and_append_events()."
            )
        if safe_task.retry_count != safe_expected.retry_count:
            raise PersistenceError(
                f"Workflow-owned field 'retry_count' cannot be modified via "
                f"update_task_and_append_events on task '{task.task_id}' "
                f"({safe_expected.retry_count} -> {safe_task.retry_count}). "
                "Use transition_task_and_append_events()."
            )
        if safe_task.max_retries < safe_expected.retry_count:
            raise PersistenceError(
                f"Cannot reduce max_retries ({safe_task.max_retries}) below "
                f"retry_count ({safe_expected.retry_count}) on task '{task.task_id}'."
            )
        expected_metadata_json = json.dumps(safe_expected.metadata, sort_keys=True)
        new_metadata_json = json.dumps(safe_task.metadata, sort_keys=True)
        try:
            with self._transaction() as conn:
                cursor = conn.execute(
                    """
                    UPDATE tasks
                       SET title = ?,
                           description = ?,
                           max_retries = ?,
                           updated_at = ?,
                           metadata_json = ?
                     WHERE task_id = ?
                       AND title = ?
                       AND description = ?
                       AND state = ?
                       AND retry_count = ?
                       AND max_retries = ?
                       AND updated_at = ?
                       AND metadata_json = ?
                    """,
                    (
                        safe_task.title,
                        safe_task.description,
                        safe_task.max_retries,
                        safe_task.updated_at.isoformat(),
                        new_metadata_json,
                        safe_task.task_id,
                        safe_expected.title,
                        safe_expected.description,
                        safe_expected.state.value,
                        safe_expected.retry_count,
                        safe_expected.max_retries,
                        safe_expected.updated_at.isoformat(),
                        expected_metadata_json,
                    ),
                )
                if cursor.rowcount == 0:
                    current = conn.execute(
                        "SELECT * FROM tasks WHERE task_id = ?",
                        (safe_task.task_id,),
                    ).fetchone()
                    if current is None:
                        raise TaskNotFoundError(safe_task.task_id)
                    changed_fields = self._diff_expected_fields(
                        current=current,
                        safe_expected=safe_expected,
                        expected_metadata_json=expected_metadata_json,
                    )
                    raise ConcurrentModificationError(
                        safe_task.task_id,
                        expected_state=safe_expected.state.value,
                        actual_state=current["state"],
                        expected_retry_count=safe_expected.retry_count,
                        actual_retry_count=current["retry_count"],
                        changed_fields=changed_fields,
                    )
                persisted_events = [self._insert_event(conn, evt) for evt in events]
            return safe_task, persisted_events
        except (TaskNotFoundError, ConcurrentModificationError, PersistenceError):
            raise
        except (sqlite3.Error, TypeError, ValueError) as exc:
            raise PersistenceError(
                f"Failed to update task '{task.task_id}': {redact_text(str(exc))}"
            ) from exc

    def append_event(self, event: TaskEvent) -> TaskEvent:
        """Append an event to ``task_events`` for an existing task."""
        try:
            with self._transaction() as conn:
                row = conn.execute(
                    "SELECT 1 FROM tasks WHERE task_id = ?",
                    (event.task_id,),
                ).fetchone()
                if row is None:
                    raise TaskNotFoundError(event.task_id)
                return self._insert_event(conn, event)
        except (TaskNotFoundError, PersistenceError):
            raise
        except (sqlite3.Error, TypeError, ValueError) as exc:
            raise PersistenceError(
                f"Failed to append event '{event.event_id}' for '{event.task_id}': "
                f"{redact_text(str(exc))}"
            ) from exc

    def append_event_if_task_matches(
        self,
        event: TaskEvent,
        *,
        expected_state: WorkflowState,
        expected_retry_count: int,
    ) -> TaskEvent:
        """Atomically append ``event`` only if task state and retry count still match."""
        try:
            with self._transaction() as conn:
                row = conn.execute(
                    "SELECT state, retry_count FROM tasks WHERE task_id = ?",
                    (event.task_id,),
                ).fetchone()
                if row is None:
                    raise TaskNotFoundError(event.task_id)
                actual_state = row["state"]
                actual_retry = row["retry_count"]
                if actual_state != expected_state.value or actual_retry != expected_retry_count:
                    raise ConcurrentModificationError(
                        event.task_id,
                        expected_state=expected_state.value,
                        actual_state=actual_state,
                        expected_retry_count=expected_retry_count,
                        actual_retry_count=actual_retry,
                    )
                return self._insert_event(conn, event)
        except (TaskNotFoundError, ConcurrentModificationError, PersistenceError):
            raise
        except (sqlite3.Error, TypeError, ValueError) as exc:
            raise PersistenceError(
                f"Failed to compare-and-append event '{event.event_id}' for '{event.task_id}': "
                f"{redact_text(str(exc))}"
            ) from exc

    def get_task(self, task_id: str) -> TaskRecord | None:
        """Return a task record by ID, or None if not found."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                return self._row_to_task(row) if row is not None else None
            except (sqlite3.Error, json.JSONDecodeError, ValueError, TypeError) as exc:
                raise PersistenceError(
                    f"Failed to load task '{task_id}': {redact_text(str(exc))}"
                ) from exc

    def list_tasks(self, state: WorkflowState | None = None) -> list[TaskRecord]:
        """Return all tasks (optionally filtered by workflow state)."""
        with self._lock:
            conn = self._connect()
            try:
                if state is None:
                    rows = conn.execute(
                        "SELECT * FROM tasks ORDER BY created_at ASC, task_id ASC"
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM tasks WHERE state = ? ORDER BY created_at ASC, task_id ASC",
                        (state.value,),
                    ).fetchall()
                return [self._row_to_task(row) for row in rows]
            except (sqlite3.Error, json.JSONDecodeError, ValueError, TypeError) as exc:
                raise PersistenceError(f"Failed to list tasks: {redact_text(str(exc))}") from exc

    def get_events(self, task_id: str) -> list[TaskEvent]:
        """Return ordered audit events for ``task_id``."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM task_events
                     WHERE task_id = ?
                     ORDER BY sequence_id ASC
                    """,
                    (task_id,),
                ).fetchall()
                return [self._row_to_event(row) for row in rows]
            except (sqlite3.Error, json.JSONDecodeError, ValueError, TypeError) as exc:
                raise PersistenceError(
                    f"Failed to read events for '{task_id}': {redact_text(str(exc))}"
                ) from exc

    def close(self) -> None:
        """Close the SQLite connection if open."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _insert_event(self, conn: sqlite3.Connection, event: TaskEvent) -> TaskEvent:
        self._validate_identifier_hygiene(event.event_id, "event_id")
        safe_actor = redact_text(event.actor)
        safe_payload = redact_value(event.payload)
        cursor = conn.execute(
            """
            INSERT INTO task_events (
                event_id, task_id, event_type, from_state,
                to_state, actor, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.event_id,
                event.task_id,
                event.event_type.value,
                event.from_state.value if event.from_state else None,
                event.to_state.value if event.to_state else None,
                safe_actor,
                json.dumps(safe_payload, sort_keys=True),
                event.created_at.isoformat(),
            ),
        )
        return event.model_copy(
            update={
                "sequence_id": cursor.lastrowid,
                "actor": safe_actor,
                "payload": safe_payload,
            }
        )

    @staticmethod
    def _diff_expected_fields(
        *,
        current: sqlite3.Row,
        safe_expected: TaskRecord,
        expected_metadata_json: str,
    ) -> tuple[str, ...]:
        changed: list[str] = []
        if current["title"] != safe_expected.title:
            changed.append("title")
        if current["description"] != safe_expected.description:
            changed.append("description")
        if current["state"] != safe_expected.state.value:
            changed.append("state")
        if current["retry_count"] != safe_expected.retry_count:
            changed.append("retry_count")
        if current["max_retries"] != safe_expected.max_retries:
            changed.append("max_retries")
        if current["updated_at"] != safe_expected.updated_at.isoformat():
            changed.append("updated_at")
        if current["metadata_json"] != expected_metadata_json:
            changed.append("metadata")
        return tuple(changed)

    @staticmethod
    def _sanitize_task(task: TaskRecord) -> TaskRecord:
        return task.model_copy(
            update={
                "title": redact_text(task.title),
                "description": redact_text(task.description),
                "metadata": redact_value(task.metadata),
            }
        )

    @staticmethod
    def _validate_identifier_hygiene(identifier: str, field_name: str) -> None:
        if contains_secret_token(identifier):
            raise PersistenceError(
                f"Rejected '{field_name}': identifier appears to contain a secret credential token."
            )

    @staticmethod
    def _assert_matching_task_id(task: TaskRecord, event: TaskEvent) -> None:
        if event.task_id != task.task_id:
            raise PersistenceError(
                f"Task/event identifier mismatch: task='{task.task_id}' != event='{event.task_id}'."
            )

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> TaskRecord:
        metadata = json.loads(row["metadata_json"])
        if not isinstance(metadata, dict):
            raise ValueError("metadata_json must decode to a JSON object")
        return TaskRecord(
            task_id=row["task_id"],
            title=row["title"],
            description=row["description"],
            state=WorkflowState(row["state"]),
            retry_count=row["retry_count"],
            max_retries=row["max_retries"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            metadata=metadata,
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> TaskEvent:
        payload = json.loads(row["payload_json"])
        if not isinstance(payload, dict):
            raise ValueError("payload_json must decode to a JSON object")
        return TaskEvent(
            sequence_id=row["sequence_id"],
            event_id=row["event_id"],
            task_id=row["task_id"],
            event_type=EventType(row["event_type"]),
            from_state=WorkflowState(row["from_state"]) if row["from_state"] else None,
            to_state=WorkflowState(row["to_state"]) if row["to_state"] else None,
            actor=row["actor"],
            payload=payload,
            created_at=datetime.fromisoformat(row["created_at"]),
        )
