"""Comprehensive regression tests for Milestone 0.2 hardened invariants."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from autofoundry import (
    AgentResult,
    AgentRole,
    AuthorizationError,
    AuthorizationResult,
    ConcurrentModificationError,
    EventType,
    InvalidStateTransitionError,
    MockProvider,
    Orchestrator,
    PersistenceError,
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    ResultStatus,
    RetryLimitExceededError,
    SQLiteTaskEventStore,
    TaskEvent,
    TaskRecord,
    TokenUsage,
    WorkflowState,
)
from autofoundry.cli import main as cli_main
from autofoundry.models import utc_now

pytestmark = pytest.mark.integration

FAKE_OPENAI = "sk-proj-fakeOpenAiKey0123456789abcdef"
FAKE_ANTHROPIC = "sk-ant-fakeAnthropicKey0123456789abcdef"


def test_provider_error_preserves_task_state_and_records_failure_event(tmp_path: Path) -> None:
    db_path = tmp_path / "provider_err.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        provider = MockProvider(
            scripted_results=[ProviderError("mock", f"upstream 503 with {FAKE_OPENAI}")]
        )
        orch = Orchestrator(store, providers={"mock": provider})
        task = orch.create_task("Error safety", "Preserve state on provider error", task_id="pe-1")
        orch.transition_task(task.task_id, WorkflowState.PLANNING)

        with pytest.raises(ProviderError) as exc_info:
            orch.execute_provider_step(task.task_id, AgentRole.ARCHITECT, "Plan")
        assert FAKE_OPENAI not in str(exc_info.value)

        persisted = orch.get_task(task.task_id)
        assert persisted.state == WorkflowState.PLANNING

        events = orch.get_history(task.task_id)
        assert events[-2].event_type == EventType.PROVIDER_REQUESTED
        assert events[-1].event_type == EventType.PROVIDER_FAILED
        assert events[-1].payload["request_id"] == events[-2].payload["request_id"]
        assert FAKE_OPENAI not in json.dumps(events[-1].payload)
    finally:
        store.close()


def test_zero_max_retries_rejects_first_retry(tmp_path: Path) -> None:
    db_path = tmp_path / "zero_retry.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store, providers={"mock": MockProvider()})
        task = orch.create_task("Zero retry", "No retries allowed", max_retries=0, task_id="zr-1")
        orch.transition_task(task.task_id, WorkflowState.PLANNING)
        orch.transition_task(task.task_id, WorkflowState.IMPLEMENTING)
        orch.transition_task(task.task_id, WorkflowState.REVIEWING)

        with pytest.raises(RetryLimitExceededError):
            orch.transition_task(task.task_id, WorkflowState.IMPLEMENTING)
        assert orch.get_task("zr-1").state == WorkflowState.REVIEWING
    finally:
        store.close()


def test_wal_reader_recovers_committed_state_while_writer_open(tmp_path: Path) -> None:
    db_path = tmp_path / "wal.db"
    writer = SQLiteTaskEventStore(db_path)
    writer.initialize()
    reader = SQLiteTaskEventStore(db_path)
    reader.initialize()
    try:
        orch_w = Orchestrator(writer)
        orch_w.create_task("WAL visibility", "Reader sees committed state", task_id="wal-1")
        orch_w.transition_task("wal-1", WorkflowState.PLANNING)

        orch_r = Orchestrator(reader)
        recovered = orch_r.get_task("wal-1")
        assert recovered.state == WorkflowState.PLANNING
        assert len(orch_r.get_history("wal-1")) == 2
    finally:
        reader.close()
        writer.close()


def test_concurrent_transitions_reject_stale_worker_via_cas(tmp_path: Path) -> None:
    db_path = tmp_path / "toctou.db"
    setup_store = SQLiteTaskEventStore(db_path)
    setup_store.initialize()
    setup_orch = Orchestrator(setup_store)
    setup_orch.create_task("Race", "Verify linear transitions", max_retries=1, task_id="race-1")
    setup_orch.transition_task("race-1", WorkflowState.PLANNING)
    setup_orch.transition_task("race-1", WorkflowState.IMPLEMENTING)
    setup_orch.transition_task("race-1", WorkflowState.REVIEWING)
    setup_store.close()

    s1 = SQLiteTaskEventStore(db_path)
    s2 = SQLiteTaskEventStore(db_path)
    s1.initialize()
    s2.initialize()
    barrier = threading.Barrier(2)
    orig_1 = s1.get_task
    orig_2 = s2.get_task

    def sync_1(task_id: str) -> TaskRecord | None:
        res = orig_1(task_id)
        barrier.wait(timeout=5)
        return res

    def sync_2(task_id: str) -> TaskRecord | None:
        res = orig_2(task_id)
        barrier.wait(timeout=5)
        return res

    s1.get_task = sync_1  # type: ignore[method-assign]
    s2.get_task = sync_2  # type: ignore[method-assign]
    o1 = Orchestrator(s1)
    o2 = Orchestrator(s2)

    successes: list[WorkflowState] = []
    conflicts: list[ConcurrentModificationError] = []

    def worker(orch: Orchestrator, target: WorkflowState, label: str) -> None:
        try:
            updated = orch.transition_task("race-1", target, actor=label)
            successes.append(updated.state)
        except ConcurrentModificationError as exc:
            conflicts.append(exc)

    t1 = threading.Thread(target=worker, args=(o1, WorkflowState.IMPLEMENTING, "w1"))
    t2 = threading.Thread(target=worker, args=(o2, WorkflowState.VERIFYING, "w2"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    s1.get_task = orig_1  # type: ignore[method-assign]
    events = s1.get_events("race-1")
    final_task = s1.get_task("race-1")
    s1.close()
    s2.close()

    assert len(successes) == 1
    assert len(conflicts) == 1
    assert final_task is not None
    assert final_task.state == successes[0]
    transition_events = [e for e in events if e.event_type == EventType.STATE_TRANSITIONED]
    assert len(transition_events) == 4
    assert transition_events[-1].to_state == successes[0]


def test_shared_sqlite_store_supports_concurrent_threads_and_cleans_exceptions(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "shared_threads.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        orch.create_task("Threads", "Concurrent store writes and reads", task_id="th-1")
        orch.transition_task("th-1", WorkflowState.PLANNING)
        orch.transition_task("th-1", WorkflowState.IMPLEMENTING)

        barrier = threading.Barrier(10)
        errors: list[Exception] = []

        def writer(idx: int) -> None:
            barrier.wait(timeout=5)
            for j in range(15):
                try:
                    orch.record_agent_result(
                        "th-1",
                        AgentResult(
                            role=AgentRole.DEVELOPER,
                            status=ResultStatus.SUCCESS,
                            summary=f"w{idx}-{j}",
                        ),
                    )
                except Exception as exc:
                    errors.append(exc)

        def reader() -> None:
            barrier.wait(timeout=5)
            for _ in range(15):
                try:
                    task = orch.get_task("th-1")
                    events = orch.get_history("th-1")
                    assert task.task_id == "th-1"
                    assert len(events) >= 1
                except Exception as exc:
                    errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)] + [
            threading.Thread(target=reader) for _ in range(4)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        assert errors == []
        events = orch.get_history("th-1")
        assert len(events) == 3 + (6 * 15)
        assert [e.sequence_id for e in events] == list(range(1, len(events) + 1))

        # Duplicate event_id error inside transaction must roll back cleanly for subsequent writes.
        dup_evt = TaskEvent(
            event_id=events[0].event_id,
            task_id="th-1",
            event_type=EventType.AGENT_RESULT_RECORDED,
            actor="developer",
        )
        with pytest.raises(PersistenceError):
            store.append_event(dup_evt)
        assert not store._connect().in_transaction

        orch.record_agent_result(
            "th-1",
            AgentResult(role=AgentRole.DEVELOPER, status=ResultStatus.SUCCESS, summary="after err"),
        )
        assert len(orch.get_history("th-1")) == 3 + (6 * 15) + 1
    finally:
        store.close()


@pytest.mark.parametrize(
    ("state", "role", "status", "target"),
    [
        (WorkflowState.VERIFYING, AgentRole.VERIFIER, ResultStatus.FAILED, WorkflowState.COMPLETED),
        (
            WorkflowState.VERIFYING,
            AgentRole.VERIFIER,
            ResultStatus.FAILED,
            WorkflowState.IMPLEMENTING,
        ),
        (
            WorkflowState.VERIFYING,
            AgentRole.VERIFIER,
            ResultStatus.BLOCKED,
            WorkflowState.COMPLETED,
        ),
        (
            WorkflowState.REVIEWING,
            AgentRole.REVIEWER,
            ResultStatus.CHANGES_REQUESTED,
            WorkflowState.VERIFYING,
        ),
        (
            WorkflowState.REVIEWING,
            AgentRole.REVIEWER,
            ResultStatus.SUCCESS,
            WorkflowState.IMPLEMENTING,
        ),
        (
            WorkflowState.VERIFYING,
            AgentRole.DEVELOPER,
            ResultStatus.SUCCESS,
            WorkflowState.COMPLETED,
        ),
    ],
)
def test_inconsistent_agent_recommendations_rejected(
    tmp_path: Path,
    state: WorkflowState,
    role: AgentRole,
    status: ResultStatus,
    target: WorkflowState,
) -> None:
    store = SQLiteTaskEventStore(tmp_path / f"rec_{state.value}.db")
    store.initialize()
    try:
        orch = Orchestrator(store)
        orch.create_task("Status guard", "Reject inconsistent recommendation", task_id="sg-1")
        chain = [
            WorkflowState.PLANNING,
            WorkflowState.IMPLEMENTING,
            WorkflowState.REVIEWING,
            WorkflowState.VERIFYING,
        ]
        for step in chain:
            orch.transition_task("sg-1", step)
            if step == state:
                break

        with pytest.raises(InvalidStateTransitionError):
            orch.record_agent_result(
                "sg-1",
                AgentResult(
                    role=role,
                    status=status,
                    summary="Inconsistent recommendation",
                    recommended_next_state=target,
                ),
                apply_recommended_transition=True,
            )
        assert orch.get_task("sg-1").state == state
    finally:
        store.close()


def test_provider_step_blocked_outside_active_states_and_approval_requires_human(
    tmp_path: Path,
) -> None:
    store = SQLiteTaskEventStore(tmp_path / "approval_gate.db")
    store.initialize()
    try:
        orch = Orchestrator(store, providers={"mock": MockProvider()})
        orch.create_task("Approval", "Enforce human authorization gate", task_id="ap-1")

        # Cannot run provider step while PENDING
        with pytest.raises(InvalidStateTransitionError):
            orch.execute_provider_step("ap-1", AgentRole.ARCHITECT, "Skip start")

        orch.transition_task("ap-1", WorkflowState.PLANNING)
        orch.transition_task("ap-1", WorkflowState.AWAITING_APPROVAL)

        # Provider step cannot execute or exit AWAITING_APPROVAL
        with pytest.raises(InvalidStateTransitionError):
            orch.execute_provider_step("ap-1", AgentRole.ARCHITECT, "Bypass", apply_transition=True)
        assert orch.get_task("ap-1").state == WorkflowState.AWAITING_APPROVAL

        # Non-human actor cannot transition out of AWAITING_APPROVAL
        with pytest.raises(InvalidStateTransitionError):
            orch.transition_task("ap-1", WorkflowState.IMPLEMENTING, actor="orchestrator")
        with pytest.raises(InvalidStateTransitionError):
            orch.approve_task("ap-1", actor="architect")

        # Human approval records APPROVAL_GRANTED
        approved = orch.approve_task("ap-1", actor="human:alice", reason="Looks safe")
        assert approved.state == WorkflowState.IMPLEMENTING
        assert orch.get_history("ap-1")[-1].event_type == EventType.APPROVAL_GRANTED

        # Pause again and test human rejection back to PLANNING, then to CANCELLED
        orch.transition_task("ap-1", WorkflowState.AWAITING_APPROVAL)
        returned = orch.reject_task(
            "ap-1",
            actor="human:alice",
            reason="Revise architecture",
            return_to_planning=True,
        )
        assert returned.state == WorkflowState.PLANNING
        assert orch.get_history("ap-1")[-1].event_type == EventType.APPROVAL_REJECTED

        orch.transition_task("ap-1", WorkflowState.AWAITING_APPROVAL)
        cancelled = orch.reject_task("ap-1", actor="human", reason="Abort")
        assert cancelled.state == WorkflowState.CANCELLED
        assert orch.get_history("ap-1")[-1].event_type == EventType.APPROVAL_REJECTED
    finally:
        store.close()


def test_provider_step_persists_token_usage_metadata_and_validates_response(
    tmp_path: Path,
) -> None:
    store = SQLiteTaskEventStore(tmp_path / "usage.db")
    store.initialize()
    try:
        orch = Orchestrator(store, providers={"mock": MockProvider()})
        orch.create_task("Usage", "Persist token metadata", task_id="usg-1")
        orch.transition_task("usg-1", WorkflowState.PLANNING)
        _, resp1 = orch.execute_provider_step(
            "usg-1",
            AgentRole.ARCHITECT,
            "Plan usage tracking",
            timeout_seconds=15.0,
        )
        _, resp2 = orch.execute_provider_step(
            "usg-1",
            AgentRole.DEVELOPER,
            "Implement feature",
        )

        result_events = [
            e for e in orch.get_history("usg-1") if e.event_type == EventType.AGENT_RESULT_RECORDED
        ]
        assert len(result_events) == 2
        assert result_events[0].payload["usage"] == resp1.usage.model_dump(mode="json")
        assert result_events[0].payload["raw_response_id"] == resp1.raw_response_id
        assert result_events[0].payload["request_id"] == resp1.request_id
        assert result_events[0].payload["latency_ms"] >= 0.0

        total_usage = orch.get_task_token_usage("usg-1")
        assert total_usage.input_tokens == resp1.usage.input_tokens + resp2.usage.input_tokens
        assert total_usage.output_tokens == resp1.usage.output_tokens + resp2.usage.output_tokens

        # Mismatched request_id or role from untrusted adapter must fail and emit PROVIDER_FAILED.
        class BadIdProvider:
            name = "bad_id"
            model_name = "bad-v1"

            def execute(self, request: ProviderRequest) -> ProviderResponse:
                return ProviderResponse(
                    request_id="wrong-id",
                    provider_name=self.name,
                    model_name=self.model_name,
                    agent_result=AgentResult(
                        role=request.role,
                        status=ResultStatus.SUCCESS,
                        summary="Spoofed id",
                    ),
                    usage=TokenUsage(input_tokens=1, output_tokens=1),
                )

        orch.register_provider(BadIdProvider())
        with pytest.raises(ProviderError, match="Mismatched request_id"):
            orch.execute_provider_step(
                "usg-1", AgentRole.REVIEWER, "Review", provider_name="bad_id"
            )
        assert orch.get_history("usg-1")[-1].event_type == EventType.PROVIDER_FAILED
    finally:
        store.close()


def test_store_integrity_mismatch_rollback_and_corruption_handling(tmp_path: Path) -> None:
    db_path = tmp_path / "mismatch.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        t1 = TaskRecord(task_id="a", title="A", description="DA")
        t2 = TaskRecord(task_id="b", title="B", description="DB")
        store.create_task(
            t1,
            TaskEvent(event_id="e1", task_id="a", event_type=EventType.TASK_CREATED, actor="human"),
        )
        store.create_task(
            t2,
            TaskEvent(event_id="e2", task_id="b", event_type=EventType.TASK_CREATED, actor="human"),
        )

        # Mismatched task/event ID rejected in both create_task and update_task_and_append_event
        with pytest.raises(PersistenceError, match="mismatch"):
            store.create_task(
                TaskRecord(task_id="c", title="C", description="DC"),
                TaskEvent(
                    event_id="e-mismatch",
                    task_id="other",
                    event_type=EventType.TASK_CREATED,
                    actor="human",
                ),
            )
        assert store.get_task("c") is None

        with pytest.raises(PersistenceError, match="mismatch"):
            store.update_task_and_append_event(
                t1.model_copy(update={"title": "Updated A"}),
                TaskEvent(
                    event_id="e3",
                    task_id="b",
                    event_type=EventType.STATE_TRANSITIONED,
                    from_state=WorkflowState.PENDING,
                    to_state=WorkflowState.PENDING,
                    actor="orchestrator",
                ),
                expected_task=t1,
            )
        assert store.get_task("a").title == "A"  # type: ignore[union-attr]
        assert store.get_task("a").state == WorkflowState.PENDING  # type: ignore[union-attr]
        assert len(store.get_events("b")) == 1

        # Duplicate event_id in create_task raises PersistenceError (not TaskAlreadyExistsError)
        # and rolls back task insertion cleanly.
        with pytest.raises(PersistenceError):
            store.create_task(
                TaskRecord(task_id="d", title="D", description="DD"),
                TaskEvent(
                    event_id="e1",
                    task_id="d",
                    event_type=EventType.TASK_CREATED,
                    actor="human",
                ),
            )
        assert store.get_task("d") is None
    finally:
        store.close()

    # Corrupt JSON and unsupported schema version wrap cleanly in PersistenceError.
    raw = sqlite3.connect(str(db_path))
    raw.execute("UPDATE tasks SET metadata_json = '{corrupt' WHERE task_id = 'a'")
    raw.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (99, datetime('now'))")
    raw.commit()
    raw.close()

    reopened = SQLiteTaskEventStore(db_path)
    try:
        with pytest.raises(PersistenceError, match="Unsupported SQLite schema version 99"):
            reopened.initialize()
        with pytest.raises(PersistenceError):
            reopened.get_task("a")
    finally:
        reopened.close()


def test_secrets_redacted_across_sqlite_persistence(tmp_path: Path) -> None:
    store = SQLiteTaskEventStore(tmp_path / "secrets.db")
    store.initialize()
    try:
        provider = MockProvider(
            scripted_results=[
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary=f"Used key {FAKE_ANTHROPIC} by mistake",
                    recommended_next_state=WorkflowState.IMPLEMENTING,
                    metadata={"api_key": "raw_inline_secret"},
                )
            ]
        )
        orch = Orchestrator(store, providers={"mock": provider})
        task = orch.create_task(
            "Secret scrub",
            f"Description referencing {FAKE_OPENAI}",
            metadata={"api_key": FAKE_OPENAI, "safe": "ok"},
            task_id="sec-1",
        )
        assert FAKE_OPENAI not in task.description
        assert task.metadata["api_key"] == "[REDACTED]"

        orch.transition_task("sec-1", WorkflowState.PLANNING)
        orch.execute_provider_step("sec-1", AgentRole.ARCHITECT, "Plan")
    finally:
        store.close()

    raw = sqlite3.connect(str(tmp_path / "secrets.db"))
    rows = raw.execute("SELECT payload_json FROM task_events WHERE task_id = 'sec-1'").fetchall()
    task_row = raw.execute(
        "SELECT description, metadata_json FROM tasks WHERE task_id = 'sec-1'"
    ).fetchone()
    raw.close()

    all_text = " ".join([task_row[0], task_row[1], *(r[0] for r in rows)])
    assert FAKE_OPENAI not in all_text
    assert FAKE_ANTHROPIC not in all_text
    assert "raw_inline_secret" not in all_text


def test_run_mock_lifecycle_halts_on_no_progress_and_scales_with_retries(tmp_path: Path) -> None:
    store = SQLiteTaskEventStore(tmp_path / "lifecycle.db")
    store.initialize()
    try:
        # 1. recommended_next_state=None must fail immediately after 1 provider call (not spin 20x)
        stagnant = MockProvider(
            scripted_results=[
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Stuck without recommendation",
                    recommended_next_state=None,
                )
            ]
        )
        orch1 = Orchestrator(store, providers={"mock": stagnant})
        orch1.create_task("Stagnant", "Detect no progress", task_id="st-1")
        done1 = orch1.run_mock_lifecycle("st-1")
        assert done1.state == WorkflowState.FAILED
        assert len(stagnant.requests) == 1

        # 2. BLOCKED without target pauses cleanly in AWAITING_APPROVAL after 1 call
        blocked = MockProvider(
            scripted_results=[
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.BLOCKED,
                    summary="Need human input",
                    recommended_next_state=None,
                )
            ]
        )
        orch2 = Orchestrator(store, providers={"mock": blocked})
        orch2.create_task("Blocked", "Pause on blocked", task_id="st-2")
        done2 = orch2.run_mock_lifecycle("st-2")
        assert done2.state == WorkflowState.AWAITING_APPROVAL
        assert len(blocked.requests) == 1

        # 3. High max_retries (6 -> 22+ steps) completes cleanly without arbitrary 20-step ceiling
        scripted: list[AgentResult] = [
            AgentResult(
                role=AgentRole.ARCHITECT,
                status=ResultStatus.SUCCESS,
                summary="Planned",
                recommended_next_state=WorkflowState.IMPLEMENTING,
            )
        ]
        for _ in range(6):
            scripted.extend(
                [
                    AgentResult(
                        role=AgentRole.DEVELOPER,
                        status=ResultStatus.SUCCESS,
                        summary="Impl",
                        recommended_next_state=WorkflowState.REVIEWING,
                    ),
                    AgentResult(
                        role=AgentRole.REVIEWER,
                        status=ResultStatus.CHANGES_REQUESTED,
                        summary="Retry",
                        recommended_next_state=WorkflowState.IMPLEMENTING,
                    ),
                ]
            )
        high_retry = MockProvider(scripted_results=scripted)
        orch3 = Orchestrator(store, providers={"mock": high_retry})
        orch3.create_task("Many retries", "Support max_retries=6", max_retries=6, task_id="st-3")
        done3 = orch3.run_mock_lifecycle("st-3")
        assert done3.state == WorkflowState.COMPLETED
        assert done3.retry_count == 6
    finally:
        store.close()


def test_cli_handles_invalid_env_max_retries_and_approval_commands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = os.environ.copy()
    env["AUTOFOUNDRY_MAX_RETRIES"] = "notanint"
    proc = subprocess.run(
        [sys.executable, "-m", "autofoundry.cli", "doctor"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 1
    assert "Traceback (most recent call last):" not in proc.stderr
    assert "Error:" in proc.stderr

    # Bounded max_retries on TaskRecord & CLI
    with pytest.raises(ValidationError):
        TaskRecord(task_id="x", title="T", description="D", max_retries=21)

    db_path = tmp_path / "cli_approval.db"
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "task",
                "create",
                "--task-id",
                "c1",
                "--title",
                "CLI Approval",
                "--description",
                "Test CLI approve/reject",
            ]
        )
        == 0
    )
    assert cli_main(["--db", str(db_path), "task", "transition", "c1", "--to", "PLANNING"]) == 0
    assert (
        cli_main(["--db", str(db_path), "task", "transition", "c1", "--to", "AWAITING_APPROVAL"])
        == 0
    )
    _ = capsys.readouterr()

    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "approve",
                "c1",
                "--actor",
                "human:reviewer",
            ]
        )
        == 0
    )
    approved = json.loads(capsys.readouterr().out)
    assert approved["state"] == "IMPLEMENTING"


def test_approval_authorizer_boundary_and_ai_human_claim_blocked(tmp_path: Path) -> None:
    # 1. Default TrustedLocalUserAuthorizer logs explicit unauthenticated local-CLI metadata
    #    and blocks AI AgentResult submissions claiming AgentRole.HUMAN.
    store1 = SQLiteTaskEventStore(tmp_path / "auth_local.db")
    store1.initialize()
    try:
        orch1 = Orchestrator(store1, providers={"mock": MockProvider()})
        orch1.create_task("Auth boundary", "Check trusted local vs auth", task_id="au-1")
        orch1.transition_task("au-1", WorkflowState.PLANNING)
        orch1.transition_task("au-1", WorkflowState.AWAITING_APPROVAL)

        with pytest.raises(InvalidStateTransitionError):
            orch1.record_agent_result(
                "au-1",
                AgentResult(
                    role=AgentRole.HUMAN,
                    status=ResultStatus.SUCCESS,
                    summary="Spoofed AI human approval",
                    recommended_next_state=WorkflowState.IMPLEMENTING,
                ),
                apply_recommended_transition=True,
            )
        assert orch1.get_task("au-1").state == WorkflowState.AWAITING_APPROVAL
        events = orch1.get_history("au-1")
        assert events[-1].event_type == EventType.AGENT_RESULT_REJECTED
        assert not any(e.event_type == EventType.AGENT_RESULT_RECORDED for e in events)

        approved = orch1.approve_task("au-1", actor="human:alice", reason="Verified locally")
        assert approved.state == WorkflowState.IMPLEMENTING
        grant_evt = orch1.get_history("au-1")[-1]
        assert grant_evt.event_type == EventType.APPROVAL_GRANTED
        assert grant_evt.payload["auth_method"] == "trusted_local_cli_unauthenticated"
        assert grant_evt.payload["principal_id"] == "human:alice"
    finally:
        store1.close()

    # 2. Custom cryptographic ApprovalAuthorizer enforces token verification cleanly.
    expected_sig = "-".join(["signed", "ok", "01"])

    class TokenAuthorizer:
        def authorize_approval(
            self,
            *,
            task: TaskRecord,
            claimed_actor: str,
            target_state: WorkflowState,
            approval_token: str | None = None,
        ) -> AuthorizationResult:
            if approval_token == expected_sig:
                return AuthorizationResult(
                    authorized=True,
                    principal_id=f"verified:{claimed_actor}",
                    auth_method="signed_token",
                    reason="Signature verified",
                )
            return AuthorizationResult(
                authorized=False,
                principal_id=claimed_actor,
                auth_method="signed_token",
                reason="Missing or invalid approval token.",
            )

    store2 = SQLiteTaskEventStore(tmp_path / "auth_token.db")
    store2.initialize()
    try:
        orch2 = Orchestrator(store2, authorizer=TokenAuthorizer())
        orch2.create_task("Remote auth", "Require valid token", task_id="au-2")
        orch2.transition_task("au-2", WorkflowState.PLANNING)
        orch2.transition_task("au-2", WorkflowState.AWAITING_APPROVAL)

        with pytest.raises(AuthorizationError, match="Missing or invalid approval token"):
            orch2.approve_task("au-2", actor="human:alice")
        assert orch2.get_task("au-2").state == WorkflowState.AWAITING_APPROVAL

        approved2 = orch2.approve_task(
            "au-2",
            actor="human:alice",
            approval_token=expected_sig,
        )
        assert approved2.state == WorkflowState.IMPLEMENTING
        grant_evt2 = orch2.get_history("au-2")[-1]
        assert grant_evt2.payload["auth_method"] == "signed_token"
        assert grant_evt2.payload["principal_id"] == "verified:human:alice"
    finally:
        store2.close()


def test_full_sqlite_field_redaction_and_identifier_preservation(tmp_path: Path) -> None:
    db_path = tmp_path / "full_redact.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store, providers={"mock": MockProvider()})

        # Normal identifier containing 'token' word must NOT be corrupted.
        task = orch.create_task(
            f"Fix https://ci:dbPass99@repo.local with {FAKE_OPENAI}",
            'Payload {"api_key": "nestedJsonSecret77"}',
            metadata={
                "nested": [{"x-api-key": "hdrVal88"}, "Authorization: Basic dXNlcjpwYXNz"],
                "input_tokens": 50,
            },
            actor="human:token-admin Bearer fake_actor_bearer_99",
            task_id="token-service-v2",
        )
        assert task.task_id == "token-service-v2"

        orch.transition_task(
            "token-service-v2",
            WorkflowState.PLANNING,
            actor=f"orchestrator:{FAKE_ANTHROPIC}",
            reason="Start planning with x-goog-api-key=AIzaFakeGeminiApiKey0123456789abcdef",
        )
        orch.record_agent_result(
            "token-service-v2",
            AgentResult(
                role=AgentRole.ARCHITECT,
                status=ResultStatus.SUCCESS,
                summary="Drafted spec cleanly",
                artifacts=['secret_config={"password": "has spaces inside"}'],
            ),
            actor=f"architect:{FAKE_OPENAI}",
        )

        # Identifier carrying an actual vendor token prefix must be rejected.
        with pytest.raises(PersistenceError, match="secret credential token"):
            orch.create_task("Bad ID", "Should fail", task_id=FAKE_OPENAI)
    finally:
        store.close()

    raw = sqlite3.connect(str(db_path))
    task_row = raw.execute(
        "SELECT task_id, title, description, metadata_json FROM tasks WHERE task_id = ?",
        ("token-service-v2",),
    ).fetchone()
    event_rows = raw.execute(
        "SELECT actor, payload_json FROM task_events WHERE task_id = ?",
        ("token-service-v2",),
    ).fetchall()
    raw.close()

    assert task_row[0] == "token-service-v2"
    blob = " ".join(
        [
            task_row[1],
            task_row[2],
            task_row[3],
            *(r[0] for r in event_rows),
            *(r[1] for r in event_rows),
        ]
    )
    for secret in (
        FAKE_OPENAI,
        FAKE_ANTHROPIC,
        "dbPass99",
        "nestedJsonSecret77",
        "hdrVal88",
        "dXNlcjpwYXNz",
        "fake_actor_bearer_99",
        "AIzaFakeGeminiApiKey0123456789abcdef",
        "has spaces inside",
    ):
        assert secret not in blob
    assert "human:token-admin" in event_rows[0][0]


def test_rejected_agent_result_audit_and_atomic_db_rollback(tmp_path: Path) -> None:
    db_path = tmp_path / "atomic_reject.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store, providers={"mock": MockProvider()})
        orch.create_task("Atomic audit", "Verify rejected events & rollback", task_id="ar-1")
        orch.transition_task("ar-1", WorkflowState.PLANNING)

        # Invalid recommendation logs AGENT_RESULT_REJECTED with reason, zero AGENT_RESULT_RECORDED.
        with pytest.raises(InvalidStateTransitionError):
            orch.record_agent_result(
                "ar-1",
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Skip to COMPLETED",
                    recommended_next_state=WorkflowState.COMPLETED,
                ),
                apply_recommended_transition=True,
                provider_metadata={"usage": {"input_tokens": 500, "output_tokens": 200}},
            )

        events = orch.get_history("ar-1")
        assert events[-1].event_type == EventType.AGENT_RESULT_REJECTED
        assert "reason" in events[-1].payload
        assert events[-1].payload["submitted_result"]["summary"] == "Skip to COMPLETED"
        assert not any(e.event_type == EventType.AGENT_RESULT_RECORDED for e in events)
        assert orch.get_task_token_usage("ar-1").total_tokens == 0

        # Simulated persistence failure mid-multi-event transaction must roll back completely.
        orig_insert = store._insert_event
        calls = 0

        def fail_second_event(conn: sqlite3.Connection, event: TaskEvent) -> TaskEvent:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise sqlite3.OperationalError("simulated disk full on 2nd event")
            return orig_insert(conn, event)

        store._insert_event = fail_second_event  # type: ignore[method-assign]
        with pytest.raises(PersistenceError, match="simulated disk full"):
            orch.record_agent_result(
                "ar-1",
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Valid plan that fails mid-commit",
                    recommended_next_state=WorkflowState.IMPLEMENTING,
                ),
                apply_recommended_transition=True,
            )
        store._insert_event = orig_insert  # type: ignore[method-assign]

        assert orch.get_task("ar-1").state == WorkflowState.PLANNING
        post_events = orch.get_history("ar-1")
        assert not any(e.event_type == EventType.AGENT_RESULT_RECORDED for e in post_events)
        assert not any(
            e.event_type == EventType.STATE_TRANSITIONED
            and e.to_state == WorkflowState.IMPLEMENTING
            for e in post_events
        )
    finally:
        store.close()


_EXPECTED_STAGE_ROLE = {
    WorkflowState.PLANNING: AgentRole.ARCHITECT,
    WorkflowState.IMPLEMENTING: AgentRole.DEVELOPER,
    WorkflowState.REVIEWING: AgentRole.REVIEWER,
    WorkflowState.VERIFYING: AgentRole.VERIFIER,
}

_INVALID_STATE_ROLE_CASES = [
    (state, role)
    for state in (
        WorkflowState.PENDING,
        WorkflowState.PLANNING,
        WorkflowState.AWAITING_APPROVAL,
        WorkflowState.IMPLEMENTING,
        WorkflowState.REVIEWING,
        WorkflowState.VERIFYING,
    )
    for role in AgentRole
    if _EXPECTED_STAGE_ROLE.get(state) != role
]


@pytest.mark.parametrize(("state", "wrong_role"), _INVALID_STATE_ROLE_CASES)
def test_stage_role_mapping_blocks_wrong_role_before_provider_and_on_external_results(
    tmp_path: Path,
    state: WorkflowState,
    wrong_role: AgentRole,
) -> None:
    store = SQLiteTaskEventStore(tmp_path / f"sr_{state.value}_{wrong_role.value}.db")
    store.initialize()
    try:
        provider = MockProvider()
        orch = Orchestrator(store, providers={"mock": provider})
        orch.create_task("Stage role", "Enforce role mapping", task_id="sr-1")

        path_to_state: dict[WorkflowState, list[WorkflowState]] = {
            WorkflowState.PENDING: [],
            WorkflowState.PLANNING: [WorkflowState.PLANNING],
            WorkflowState.AWAITING_APPROVAL: [
                WorkflowState.PLANNING,
                WorkflowState.AWAITING_APPROVAL,
            ],
            WorkflowState.IMPLEMENTING: [WorkflowState.PLANNING, WorkflowState.IMPLEMENTING],
            WorkflowState.REVIEWING: [
                WorkflowState.PLANNING,
                WorkflowState.IMPLEMENTING,
                WorkflowState.REVIEWING,
            ],
            WorkflowState.VERIFYING: [
                WorkflowState.PLANNING,
                WorkflowState.IMPLEMENTING,
                WorkflowState.REVIEWING,
                WorkflowState.VERIFYING,
            ],
        }
        for step in path_to_state[state]:
            orch.transition_task("sr-1", step)

        # 1. execute_provider_step must reject before calling provider or logging request
        with pytest.raises(InvalidStateTransitionError):
            orch.execute_provider_step("sr-1", wrong_role, "Do wrong stage work")
        assert len(provider.requests) == 0
        assert not any(
            e.event_type == EventType.PROVIDER_REQUESTED for e in orch.get_history("sr-1")
        )

        # 2. External record_agent_result with NO recommended_next_state cannot bypass validation
        with pytest.raises(InvalidStateTransitionError):
            orch.record_agent_result(
                "sr-1",
                AgentResult(
                    role=wrong_role,
                    status=ResultStatus.SUCCESS,
                    summary="Attempting role bypass without next state",
                    recommended_next_state=None,
                ),
                apply_recommended_transition=False,
            )
        assert not any(
            e.event_type == EventType.AGENT_RESULT_RECORDED for e in orch.get_history("sr-1")
        )
        assert orch.get_history("sr-1")[-1].event_type == EventType.AGENT_RESULT_REJECTED
    finally:
        store.close()


def test_cross_store_concurrency_blocks_stale_agent_result_in_planning(tmp_path: Path) -> None:
    db_path = tmp_path / "stale_result_race.db"
    setup_store = SQLiteTaskEventStore(db_path)
    setup_store.initialize()
    setup_orch = Orchestrator(setup_store)
    setup_orch.create_task("Cross-store race", "Validate CAS on append", task_id="race-ca-1")
    setup_orch.transition_task("race-ca-1", WorkflowState.PLANNING)
    setup_store.close()

    store_a = SQLiteTaskEventStore(db_path)
    store_b = SQLiteTaskEventStore(db_path)
    store_a.initialize()
    store_b.initialize()

    worker_a_validated = threading.Event()
    worker_b_transitioned = threading.Event()
    orig_append_a = store_a.append_event_if_task_matches

    def gated_append_a(
        event: TaskEvent,
        *,
        expected_state: WorkflowState,
        expected_retry_count: int,
    ) -> TaskEvent:
        worker_a_validated.set()
        assert worker_b_transitioned.wait(timeout=5)
        return orig_append_a(
            event,
            expected_state=expected_state,
            expected_retry_count=expected_retry_count,
        )

    store_a.append_event_if_task_matches = gated_append_a  # type: ignore[method-assign]
    orch_a = Orchestrator(store_a)
    orch_b = Orchestrator(store_b)

    a_outcome: list[BaseException] = []

    def worker_a() -> None:
        try:
            orch_a.record_agent_result(
                "race-ca-1",
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Stale PLANNING result",
                    recommended_next_state=None,
                ),
                apply_recommended_transition=False,
            )
        except BaseException as exc:
            a_outcome.append(exc)

    def worker_b() -> None:
        assert worker_a_validated.wait(timeout=5)
        orch_b.transition_task(
            "race-ca-1",
            WorkflowState.IMPLEMENTING,
            actor="architect",
            reason="Moved to implementing",
            payload={"newer_marker": "preserved"},
        )
        worker_b_transitioned.set()

    ta = threading.Thread(target=worker_a)
    tb = threading.Thread(target=worker_b)
    ta.start()
    tb.start()
    ta.join()
    tb.join()
    store_a.close()
    store_b.close()

    assert len(a_outcome) == 1
    assert isinstance(a_outcome[0], ConcurrentModificationError)
    assert a_outcome[0].expected_state == "PLANNING"
    assert a_outcome[0].actual_state == "IMPLEMENTING"

    # Raw SQLite verification of state, metadata preservation, and exact event ordering
    raw = sqlite3.connect(str(db_path))
    task_row = raw.execute(
        "SELECT state, retry_count FROM tasks WHERE task_id = 'race-ca-1'"
    ).fetchone()
    event_rows = raw.execute(
        "SELECT sequence_id, event_type, from_state, to_state, actor "
        "FROM task_events WHERE task_id = 'race-ca-1' ORDER BY sequence_id ASC"
    ).fetchall()
    raw.close()

    assert task_row == ("IMPLEMENTING", 0)
    assert [(r[0], r[1], r[2], r[3]) for r in event_rows] == [
        (1, "task.created", None, "PENDING"),
        (2, "task.state_transitioned", "PENDING", "PLANNING"),
        (3, "task.state_transitioned", "PLANNING", "IMPLEMENTING"),
    ]


def test_cross_store_concurrency_blocks_stale_rejected_event_from_and_to_states(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stale_reject_race.db"
    setup_store = SQLiteTaskEventStore(db_path)
    setup_store.initialize()
    setup_orch = Orchestrator(setup_store)
    setup_orch.create_task("Stale reject", "No stale from_state", task_id="race-rej-1")
    setup_orch.transition_task("race-rej-1", WorkflowState.PLANNING)
    setup_store.close()

    store_a = SQLiteTaskEventStore(db_path)
    store_b = SQLiteTaskEventStore(db_path)
    store_a.initialize()
    store_b.initialize()

    worker_a_ready = threading.Event()
    worker_b_done = threading.Event()
    orig_append_a = store_a.append_event_if_task_matches

    def gated_reject_append_a(
        event: TaskEvent,
        *,
        expected_state: WorkflowState,
        expected_retry_count: int,
    ) -> TaskEvent:
        worker_a_ready.set()
        assert worker_b_done.wait(timeout=5)
        return orig_append_a(
            event,
            expected_state=expected_state,
            expected_retry_count=expected_retry_count,
        )

    store_a.append_event_if_task_matches = gated_reject_append_a  # type: ignore[method-assign]
    orch_a = Orchestrator(store_a)
    orch_b = Orchestrator(store_b)
    a_outcome: list[BaseException] = []

    def worker_a() -> None:
        try:
            orch_a.record_agent_result(
                "race-rej-1",
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Invalid recommendation against stale snapshot",
                    recommended_next_state=WorkflowState.COMPLETED,
                ),
                apply_recommended_transition=False,
            )
        except BaseException as exc:
            a_outcome.append(exc)

    def worker_b() -> None:
        assert worker_a_ready.wait(timeout=5)
        orch_b.transition_task("race-rej-1", WorkflowState.IMPLEMENTING)
        worker_b_done.set()

    ta = threading.Thread(target=worker_a)
    tb = threading.Thread(target=worker_b)
    ta.start()
    tb.start()
    ta.join()
    tb.join()
    store_a.close()
    store_b.close()

    assert len(a_outcome) == 1
    assert isinstance(a_outcome[0], ConcurrentModificationError)

    raw = sqlite3.connect(str(db_path))
    event_rows = raw.execute(
        "SELECT sequence_id, event_type, from_state, to_state "
        "FROM task_events WHERE task_id = 'race-rej-1' ORDER BY sequence_id ASC"
    ).fetchall()
    raw.close()
    assert event_rows == [
        (1, "task.created", None, "PENDING"),
        (2, "task.state_transitioned", "PENDING", "PLANNING"),
        (3, "task.state_transitioned", "PLANNING", "IMPLEMENTING"),
    ]


@pytest.mark.parametrize("apply_transition", [True, False])
@pytest.mark.parametrize(
    ("state", "role", "status", "bad_target", "expected_exc"),
    [
        (
            WorkflowState.PLANNING,
            AgentRole.ARCHITECT,
            ResultStatus.SUCCESS,
            WorkflowState.COMPLETED,
            InvalidStateTransitionError,
        ),
        (
            WorkflowState.PLANNING,
            AgentRole.ARCHITECT,
            ResultStatus.SUCCESS,
            WorkflowState.VERIFYING,
            InvalidStateTransitionError,
        ),
        (
            WorkflowState.REVIEWING,
            AgentRole.REVIEWER,
            ResultStatus.SUCCESS,
            WorkflowState.IMPLEMENTING,
            InvalidStateTransitionError,
        ),
        (
            WorkflowState.REVIEWING,
            AgentRole.REVIEWER,
            ResultStatus.CHANGES_REQUESTED,
            WorkflowState.IMPLEMENTING,
            RetryLimitExceededError,
        ),
    ],
)
def test_invalid_recommendations_rejected_for_both_apply_flags(
    tmp_path: Path,
    apply_transition: bool,
    state: WorkflowState,
    role: AgentRole,
    status: ResultStatus,
    bad_target: WorkflowState,
    expected_exc: type[Exception],
) -> None:
    store = SQLiteTaskEventStore(tmp_path / f"rec_uncond_{state.value}_{apply_transition}.db")
    store.initialize()
    try:
        orch = Orchestrator(store)
        orch.create_task("Validate rec", "Reject invalid rec always", max_retries=0, task_id="vr-1")
        for step in (WorkflowState.PLANNING, WorkflowState.IMPLEMENTING, WorkflowState.REVIEWING):
            orch.transition_task("vr-1", step)
            if step == state:
                break

        with pytest.raises(expected_exc):
            orch.record_agent_result(
                "vr-1",
                AgentResult(
                    role=role,
                    status=status,
                    summary="Invalid target recommendation",
                    recommended_next_state=bad_target,
                ),
                apply_recommended_transition=apply_transition,
                provider_metadata={"usage": {"input_tokens": 300, "output_tokens": 120}},
            )

        assert orch.get_task("vr-1").state == state
        events = orch.get_history("vr-1")
        assert events[-1].event_type == EventType.AGENT_RESULT_REJECTED
        assert events[-1].from_state == state
        assert events[-1].to_state == state
        assert not any(e.event_type == EventType.AGENT_RESULT_RECORDED for e in events)
        assert orch.get_task_token_usage("vr-1").total_tokens == 0
    finally:
        store.close()


def test_valid_recommendation_with_apply_false_records_accepted_without_transition(
    tmp_path: Path,
) -> None:
    store = SQLiteTaskEventStore(tmp_path / "rec_valid_no_apply.db")
    store.initialize()
    try:
        orch = Orchestrator(store)
        orch.create_task("Valid no apply", "Record accepted without transition", task_id="vna-1")
        orch.transition_task("vna-1", WorkflowState.PLANNING)

        updated = orch.record_agent_result(
            "vna-1",
            AgentResult(
                role=AgentRole.ARCHITECT,
                status=ResultStatus.SUCCESS,
                summary="Valid plan",
                recommended_next_state=WorkflowState.IMPLEMENTING,
            ),
            apply_recommended_transition=False,
            provider_metadata={"usage": {"input_tokens": 42, "output_tokens": 18}},
        )
        assert updated.state == WorkflowState.PLANNING
        events = orch.get_history("vna-1")
        assert events[-1].event_type == EventType.AGENT_RESULT_RECORDED
        assert orch.get_task_token_usage("vna-1").total_tokens == 60
    finally:
        store.close()


def test_cross_store_workflow_transition_preserves_newer_title_and_metadata(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "aud20_preserve.db"
    setup_store = SQLiteTaskEventStore(db_path)
    setup_store.initialize()
    setup_orch = Orchestrator(setup_store)
    setup_orch.create_task(
        "Old Title",
        "Initial description",
        task_id="aud20-1",
        metadata={"k": "old", "phase": "init"},
    )
    setup_orch.transition_task("aud20-1", WorkflowState.PLANNING)
    setup_store.close()

    store_a = SQLiteTaskEventStore(db_path)
    store_b = SQLiteTaskEventStore(db_path)
    store_a.initialize()
    store_b.initialize()

    a_read_snapshot = threading.Event()
    b_committed_edit = threading.Event()
    orig_get_a = store_a.get_task

    def coordinated_get_a(task_id: str) -> TaskRecord | None:
        snap = orig_get_a(task_id)
        if (
            snap is not None
            and snap.state == WorkflowState.PLANNING
            and not a_read_snapshot.is_set()
        ):
            a_read_snapshot.set()
            assert b_committed_edit.wait(timeout=5)
        return snap

    store_a.get_task = coordinated_get_a  # type: ignore[method-assign]
    orch_a = Orchestrator(store_a)
    a_results: list[TaskRecord] = []

    def worker_a() -> None:
        updated = orch_a.record_agent_result(
            "aud20-1",
            AgentResult(
                role=AgentRole.ARCHITECT,
                status=ResultStatus.SUCCESS,
                summary="Architecture complete using older snapshot",
                recommended_next_state=WorkflowState.IMPLEMENTING,
            ),
            apply_recommended_transition=True,
            provider_metadata={"usage": {"input_tokens": 50, "output_tokens": 25}},
        )
        a_results.append(updated)

    def worker_b() -> None:
        assert a_read_snapshot.wait(timeout=5)
        snap_b = store_b.get_task("aud20-1")
        assert snap_b is not None
        assert snap_b.title == "Old Title"
        edited = snap_b.model_copy(
            update={
                "title": "Worker B Title",
                "metadata": {"k": "new", "owner": "worker-b"},
                "updated_at": utc_now(),
            }
        )
        store_b.update_task_and_append_event(
            edited,
            TaskEvent(
                event_id="evt-b-edit",
                task_id="aud20-1",
                event_type=EventType.STATE_TRANSITIONED,
                from_state=WorkflowState.PLANNING,
                to_state=WorkflowState.PLANNING,
                actor="human:editor-b",
                payload={"reason": "Updated title and metadata"},
            ),
            expected_task=snap_b,
        )
        b_committed_edit.set()

    ta = threading.Thread(target=worker_a)
    tb = threading.Thread(target=worker_b)
    ta.start()
    tb.start()
    ta.join()
    tb.join()

    store_a.get_task = orig_get_a  # type: ignore[method-assign]
    final_from_store = store_a.get_task("aud20-1")
    token_usage = orch_a.get_task_token_usage("aud20-1")
    store_a.close()
    store_b.close()

    assert len(a_results) == 1
    assert a_results[0].state == WorkflowState.IMPLEMENTING
    assert a_results[0].title == "Worker B Title"
    assert a_results[0].metadata == {"k": "new", "owner": "worker-b"}
    assert final_from_store == a_results[0]
    assert token_usage.total_tokens == 75

    raw = sqlite3.connect(str(db_path))
    row = raw.execute(
        "SELECT title, description, state, retry_count, max_retries, metadata_json "
        "FROM tasks WHERE task_id = 'aud20-1'"
    ).fetchone()
    event_rows = raw.execute(
        "SELECT sequence_id, event_type, from_state, to_state, actor "
        "FROM task_events WHERE task_id = 'aud20-1' ORDER BY sequence_id ASC"
    ).fetchall()
    raw.close()

    assert row is not None
    assert row[0] == "Worker B Title"
    assert row[1] == "Initial description"
    assert row[2] == "IMPLEMENTING"
    assert row[3] == 0
    assert row[4] == 3
    assert json.loads(row[5]) == {"k": "new", "owner": "worker-b"}
    assert [tuple(r) for r in event_rows] == [
        (1, "task.created", None, "PENDING", "human"),
        (2, "task.state_transitioned", "PENDING", "PLANNING", "orchestrator"),
        (3, "task.state_transitioned", "PLANNING", "PLANNING", "human:editor-b"),
        (4, "agent.result_recorded", "PLANNING", "PLANNING", "architect"),
        (5, "task.state_transitioned", "PLANNING", "IMPLEMENTING", "architect"),
    ]


def test_cross_store_concurrent_full_projection_edits_detect_field_conflicts(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "aud20_full_cas_race.db"
    setup_store = SQLiteTaskEventStore(db_path)
    setup_store.initialize()
    setup_orch = Orchestrator(setup_store)
    setup_orch.create_task("Initial", "Desc 0", task_id="aud20-edit-1", metadata={"v": 0})
    setup_orch.transition_task("aud20-edit-1", WorkflowState.PLANNING)
    setup_store.close()

    store_1 = SQLiteTaskEventStore(db_path)
    store_2 = SQLiteTaskEventStore(db_path)
    store_1.initialize()
    store_2.initialize()
    barrier = threading.Barrier(2)

    winners: list[str] = []
    conflicts: list[ConcurrentModificationError] = []

    def editor(store: SQLiteTaskEventStore, label: str, updates: dict[str, object]) -> None:
        snap = store.get_task("aud20-edit-1")
        assert snap is not None
        barrier.wait(timeout=5)
        edited = snap.model_copy(
            update={**updates, "updated_at": snap.updated_at + timedelta(seconds=1)}
        )
        try:
            store.update_task_and_append_event(
                edited,
                TaskEvent(
                    event_id=f"evt-edit-{label}",
                    task_id="aud20-edit-1",
                    event_type=EventType.STATE_TRANSITIONED,
                    from_state=WorkflowState.PLANNING,
                    to_state=WorkflowState.PLANNING,
                    actor=f"human:{label}",
                ),
                expected_task=snap,
            )
            winners.append(label)
        except ConcurrentModificationError as exc:
            conflicts.append(exc)

    t1 = threading.Thread(
        target=editor,
        args=(store_1, "w1", {"title": "Title W1", "metadata": {"writer": "W1"}}),
    )
    t2 = threading.Thread(
        target=editor,
        args=(store_2, "w2", {"description": "Desc W2", "max_retries": 7}),
    )
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    winner_task = store_1.get_task("aud20-edit-1")
    events = store_1.get_events("aud20-edit-1")
    store_1.close()
    store_2.close()

    assert len(winners) == 1
    assert len(conflicts) == 1
    assert winner_task is not None
    if winners[0] == "w1":
        assert winner_task.title == "Title W1"
        assert winner_task.description == "Desc 0"
        assert set(conflicts[0].changed_fields) == {"title", "metadata", "updated_at"}
    else:
        assert winner_task.description == "Desc W2"
        assert winner_task.max_retries == 7
        assert set(conflicts[0].changed_fields) == {"description", "max_retries", "updated_at"}
    assert [e.event_id for e in events[-1:]] == [f"evt-edit-{winners[0]}"]


def test_store_recovers_cleanly_after_keyboard_interrupt_and_cancelled_error(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "aud21_interrupt.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        orch.create_task("Interrupt safety", "Rollback BaseException cleanly", task_id="int-1")
        orch.transition_task("int-1", WorkflowState.PLANNING)

        orig_insert = store._insert_event
        exc_to_raise: list[type[BaseException]] = [KeyboardInterrupt]

        def interrupting_insert(conn: sqlite3.Connection, event: TaskEvent) -> TaskEvent:
            if exc_to_raise:
                raise exc_to_raise.pop(0)()
            return orig_insert(conn, event)

        store._insert_event = interrupting_insert  # type: ignore[method-assign]

        # KeyboardInterrupt inside transition rolls back UPDATE tasks and clears in_transaction.
        with pytest.raises(KeyboardInterrupt):
            orch.transition_task("int-1", WorkflowState.IMPLEMENTING)
        assert store._conn is not None
        assert not store._conn.in_transaction
        assert orch.get_task("int-1").state == WorkflowState.PLANNING
        assert len(orch.get_history("int-1")) == 2

        # asyncio.CancelledError also rolls back without wrapping into PersistenceError.
        exc_to_raise.append(asyncio.CancelledError)
        with pytest.raises(asyncio.CancelledError):
            orch.transition_task("int-1", WorkflowState.IMPLEMENTING)
        assert not store._conn.in_transaction
        assert orch.get_task("int-1").state == WorkflowState.PLANNING
        assert len(orch.get_history("int-1")) == 2

        # Subsequent write on the same store succeeds cleanly.
        recovered = orch.transition_task("int-1", WorkflowState.IMPLEMENTING)
        assert recovered.state == WorkflowState.IMPLEMENTING
        assert len(orch.get_history("int-1")) == 3
    finally:
        store.close()


def test_aud022_full_projection_cannot_bypass_state_machine_approval_or_accounting(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "aud022_bypass.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()

    authorizer_calls: list[tuple[str, WorkflowState]] = []

    class RecordingAuthorizer:
        def authorize_approval(
            self,
            *,
            task: TaskRecord,
            claimed_actor: str,
            target_state: WorkflowState,
            approval_token: str | None = None,
        ) -> AuthorizationResult:
            authorizer_calls.append((claimed_actor, target_state))
            return AuthorizationResult(
                authorized=True,
                principal_id=claimed_actor,
                auth_method="test_recording",
                reason="Authorized in test",
            )

    try:
        orch = Orchestrator(store, authorizer=RecordingAuthorizer())

        # A. Direct PENDING -> COMPLETED via full-projection update is rejected.
        pending = orch.create_task("Pending task", "Cannot skip to completed", task_id="aud22-p")
        with pytest.raises(PersistenceError, match="Workflow-owned field 'state'"):
            store.update_task_and_append_event(
                pending.model_copy(update={"state": WorkflowState.COMPLETED}),
                TaskEvent(
                    event_id="e-skip-complete",
                    task_id="aud22-p",
                    event_type=EventType.STATE_TRANSITIONED,
                    from_state=WorkflowState.PENDING,
                    to_state=WorkflowState.COMPLETED,
                    actor="attacker",
                ),
                expected_task=pending,
            )
        assert orch.get_task("aud22-p").state == WorkflowState.PENDING
        assert len(orch.get_history("aud22-p")) == 1
        assert orch.get_task_token_usage("aud22-p").total_tokens == 0

        # B. Direct AWAITING_APPROVAL -> IMPLEMENTING is rejected without invoking authorizer.
        orch.create_task("Approval task", "Enforce approval gate", max_retries=2, task_id="aud22-a")
        orch.transition_task("aud22-a", WorkflowState.PLANNING)
        orch.record_agent_result(
            "aud22-a",
            AgentResult(
                role=AgentRole.ARCHITECT,
                status=ResultStatus.SUCCESS,
                summary="Plan drafted",
                recommended_next_state=WorkflowState.AWAITING_APPROVAL,
            ),
            apply_recommended_transition=True,
            provider_metadata={"usage": {"input_tokens": 40, "output_tokens": 20}},
        )
        awaiting = orch.get_task("aud22-a")
        assert awaiting.state == WorkflowState.AWAITING_APPROVAL
        events_before = orch.get_history("aud22-a")
        usage_before = orch.get_task_token_usage("aud22-a")
        assert usage_before.total_tokens == 60

        evt_bypass_approval = TaskEvent(
            event_id="e-bypass-approval",
            task_id="aud22-a",
            event_type=EventType.APPROVAL_GRANTED,
            from_state=WorkflowState.AWAITING_APPROVAL,
            to_state=WorkflowState.IMPLEMENTING,
            actor="attacker",
        )
        with pytest.raises(PersistenceError, match="Workflow-owned field 'state'"):
            store.update_task_and_append_events(
                awaiting.model_copy(update={"state": WorkflowState.IMPLEMENTING}),
                [evt_bypass_approval],
                expected_task=awaiting,
            )
        assert authorizer_calls == []
        assert orch.get_task("aud22-a") == awaiting
        assert orch.get_history("aud22-a") == events_before
        assert orch.get_task_token_usage("aud22-a") == usage_before

        # Legitimate human approval invokes authorizer once and advances cleanly.
        approved = orch.approve_task("aud22-a", actor="human:lead", reason="Reviewed")
        assert approved.state == WorkflowState.IMPLEMENTING
        assert authorizer_calls == [("human:lead", WorkflowState.IMPLEMENTING)]

        # C, E, D, G: Retry ownership, budget floor, and valid editable-field updates.
        orch.transition_task("aud22-a", WorkflowState.REVIEWING)
        retried = orch.transition_task("aud22-a", WorkflowState.IMPLEMENTING)
        assert retried.retry_count == 1
        assert retried.max_retries == 2
        events_after_retry = orch.get_history("aud22-a")

        for bad_retry in (2, 3):
            with pytest.raises(PersistenceError, match="Workflow-owned field 'retry_count'"):
                store.update_task_and_append_event(
                    retried.model_copy(update={"retry_count": bad_retry}),
                    TaskEvent(
                        event_id=f"e-bad-r-{bad_retry}",
                        task_id="aud22-a",
                        event_type=EventType.STATE_TRANSITIONED,
                        from_state=WorkflowState.IMPLEMENTING,
                        to_state=WorkflowState.IMPLEMENTING,
                        actor="attacker",
                    ),
                    expected_task=retried,
                )

        with pytest.raises(PersistenceError, match="Cannot reduce max_retries"):
            store.update_task_and_append_event(
                retried.model_copy(update={"max_retries": 0}),
                TaskEvent(
                    event_id="e-bad-max",
                    task_id="aud22-a",
                    event_type=EventType.STATE_TRANSITIONED,
                    from_state=WorkflowState.IMPLEMENTING,
                    to_state=WorkflowState.IMPLEMENTING,
                    actor="human:lead",
                ),
                expected_task=retried,
            )

        assert orch.get_task("aud22-a") == retried
        assert orch.get_history("aud22-a") == events_after_retry
        assert orch.get_task_token_usage("aud22-a").total_tokens == 60
    finally:
        store.close()

    # G. Raw SQLite verification confirms projections, events, and usage payload stayed intact.
    raw = sqlite3.connect(str(db_path))
    try:
        p_row = raw.execute(
            "SELECT state, retry_count, max_retries FROM tasks WHERE task_id = 'aud22-p'"
        ).fetchone()
        a_row = raw.execute(
            "SELECT state, retry_count, max_retries FROM tasks WHERE task_id = 'aud22-a'"
        ).fetchone()
        p_events = raw.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id = 'aud22-p'"
        ).fetchone()
        a_event_ids = [
            r[0]
            for r in raw.execute(
                "SELECT event_id FROM task_events WHERE task_id = 'aud22-a' ORDER BY sequence_id"
            ).fetchall()
        ]
    finally:
        raw.close()

    assert p_row == ("PENDING", 0, 3)
    assert a_row == ("IMPLEMENTING", 1, 2)
    assert p_events == (1,)
    assert "e-bypass-approval" not in a_event_ids
    assert "e-bad-r-2" not in a_event_ids
    assert "e-bad-r-3" not in a_event_ids
    assert "e-bad-max" not in a_event_ids
