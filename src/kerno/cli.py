"""Command-line interface for KERNO Foundation Sprint."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from kerno.config import Settings
from kerno.errors import InvalidStateTransitionError, KernoError
from kerno.models import (
    MAX_PATCH_EVENT_ACTOR_BYTES,
    MAX_PATCH_EVENT_SUMMARY_BYTES,
    MAX_PATCH_REVERT_REASON_BYTES,
    MAX_PATCH_STATUS_LINE_BYTES,
    MAX_PATCH_STATUS_LINES_COUNT,
    MAX_PATCH_STATUS_LINES_TOTAL_BYTES,
    AgentResult,
    AgentRole,
    PatchAppliedPayload,
    PatchRevertedPayload,
    PatchRevertRequestedPayload,
    ResultStatus,
    VerificationCheck,
    WorkflowState,
    extract_unified_diff_paths,
)
from kerno.orchestrator import Orchestrator
from kerno.providers.anthropic import AnthropicProvider
from kerno.providers.base import RetryPolicy
from kerno.providers.gemini import GeminiProvider
from kerno.providers.mock import MockProvider
from kerno.providers.openai import OpenAIProvider
from kerno.security import configure_logging, redact_text, redact_value
from kerno.storage.sqlite import SQLiteTaskEventStore
from kerno.verify import (
    DEFAULT_VERIFY_CHECKS,
    DEFAULT_VERIFY_CPUS,
    DEFAULT_VERIFY_MEMORY,
    DEFAULT_VERIFY_PIDS_LIMIT,
    DEFAULT_VERIFY_TIMEOUT_SECONDS,
    DEFAULT_VERIFY_TMPFS_MB,
    DEFAULT_VERIFY_USER,
    DockerVerifier,
    VerificationSuiteConfig,
    WorkspaceVerifyConfig,
)
from kerno.workspace import GitWorktreeManager


def _add_verify_options(sub_p: argparse.ArgumentParser) -> None:
    """Register shared fixed-check Docker verification flags on a subparser."""
    sub_p.add_argument("task_id", help="Validated task identifier.")
    sub_p.add_argument(
        "--image",
        required=True,
        help="Explicitly identified pre-built local Docker image (never pulled automatically).",
    )
    sub_p.add_argument(
        "--check",
        choices=[c.value for c in VerificationCheck],
        action="append",
        default=None,
        help=(
            "Fixed verification check to run (repeatable; defaults to all suite checks when "
            "running verify_suite)."
        ),
    )
    sub_p.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop launching remaining suite checks after the first failure or timeout.",
    )
    sub_p.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_VERIFY_TIMEOUT_SECONDS,
        help=f"Wall-clock timeout in seconds (default {DEFAULT_VERIFY_TIMEOUT_SECONDS}).",
    )
    sub_p.add_argument(
        "--cpus",
        type=float,
        default=DEFAULT_VERIFY_CPUS,
        help=f"Container CPU limit (default {DEFAULT_VERIFY_CPUS}).",
    )
    sub_p.add_argument(
        "--memory",
        default=DEFAULT_VERIFY_MEMORY,
        help=f"Container memory and swap limit (default {DEFAULT_VERIFY_MEMORY}).",
    )
    sub_p.add_argument(
        "--pids-limit",
        type=int,
        default=DEFAULT_VERIFY_PIDS_LIMIT,
        help=f"Container process limit (default {DEFAULT_VERIFY_PIDS_LIMIT}).",
    )
    sub_p.add_argument(
        "--tmpfs-mb",
        type=int,
        default=DEFAULT_VERIFY_TMPFS_MB,
        help=f"Bounded writable /tmp tmpfs size in MiB (default {DEFAULT_VERIFY_TMPFS_MB}).",
    )
    sub_p.add_argument(
        "--user",
        default=DEFAULT_VERIFY_USER,
        help=(
            f"Explicit non-root numeric UID:GID for the container process "
            f"(default {DEFAULT_VERIFY_USER})."
        ),
    )
    sub_p.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Target repository root (defaults to current working directory).",
    )


def _build_verify_suite_config(args: argparse.Namespace) -> VerificationSuiteConfig:
    checks = (
        tuple(VerificationCheck(c) for c in args.check)
        if args.check is not None
        else DEFAULT_VERIFY_CHECKS
    )
    return VerificationSuiteConfig(
        image=args.image,
        timeout_seconds=args.timeout,
        cpus=args.cpus,
        memory=args.memory,
        pids_limit=args.pids_limit,
        tmpfs_mb=args.tmpfs_mb,
        user=args.user,
        checks=checks,
        fail_fast=bool(args.fail_fast),
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kerno",
        description="KERNO deterministic orchestration CLI (Milestone 0 foundation).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Path to SQLite event store database (overrides KERNO_DB_PATH).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # kerno doctor
    doctor_p = subparsers.add_parser("doctor", help="Inspect runtime readiness and SQLite storage.")
    doctor_p.add_argument(
        "--provider",
        choices=["mock", "gemini", "openai", "anthropic"],
        default=None,
        help="Optional provider to run independent config/auth diagnostics against.",
    )
    doctor_p.add_argument(
        "--live",
        action="store_true",
        help="Perform a read-only live API connectivity check (no user prompts or tools).",
    )

    # kerno task ...
    task_parser = subparsers.add_parser("task", help="Manage tasks and workflow events.")
    task_sub = task_parser.add_subparsers(dest="task_command", required=True)

    create_p = task_sub.add_parser("create", help="Create a new project task.")
    create_p.add_argument("--title", required=True, help="Short task title.")
    create_p.add_argument("--description", required=True, help="Detailed task description.")
    create_p.add_argument("--max-retries", type=int, default=None, help="Retry ceiling (0-20).")
    create_p.add_argument("--task-id", default=None, help="Optional explicit task ID.")

    list_p = task_sub.add_parser("list", help="List tasks stored in the event store.")
    list_p.add_argument(
        "--state",
        choices=[s.value for s in WorkflowState],
        default=None,
        help="Filter tasks by workflow state.",
    )

    show_p = task_sub.add_parser("show", help="Show current task projection.")
    show_p.add_argument("task_id", help="Task identifier.")

    trans_p = task_sub.add_parser("transition", help="Transition a task to a new state.")
    trans_p.add_argument("task_id", help="Task identifier.")
    trans_p.add_argument(
        "--to",
        required=True,
        choices=[s.value for s in WorkflowState],
        help="Target workflow state.",
    )
    trans_p.add_argument("--actor", default="human", help="Actor triggering the transition.")
    trans_p.add_argument("--reason", default="", help="Optional audit reason.")

    approve_p = task_sub.add_parser(
        "approve",
        help="Approve a task in AWAITING_APPROVAL (trusted local CLI operator).",
    )
    approve_p.add_argument("task_id", help="Task identifier.")
    approve_p.add_argument(
        "--to",
        choices=[WorkflowState.IMPLEMENTING.value, WorkflowState.PLANNING.value],
        default=WorkflowState.IMPLEMENTING.value,
        help="Target state after human approval.",
    )
    approve_p.add_argument(
        "--actor",
        default="human",
        help="Local operator label (unauthenticated trusted-local-user mode).",
    )
    approve_p.add_argument("--reason", default="", help="Optional audit reason.")

    reject_p = task_sub.add_parser(
        "reject",
        help="Reject a task in AWAITING_APPROVAL (trusted local CLI operator).",
    )
    reject_p.add_argument("task_id", help="Task identifier.")
    reject_p.add_argument(
        "--return-to-planning",
        action="store_true",
        help="Return task to PLANNING instead of cancelling.",
    )
    reject_p.add_argument(
        "--actor",
        default="human",
        help="Local operator label (unauthenticated trusted-local-user mode).",
    )
    reject_p.add_argument("--reason", default="", help="Optional audit reason.")

    req_ver_p = task_sub.add_parser(
        "request-approval",
        help="Pause a task in VERIFYING -> AWAITING_APPROVAL after passing verification.",
    )
    req_ver_p.add_argument("task_id", help="Task identifier.")
    req_ver_p.add_argument(
        "--verification-event-id",
        default=None,
        help="Optional event ID of the latest passing verification.recorded event.",
    )
    req_ver_p.add_argument(
        "--actor",
        default="human",
        help="Local operator label (agent/LLM labels are rejected).",
    )
    req_ver_p.add_argument("--reason", default="", help="Optional audit reason.")
    req_ver_p.add_argument(
        "--repo",
        type=Path,
        required=True,
        help="Repository root to verify live worktree branch, HEAD, and content snapshot.",
    )

    app_ver_p = task_sub.add_parser(
        "approve-verified",
        help=(
            "Approve verified workspace changes (AWAITING_APPROVAL -> COMPLETED; "
            "trusted local CLI operator, never merges or pushes)."
        ),
    )
    app_ver_p.add_argument("task_id", help="Task identifier.")
    app_ver_p.add_argument(
        "--verification-event-id",
        default=None,
        help="Optional pinned verification.recorded event ID to confirm.",
    )
    app_ver_p.add_argument(
        "--actor",
        default="human",
        help="Local operator label (unauthenticated trusted-local-user mode).",
    )
    app_ver_p.add_argument("--reason", default="", help="Optional audit reason.")
    app_ver_p.add_argument(
        "--repo",
        type=Path,
        required=True,
        help="Repository root to verify live worktree branch, HEAD, and content snapshot.",
    )

    rej_ver_p = task_sub.add_parser(
        "reject-verified",
        help=(
            "Reject verified workspace changes (AWAITING_APPROVAL -> CANCELLED or IMPLEMENTING; "
            "leaves worktree and main unchanged)."
        ),
    )
    rej_ver_p.add_argument("task_id", help="Task identifier.")
    rej_ver_p.add_argument(
        "--return-to-implementing",
        action="store_true",
        help="Return task to IMPLEMENTING (consumes one retry) instead of cancelling.",
    )
    rej_ver_p.add_argument(
        "--actor",
        default="human",
        help="Local operator label (unauthenticated trusted-local-user mode).",
    )
    rej_ver_p.add_argument("--reason", default="", help="Optional audit reason.")

    rec_p = task_sub.add_parser("record-event", help="Record an AgentResult event on a task.")
    rec_p.add_argument("task_id", help="Task identifier.")
    rec_p.add_argument(
        "--role",
        required=True,
        choices=[
            AgentRole.ARCHITECT.value,
            AgentRole.DEVELOPER.value,
            AgentRole.REVIEWER.value,
            AgentRole.VERIFIER.value,
        ],
        help="Agent role producing the result.",
    )
    rec_p.add_argument(
        "--status",
        required=True,
        choices=[s.value for s in ResultStatus],
        help="Result outcome status.",
    )
    rec_p.add_argument("--summary", required=True, help="Summary of the recorded event.")
    rec_p.add_argument(
        "--next-state",
        choices=[s.value for s in WorkflowState],
        default=None,
        help="Optional recommended next state to apply via state machine.",
    )

    plan_p = task_sub.add_parser(
        "plan",
        help="Run one planning step with an explicit provider and pause for human approval.",
    )
    plan_p.add_argument("task_id", help="Task identifier.")
    plan_p.add_argument(
        "--provider",
        required=True,
        choices=["mock", "gemini", "openai", "anthropic"],
        help="Explicitly select one configured provider adapter (no automatic routing).",
    )
    plan_p.add_argument(
        "--prompt",
        default=None,
        help="Optional additional planning focus for this single ARCHITECT request.",
    )

    dev_p = task_sub.add_parser(
        "develop",
        help="Run one proposal-only DEVELOPER step from an approved Architect plan.",
    )
    dev_p.add_argument("task_id", help="Task identifier (must be in IMPLEMENTING state).")
    dev_p.add_argument(
        "--provider",
        required=True,
        choices=["mock", "gemini", "openai", "anthropic"],
        help="Explicitly select one configured provider adapter (no automatic routing).",
    )
    dev_p.add_argument(
        "--prompt",
        default=None,
        help="Optional additional focus for this single proposal-only DEVELOPER request.",
    )
    dev_p.add_argument(
        "--repo",
        type=Path,
        default=None,
        help=(
            "Optional repository root to scan tracked, untracked, and ignored .env files in "
            "memory and enable safe proposed_patch persistence. When omitted, develop runs in "
            "patch-free proposal-only mode and rejects any returned proposed_patch without "
            "storing it."
        ),
    )

    app_patch_p = task_sub.add_parser(
        "apply-patch",
        help=(
            "Check and explicitly apply a SHA-256-verified Developer unified diff to the "
            "task's registered worktree and record workspace.patch_applied."
        ),
    )
    app_patch_p.add_argument("task_id", help="Task identifier (must be in IMPLEMENTING state).")
    app_patch_p.add_argument(
        "--repo",
        type=Path,
        required=True,
        help="Target repository root containing the task's registered worktree.",
    )
    app_patch_p.add_argument(
        "--expected-sha256",
        required=True,
        help="Expected 64-character hex SHA-256 digest of the exact patch UTF-8 bytes.",
    )
    app_patch_p.add_argument(
        "--event-id",
        default=None,
        help="Optional event ID of the latest accepted Developer result carrying the patch.",
    )
    app_patch_p.add_argument(
        "--actor",
        default="human",
        help="Local operator label (agent/LLM labels are rejected).",
    )

    rev_p = task_sub.add_parser(
        "review",
        help="Run one proposal-only REVIEWER step on an approved plan and Developer proposal.",
    )
    rev_p.add_argument(
        "task_id",
        help="Task identifier (must be in IMPLEMENTING or REVIEWING state).",
    )
    rev_p.add_argument(
        "--provider",
        required=True,
        choices=["mock", "gemini", "openai", "anthropic"],
        help="Explicitly select one configured provider adapter (no automatic routing).",
    )
    rev_p.add_argument(
        "--prompt",
        default=None,
        help="Optional additional focus for this single proposal-only REVIEWER request.",
    )
    rev_p.add_argument(
        "--repo",
        type=Path,
        default=None,
        help=(
            "Optional repository root to capture a read-only, bounded, redacted worktree diff "
            "for the Reviewer (wrapped as untrusted input)."
        ),
    )

    mock_p = task_sub.add_parser(
        "run-mock",
        help="Execute an offline workflow cycle using MockProvider.",
    )
    mock_p.add_argument("task_id", help="Task identifier.")

    hist_p = task_sub.add_parser("history", help="Print append-only event log for a task.")
    hist_p.add_argument("task_id", help="Task identifier.")

    int_p = task_sub.add_parser(
        "integrity",
        help="Read-only projection vs. event-log reconciliation check (no repairs).",
    )
    int_p.add_argument(
        "task_id",
        nargs="?",
        default=None,
        help="Optional task identifier; checks all tasks when omitted.",
    )

    verify_task_p = task_sub.add_parser(
        "verify",
        help=(
            "Run fixed Docker verification checks for a task in VERIFYING state "
            "and record an immutable verification event."
        ),
    )
    _add_verify_options(verify_task_p)

    prep_retry_p = task_sub.add_parser(
        "prepare-retry",
        help=(
            "Explicitly undo the exact applied patch after failed verification, verify "
            "preserved ignored files and clean state, and transition VERIFYING -> IMPLEMENTING "
            "(consumes one retry; never merges, pushes, or uses reset --hard/git clean)."
        ),
    )
    prep_retry_p.add_argument("task_id", help="Task identifier (must be in VERIFYING state).")
    prep_retry_p.add_argument(
        "--repo",
        type=Path,
        required=True,
        help="Target repository root containing the task's registered worktree.",
    )
    prep_retry_p.add_argument(
        "--verification-event-id",
        default=None,
        help="Optional event ID of the latest failed verification.recorded event.",
    )
    prep_retry_p.add_argument(
        "--actor",
        default="human",
        help="Local operator label (agent/LLM labels are rejected).",
    )
    prep_retry_p.add_argument("--reason", default="", help="Optional audit reason.")

    # kerno workspace ...
    ws_parser = subparsers.add_parser(
        "workspace",
        help="Manage isolated per-task Git worktrees under .kerno/worktrees/.",
    )
    ws_sub = ws_parser.add_subparsers(dest="workspace_command", required=True)
    for ws_cmd, ws_help in (
        ("create", "Create a clean isolated worktree and kerno/<task_id> branch."),
        ("status", "Inspect a managed task worktree (read-only)."),
        ("remove", "Safely remove a clean managed task worktree (never force-removes)."),
    ):
        sub_p = ws_sub.add_parser(ws_cmd, help=ws_help)
        sub_p.add_argument("task_id", help="Validated task identifier.")
        sub_p.add_argument(
            "--repo",
            type=Path,
            default=Path.cwd(),
            help="Target repository root (defaults to current working directory).",
        )
    apply_check_p = ws_sub.add_parser(
        "apply-check",
        help="Validate a patch against a clean managed worktree (read-only git apply --check).",
    )
    apply_check_p.add_argument("task_id", help="Validated task identifier.")
    apply_check_p.add_argument(
        "--patch",
        type=Path,
        required=True,
        help="Path to a regular local patch file (read as data; never applied).",
    )
    apply_check_p.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Target repository root (defaults to current working directory).",
    )
    apply_p = ws_sub.add_parser(
        "apply",
        help="Explicitly apply a SHA-256-verified patch to a clean managed worktree.",
    )
    apply_p.add_argument("task_id", help="Validated task identifier.")
    apply_p.add_argument(
        "--patch",
        type=Path,
        required=True,
        help="Path to a regular local patch file (read as data).",
    )
    apply_p.add_argument(
        "--expected-sha256",
        required=True,
        help="Expected 64-character hex SHA-256 digest of the patch bytes.",
    )
    apply_p.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Target repository root (defaults to current working directory).",
    )
    verify_p = ws_sub.add_parser(
        "verify",
        help=(
            "Run fixed verification check(s) inside a sandboxed local Docker container "
            "(defaults to single pytest check when --check/--fail-fast are omitted)."
        ),
    )
    _add_verify_options(verify_p)

    return parser


def _create_orchestrator(settings: Settings) -> tuple[Orchestrator, SQLiteTaskEventStore]:
    store = SQLiteTaskEventStore(settings.db_path)
    store.initialize()
    mock_provider = MockProvider()
    gemini_provider = GeminiProvider(
        api_key=settings.gemini_api_key,
        model_name=settings.gemini_model,
        timeout_seconds=settings.provider_timeout_seconds,
    )
    openai_provider = OpenAIProvider(
        api_key=settings.openai_api_key,
        model_name=settings.openai_model,
        timeout_seconds=settings.provider_timeout_seconds,
    )
    anthropic_provider = AnthropicProvider(
        api_key=settings.anthropic_api_key,
        model_name=settings.anthropic_model,
        timeout_seconds=settings.provider_timeout_seconds,
    )
    orchestrator = Orchestrator(
        store,
        providers={
            mock_provider.name: mock_provider,
            gemini_provider.name: gemini_provider,
            openai_provider.name: openai_provider,
            anthropic_provider.name: anthropic_provider,
        },
        default_provider_name=mock_provider.name,
        retry_policy=RetryPolicy(max_attempts=settings.provider_max_attempts),
    )
    return orchestrator, store


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, default=str))
        return

    if isinstance(payload, list):
        if not payload:
            print("(none)")
            return
        for item in payload:
            print(json.dumps(item, default=str))
    elif isinstance(payload, dict):
        for key, value in payload.items():
            print(f"{key}: {value}")
    else:
        print(payload)


def _handle_task_command(
    args: argparse.Namespace,
    orchestrator: Orchestrator,
    settings: Settings,
) -> Any:
    cmd = args.task_command
    if cmd == "create":
        retries = args.max_retries if args.max_retries is not None else settings.max_retries
        task = orchestrator.create_task(
            args.title,
            args.description,
            max_retries=retries,
            task_id=args.task_id,
        )
        return task.model_dump(mode="json")

    if cmd == "list":
        state_filter = WorkflowState(args.state) if args.state else None
        return [t.model_dump(mode="json") for t in orchestrator.list_tasks(state=state_filter)]

    if cmd == "show":
        return orchestrator.get_task(args.task_id).model_dump(mode="json")

    if cmd == "transition":
        task = orchestrator.transition_task(
            args.task_id,
            WorkflowState(args.to),
            actor=args.actor,
            reason=args.reason,
        )
        return task.model_dump(mode="json")

    if cmd == "approve":
        task = orchestrator.approve_task(
            args.task_id,
            target_state=WorkflowState(args.to),
            actor=args.actor,
            reason=args.reason,
        )
        return task.model_dump(mode="json")

    if cmd == "reject":
        task = orchestrator.reject_task(
            args.task_id,
            actor=args.actor,
            reason=args.reason,
            return_to_planning=args.return_to_planning,
        )
        return task.model_dump(mode="json")

    if cmd == "request-approval":
        snapshot = GitWorktreeManager(args.repo).snapshot(args.task_id)
        task = orchestrator.request_verified_approval(
            args.task_id,
            verification_event_id=args.verification_event_id,
            actor=args.actor,
            reason=args.reason,
            live_branch=snapshot.branch,
            live_head_commit=snapshot.head_commit_sha,
            live_worktree_fingerprint=snapshot.fingerprint,
        )
        return task.model_dump(mode="json")

    if cmd == "approve-verified":
        snapshot = GitWorktreeManager(args.repo).snapshot(args.task_id)
        task = orchestrator.approve_verified_changes(
            args.task_id,
            verification_event_id=args.verification_event_id,
            actor=args.actor,
            reason=args.reason,
            live_branch=snapshot.branch,
            live_head_commit=snapshot.head_commit_sha,
            live_worktree_fingerprint=snapshot.fingerprint,
        )
        return task.model_dump(mode="json")

    if cmd == "reject-verified":
        task = orchestrator.reject_verified_changes(
            args.task_id,
            actor=args.actor,
            reason=args.reason,
            return_to_implementing=args.return_to_implementing,
        )
        return task.model_dump(mode="json")

    if cmd == "record-event":
        result = AgentResult(
            role=AgentRole(args.role),
            status=ResultStatus(args.status),
            summary=args.summary,
            recommended_next_state=(WorkflowState(args.next_state) if args.next_state else None),
        )
        task = orchestrator.record_agent_result(
            args.task_id,
            result,
            apply_recommended_transition=args.next_state is not None,
        )
        return task.model_dump(mode="json")

    if cmd == "plan":
        task, response = orchestrator.plan_task(
            args.task_id,
            provider_name=args.provider,
            prompt=args.prompt,
        )
        awaiting = task.state == WorkflowState.AWAITING_APPROVAL
        payload: dict[str, Any] = {
            "task_id": task.task_id,
            "state": task.state.value,
            "provider": response.provider_name,
            "model": response.model_name,
            "request_id": response.request_id,
            "raw_response_id": response.raw_response_id,
            "latency_ms": response.latency_ms,
            "usage": response.usage.model_dump(mode="json") if response.usage is not None else None,
            "usage_missing": response.usage is None,
            "awaiting_human_approval": awaiting,
            "plan": response.agent_result.model_dump(mode="json"),
        }
        if awaiting:
            payload["next_actions"] = {
                "approve": f"kerno task approve {task.task_id}",
                "revise": f"kerno task reject {task.task_id} --return-to-planning",
                "reject": f"kerno task reject {task.task_id}",
            }
        return payload

    if cmd == "develop":
        secret_redactor = None
        secret_redactor_error = None
        if args.repo is not None:
            secret_redactor, secret_redactor_error = GitWorktreeManager(
                args.repo
            ).build_env_secret_redactor(args.task_id)
        retry_review_ev, retry_ver_ev = orchestrator.get_current_retry_feedback(args.task_id)
        task, response, approved_plan = orchestrator.develop_task(
            args.task_id,
            provider_name=args.provider,
            prompt=args.prompt,
            secret_redactor=secret_redactor,
            secret_redactor_error=secret_redactor_error,
        )
        rec = response.agent_result.recommended_next_state
        failed = response.agent_result.status == ResultStatus.FAILED
        next_actions: dict[str, str] = {
            "show": f"kerno task show {task.task_id}",
            "history": f"kerno task history {task.task_id}",
        }
        if not failed:
            next_actions["review"] = f"kerno task transition {task.task_id} --to REVIEWING"
            next_actions["pause"] = f"kerno task transition {task.task_id} --to AWAITING_APPROVAL"
        proposal_dump = redact_value(
            response.agent_result.model_dump(mode="json"),
            text_redactor=secret_redactor,
        )
        if response.agent_result.proposed_patch is not None:
            # Keep pre-redaction SHA-256 visible while secret values stay redacted.
            proposal_dump["proposed_patch"]["sha256"] = (
                response.agent_result.proposed_patch.sha256
                or response.agent_result.proposed_patch.compute_sha256()
            )
            if response.agent_result.status == ResultStatus.SUCCESS:
                next_actions["apply_patch"] = (
                    f"kerno task apply-patch {task.task_id} --repo <repo> "
                    f"--expected-sha256 {proposal_dump['proposed_patch']['sha256']}"
                )
        return {
            "task_id": task.task_id,
            "state": task.state.value,
            "provider": response.provider_name,
            "model": response.model_name,
            "request_id": response.request_id,
            "raw_response_id": response.raw_response_id,
            "latency_ms": response.latency_ms,
            "usage": response.usage.model_dump(mode="json") if response.usage is not None else None,
            "usage_missing": response.usage is None,
            "approved_plan_event_id": approved_plan.event_id,
            "approved_plan_request_id": approved_plan.payload.get("request_id"),
            "proposal_only": True,
            "auto_transition_applied": False,
            "held_recommended_next_state": rec.value if rec is not None else None,
            "proposal": proposal_dump,
            "retry_reviewer_event_id": retry_review_ev.event_id if retry_review_ev else None,
            "retry_verification_event_id": retry_ver_ev.event_id if retry_ver_ev else None,
            "next_actions": next_actions,
        }

    if cmd == "review":
        worktree_diff_ctx = None
        if args.repo is not None:
            worktree_diff_ctx = GitWorktreeManager(args.repo).diff(args.task_id).to_context()
        task, response, approved_plan, dev_proposal = orchestrator.review_task(
            args.task_id,
            provider_name=args.provider,
            prompt=args.prompt,
            worktree_diff=worktree_diff_ctx,
        )
        rec = response.agent_result.recommended_next_state
        status = response.agent_result.status
        next_actions = {
            "show": f"kerno task show {task.task_id}",
            "history": f"kerno task history {task.task_id}",
        }
        if status == ResultStatus.SUCCESS:
            next_actions["verify"] = f"kerno task transition {task.task_id} --to VERIFYING"
        elif status in {ResultStatus.CHANGES_REQUESTED, ResultStatus.BLOCKED}:
            if task.retry_count < task.max_retries:
                next_actions["revise"] = f"kerno task transition {task.task_id} --to IMPLEMENTING"
            else:
                next_actions["fail"] = f"kerno task transition {task.task_id} --to FAILED"
        review_payload: dict[str, Any] = {
            "task_id": task.task_id,
            "state": task.state.value,
            "provider": response.provider_name,
            "model": response.model_name,
            "request_id": response.request_id,
            "raw_response_id": response.raw_response_id,
            "latency_ms": response.latency_ms,
            "usage": response.usage.model_dump(mode="json") if response.usage is not None else None,
            "usage_missing": response.usage is None,
            "approved_plan_event_id": approved_plan.event_id,
            "approved_plan_request_id": approved_plan.payload.get("request_id"),
            "developer_proposal_event_id": dev_proposal.event_id,
            "developer_proposal_request_id": dev_proposal.payload.get("request_id"),
            "proposal_only": worktree_diff_ctx is None,
            "worktree_diff_included": worktree_diff_ctx is not None,
            "auto_transition_applied": False,
            "held_recommended_next_state": rec.value if rec is not None else None,
            "review": redact_value(response.agent_result.model_dump(mode="json")),
            "next_actions": next_actions,
        }
        if worktree_diff_ctx is not None:
            review_payload["worktree_diff"] = {
                "branch": worktree_diff_ctx.branch,
                "head_commit": worktree_diff_ctx.head_commit,
                "worktree_fingerprint": worktree_diff_ctx.worktree_fingerprint,
                "worktree_ignored_policy": worktree_diff_ctx.worktree_ignored_policy,
                "truncated": worktree_diff_ctx.truncated,
                "untracked_files": worktree_diff_ctx.untracked_files,
                "untracked_truncated": worktree_diff_ctx.untracked_truncated,
            }
        return review_payload

    if cmd == "run-mock":
        return orchestrator.run_mock_lifecycle(args.task_id).model_dump(mode="json")

    if cmd == "history":
        return [e.model_dump(mode="json") for e in orchestrator.get_history(args.task_id)]

    if cmd == "integrity":
        if args.task_id is not None:
            return orchestrator.check_task_integrity(args.task_id).model_dump(mode="json")
        return orchestrator.check_store_integrity().model_dump(mode="json")

    raise ValueError(f"Unsupported task command: {cmd}")


def _trim_utf8(text: str, max_bytes: int) -> str:
    encoded = redact_text(text).encode("utf-8")
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8")
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _bound_patch_status_lines(lines: Sequence[str]) -> list[str]:
    bounded: list[str] = []
    total_bytes = 0
    for line in lines[:MAX_PATCH_STATUS_LINES_COUNT]:
        trimmed = _trim_utf8(line, MAX_PATCH_STATUS_LINE_BYTES)
        item_bytes = len(trimmed.encode("utf-8"))
        if total_bytes + item_bytes > MAX_PATCH_STATUS_LINES_TOTAL_BYTES:
            break
        bounded.append(trimmed)
        total_bytes += item_bytes
    return bounded


def _handle_task_apply_patch(args: argparse.Namespace, settings: Settings) -> int:
    is_memory = str(settings.db_path) == ":memory:"
    orchestrator: Orchestrator | None = None
    store: SQLiteTaskEventStore | None = None
    patch_applied = False
    orchestrator, store = _create_orchestrator(settings)
    try:
        task, source_event, unified_diff, patch_sha256 = orchestrator.get_developer_patch_for_apply(
            args.task_id,
            event_id=args.event_id,
            expected_sha256=args.expected_sha256,
            actor=args.actor,
        )
        source_request_id_raw = source_event.payload.get("request_id")
        source_request_id = (
            source_request_id_raw
            if isinstance(source_request_id_raw, str) and source_request_id_raw
            else None
        )
        if not is_memory:
            store.close()
            store = None
            orchestrator = None

        patch_bytes = unified_diff.encode("utf-8")
        manager = GitWorktreeManager(args.repo)
        with tempfile.TemporaryDirectory(prefix="kerno-apply-patch-") as scratch:
            patch_file = Path(scratch) / "developer.patch"
            patch_file.write_bytes(patch_bytes)

            check_result = manager.apply_check(args.task_id, patch_file)
            if not check_result.valid:
                _emit(
                    {
                        "checked": True,
                        "applied": False,
                        "source_event_id": source_event.event_id,
                        "apply_check": redact_value(check_result.model_dump(mode="json")),
                        "task_state": task.state.value,
                    },
                    as_json=args.json_output,
                )
                return 1

            apply_result = manager.apply(
                args.task_id,
                patch_file,
                expected_sha256=patch_sha256,
            )
            if not apply_result.applied:
                _emit(
                    {
                        "checked": apply_result.checked,
                        "applied": False,
                        "source_event_id": source_event.event_id,
                        "apply_check": redact_value(check_result.model_dump(mode="json")),
                        "apply": redact_value(apply_result.model_dump(mode="json")),
                        "task_state": task.state.value,
                    },
                    as_json=args.json_output,
                )
                return 1
            patch_applied = True

        snapshot = manager.snapshot(args.task_id)
        safe_requested_by = _trim_utf8(args.actor, MAX_PATCH_EVENT_ACTOR_BYTES) or "human"
        safe_summary = (
            _trim_utf8(apply_result.message, MAX_PATCH_EVENT_SUMMARY_BYTES)
            or "Patch applied to the isolated task worktree."
        )
        event_payload = PatchAppliedPayload(
            source_event_id=source_event.event_id,
            source_request_id=source_request_id,
            patch_sha256=apply_result.patch_sha256,
            patch_bytes=apply_result.patch_bytes,
            worktree_branch=snapshot.branch,
            base_commit=snapshot.head_commit_sha,
            worktree_fingerprint=snapshot.fingerprint,
            worktree_ignored_policy=snapshot.ignored_policy,
            status_lines=_bound_patch_status_lines(apply_result.status_lines),
            checked=True,
            applied=True,
            requested_by=safe_requested_by,
            summary=safe_summary,
        )

        if orchestrator is None or store is None:
            orchestrator, store = _create_orchestrator(settings)
        event = orchestrator.record_patch_applied(
            args.task_id,
            event_payload,
            expected_state=task.state,
            expected_retry_count=task.retry_count,
        )
        _emit(
            {
                "checked": True,
                "applied": True,
                "source_event_id": source_event.event_id,
                "apply_check": redact_value(check_result.model_dump(mode="json")),
                "apply": redact_value(apply_result.model_dump(mode="json")),
                "event": event.model_dump(mode="json"),
                "task_state": task.state.value,
            },
            as_json=args.json_output,
        )
        return 0
    except (KernoError, ValueError) as exc:
        prefix = (
            "Error (patch was applied to the task worktree and was NOT discarded): "
            if patch_applied
            else "Error: "
        )
        print(f"{prefix}{redact_text(str(exc))}", file=sys.stderr)
        return 1
    finally:
        if store is not None:
            store.close()


def _handle_task_prepare_retry(args: argparse.Namespace, settings: Settings) -> int:
    is_memory = str(settings.db_path) == ":memory:"
    orchestrator: Orchestrator | None = None
    store: SQLiteTaskEventStore | None = None
    intent_event_id: str | None = None
    revert_applied = False
    base_commit: str | None = None
    orchestrator, store = _create_orchestrator(settings)
    try:
        ctx = orchestrator.get_verification_retry_candidate(
            args.task_id,
            verification_event_id=args.verification_event_id,
            actor=args.actor,
        )
        base_commit = ctx.base_commit
        task = ctx.task
        if not is_memory:
            store.close()
            store = None
            orchestrator = None

        patch_paths = extract_unified_diff_paths(ctx.unified_diff)
        patch_bytes = ctx.unified_diff.encode("utf-8")
        manager = GitWorktreeManager(args.repo)
        live_snap = manager.snapshot(args.task_id)
        live_ignored_fp = manager.ignored_fingerprint(args.task_id, exclude_paths=patch_paths)
        ws_info = manager.status(args.task_id)
        live_clean = ws_info.clean is True and len(ws_info.status_lines) == 0

        already_reverted_clean = False
        if ctx.open_revert_request_event_id is not None:
            intent_event_id = ctx.open_revert_request_event_id
            if (
                live_snap.branch == ctx.worktree_branch
                and live_snap.head_commit_sha == ctx.base_commit
                and live_snap.fingerprint == ctx.expected_worktree_fingerprint
            ):
                if (
                    ctx.expected_preserved_ignored_fingerprint is None
                    or live_ignored_fp != ctx.expected_preserved_ignored_fingerprint
                ):
                    raise InvalidStateTransitionError(
                        task.state.value,
                        WorkflowState.IMPLEMENTING.value,
                        "Pre-existing ignored files changed after revert intent was recorded; "
                        "refusing to resume patch reversal.",
                    )
            elif (
                live_snap.branch == ctx.worktree_branch
                and live_snap.head_commit_sha == ctx.base_commit
                and live_clean
                and ctx.expected_preserved_ignored_fingerprint is not None
                and live_ignored_fp == ctx.expected_preserved_ignored_fingerprint
            ):
                already_reverted_clean = True
            else:
                raise InvalidStateTransitionError(
                    task.state.value,
                    WorkflowState.IMPLEMENTING.value,
                    f"Open revert intent '{intent_event_id}' cannot be resumed because the live "
                    "worktree matches neither the pre-revert snapshot nor the clean post-revert "
                    "state with preserved ignored files.",
                )
        else:
            if (
                live_snap.branch != ctx.worktree_branch
                or live_snap.head_commit_sha != ctx.base_commit
                or live_snap.fingerprint != ctx.expected_worktree_fingerprint
            ):
                raise InvalidStateTransitionError(
                    task.state.value,
                    WorkflowState.IMPLEMENTING.value,
                    "Live worktree snapshot does not match the recorded applied-patch "
                    "fingerprint (worktree drift detected); refusing to undo patch.",
                )

        safe_requested_by = _trim_utf8(args.actor, MAX_PATCH_EVENT_ACTOR_BYTES) or "human"
        safe_reason = _trim_utf8(args.reason, MAX_PATCH_REVERT_REASON_BYTES)
        reverted_fp: str
        preserved_ignored_fp = live_ignored_fp

        with tempfile.TemporaryDirectory(prefix="kerno-revert-patch-") as scratch:
            patch_file = Path(scratch) / "applied.patch"
            patch_file.write_bytes(patch_bytes)

            if not already_reverted_clean:
                rev_check = manager.revert_patch_check(
                    args.task_id,
                    patch_file,
                    expected_sha256=ctx.patch_sha256,
                    expected_worktree_fingerprint=ctx.expected_worktree_fingerprint,
                )
                if not rev_check.valid:
                    _emit(
                        {
                            "checked": True,
                            "reverted": False,
                            "revert_check": redact_value(rev_check.model_dump(mode="json")),
                            "task_state": task.state.value,
                        },
                        as_json=args.json_output,
                    )
                    return 1

                if intent_event_id is None:
                    if orchestrator is None or store is None:
                        orchestrator, store = _create_orchestrator(settings)
                    intent_payload = PatchRevertRequestedPayload(
                        patch_applied_event_id=ctx.patch_applied_event_id,
                        source_event_id=ctx.source_event_id,
                        source_request_id=ctx.source_request_id,
                        verification_event_id=ctx.verification_event_id,
                        patch_sha256=ctx.patch_sha256,
                        patch_bytes=ctx.patch_bytes,
                        worktree_branch=ctx.worktree_branch,
                        base_commit=ctx.base_commit,
                        expected_worktree_fingerprint=ctx.expected_worktree_fingerprint,
                        expected_preserved_ignored_fingerprint=live_ignored_fp,
                        worktree_ignored_policy="included",
                        requested_by=safe_requested_by,
                        reason=safe_reason,
                        summary=_trim_utf8(
                            "Intent recorded to reverse failed-verification patch cleanly.",
                            MAX_PATCH_EVENT_SUMMARY_BYTES,
                        ),
                    )
                    intent_ev = orchestrator.record_patch_revert_requested(
                        args.task_id,
                        intent_payload,
                        expected_state=task.state,
                        expected_retry_count=task.retry_count,
                    )
                    intent_event_id = intent_ev.event_id
                    if not is_memory:
                        store.close()
                        store = None
                        orchestrator = None

                rev_result = manager.revert_patch(
                    args.task_id,
                    patch_file,
                    expected_sha256=ctx.patch_sha256,
                    expected_worktree_fingerprint=ctx.expected_worktree_fingerprint,
                    expected_preserved_ignored_fingerprint=live_ignored_fp,
                    exclude_ignored_paths=patch_paths,
                )
                revert_applied = True
                reverted_fp = rev_result.reverted_worktree_fingerprint
                preserved_ignored_fp = rev_result.preserved_ignored_fingerprint
                rev_dump: dict[str, Any] | None = redact_value(rev_result.model_dump(mode="json"))
            else:
                reverted_fp = live_snap.fingerprint
                preserved_ignored_fp = live_ignored_fp
                rev_dump = None

        if intent_event_id is None:
            raise InvalidStateTransitionError(
                task.state.value,
                WorkflowState.IMPLEMENTING.value,
                "Missing revert intent event ID before retry completion.",
            )
        reverted_payload = PatchRevertedPayload(
            revert_requested_event_id=intent_event_id,
            patch_applied_event_id=ctx.patch_applied_event_id,
            source_event_id=ctx.source_event_id,
            source_request_id=ctx.source_request_id,
            verification_event_id=ctx.verification_event_id,
            patch_sha256=ctx.patch_sha256,
            patch_bytes=ctx.patch_bytes,
            worktree_branch=ctx.worktree_branch,
            base_commit=ctx.base_commit,
            reverted_worktree_fingerprint=reverted_fp,
            preserved_ignored_fingerprint=preserved_ignored_fp,
            worktree_ignored_policy="included",
            clean=True,
            requested_by=safe_requested_by,
            reason=safe_reason,
            summary=_trim_utf8(
                "Applied patch reversed cleanly; ignored files preserved; main untouched.",
                MAX_PATCH_EVENT_SUMMARY_BYTES,
            ),
        )
        if orchestrator is None or store is None:
            orchestrator, store = _create_orchestrator(settings)
        updated_task, reverted_ev, transition_ev = orchestrator.complete_verification_retry(
            args.task_id,
            reverted_payload,
            expected_state=task.state,
            expected_retry_count=task.retry_count,
        )
        _emit(
            {
                "resumed_from_intent": already_reverted_clean,
                "revert_requested_event_id": intent_event_id,
                "reverted": True,
                "revert": rev_dump,
                "reverted_event": reverted_ev.model_dump(mode="json"),
                "transition_event": transition_ev.model_dump(mode="json"),
                "task": updated_task.model_dump(mode="json"),
            },
            as_json=args.json_output,
        )
        return 0
    except (KernoError, ValueError) as exc:
        if revert_applied and intent_event_id is not None:
            print(
                "Error (worktree patch was reversed cleanly to base commit "
                f"'{base_commit}' with ignored files preserved; intent event "
                f"'{intent_event_id}' is recorded in SQLite and retry_count was NOT "
                f"incremented twice): {redact_text(str(exc))}",
                file=sys.stderr,
            )
        elif intent_event_id is not None:
            print(
                f"Error (revert intent '{intent_event_id}' is recorded; re-run "
                f"prepare-retry once the issue is resolved): {redact_text(str(exc))}",
                file=sys.stderr,
            )
        else:
            print(f"Error: {redact_text(str(exc))}", file=sys.stderr)
        return 1
    finally:
        if store is not None:
            store.close()


def _handle_task_verify(args: argparse.Namespace, settings: Settings) -> int:
    is_memory = str(settings.db_path) == ":memory:"
    orchestrator: Orchestrator | None = None
    store: SQLiteTaskEventStore | None = None
    orchestrator, store = _create_orchestrator(settings)
    try:
        task = orchestrator.get_task(args.task_id)
        if task.state != WorkflowState.VERIFYING:
            raise InvalidStateTransitionError(
                task.state.value,
                WorkflowState.VERIFYING.value,
                f"Task '{task.task_id}' must be in '{WorkflowState.VERIFYING.value}' state "
                "before running verification.",
            )
        if not is_memory:
            store.close()
            store = None
            orchestrator = None

        suite_config = _build_verify_suite_config(args)
        verifier = DockerVerifier(args.repo)
        suite_result = verifier.verify_suite(args.task_id, suite_config)
        event_payload = suite_result.to_event_payload()

        if orchestrator is None or store is None:
            orchestrator, store = _create_orchestrator(settings)
        event = orchestrator.record_verification_result(
            args.task_id,
            event_payload,
            expected_state=task.state,
            expected_retry_count=task.retry_count,
        )
        _emit(
            {
                "verification": suite_result.model_dump(mode="json"),
                "event": event.model_dump(mode="json"),
                "task_state": task.state.value,
            },
            as_json=args.json_output,
        )
        return 0 if suite_result.passed else 1
    except (KernoError, ValueError) as exc:
        print(f"Error: {redact_text(str(exc))}", file=sys.stderr)
        return 1
    finally:
        if store is not None:
            store.close()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning an integer exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        settings = Settings.from_env(db_path=args.db)
        configure_logging(settings.log_level)
    except (KernoError, ValueError) as exc:
        print(f"Error: {redact_text(str(exc))}", file=sys.stderr)
        return 1

    if args.command == "doctor":
        store = SQLiteTaskEventStore(settings.db_path)
        try:
            store.initialize()
            info: dict[str, Any] = {
                "status": "ok",
                "python": sys.version.split()[0],
                "sqlite": sqlite3.sqlite_version,
                "db_path": str(settings.db_path),
                "default_provider": settings.default_provider,
                "env": settings.env,
            }
            exit_code = 0
            if args.provider is not None:
                mock_provider = MockProvider()
                gemini_provider = GeminiProvider(
                    api_key=settings.gemini_api_key,
                    model_name=settings.gemini_model,
                    timeout_seconds=settings.provider_timeout_seconds,
                )
                openai_provider = OpenAIProvider(
                    api_key=settings.openai_api_key,
                    model_name=settings.openai_model,
                    timeout_seconds=settings.provider_timeout_seconds,
                )
                anthropic_provider = AnthropicProvider(
                    api_key=settings.anthropic_api_key,
                    model_name=settings.anthropic_model,
                    timeout_seconds=settings.provider_timeout_seconds,
                )
                diag_orch = Orchestrator(
                    store,
                    providers={
                        mock_provider.name: mock_provider,
                        gemini_provider.name: gemini_provider,
                        openai_provider.name: openai_provider,
                        anthropic_provider.name: anthropic_provider,
                    },
                    default_provider_name=mock_provider.name,
                )
                report = diag_orch.check_provider_connectivity(
                    args.provider,
                    live=bool(args.live),
                    timeout_seconds=min(settings.provider_timeout_seconds, 15.0),
                )
                info["provider_diagnostic"] = report.model_dump(mode="json")
                if (args.live and report.live_connected is not True) or not report.config_valid:
                    info["status"] = "error"
                    exit_code = 1
            _emit(info, as_json=args.json_output)
            return exit_code
        except KernoError as exc:
            print(f"Error: {redact_text(str(exc))}", file=sys.stderr)
            return 1
        finally:
            store.close()

    if args.command == "workspace":
        try:
            manager = GitWorktreeManager(args.repo)
            ws_cmd = args.workspace_command
            if ws_cmd == "create":
                info = manager.create(args.task_id)
            elif ws_cmd == "status":
                info = manager.status(args.task_id)
            elif ws_cmd == "remove":
                info = manager.remove(args.task_id)
            elif ws_cmd == "apply-check":
                result = manager.apply_check(args.task_id, args.patch)
                _emit(result.model_dump(mode="json"), as_json=args.json_output)
                return 0 if result.valid else 1
            elif ws_cmd == "apply":
                apply_result = manager.apply(
                    args.task_id,
                    args.patch,
                    expected_sha256=args.expected_sha256,
                )
                _emit(apply_result.model_dump(mode="json"), as_json=args.json_output)
                return 0 if apply_result.applied else 1
            elif ws_cmd == "verify":
                verifier = DockerVerifier(args.repo)
                if args.check is None and not args.fail_fast:
                    verify_config = WorkspaceVerifyConfig(
                        image=args.image,
                        timeout_seconds=args.timeout,
                        cpus=args.cpus,
                        memory=args.memory,
                        pids_limit=args.pids_limit,
                        tmpfs_mb=args.tmpfs_mb,
                        user=args.user,
                    )
                    verify_result = verifier.verify(args.task_id, verify_config)
                    _emit(verify_result.model_dump(mode="json"), as_json=args.json_output)
                    return 0 if verify_result.passed else 1
                suite_config = _build_verify_suite_config(args)
                suite_result = verifier.verify_suite(args.task_id, suite_config)
                _emit(suite_result.model_dump(mode="json"), as_json=args.json_output)
                return 0 if suite_result.passed else 1
            else:
                raise ValueError(f"Unsupported workspace command: {ws_cmd}")
            _emit(info.model_dump(mode="json"), as_json=args.json_output)
            return 0
        except (KernoError, ValueError) as exc:
            print(f"Error: {redact_text(str(exc))}", file=sys.stderr)
            return 1

    if args.command == "task" and args.task_command == "apply-patch":
        return _handle_task_apply_patch(args, settings)

    if args.command == "task" and args.task_command == "prepare-retry":
        return _handle_task_prepare_retry(args, settings)

    if args.command == "task" and args.task_command == "verify":
        return _handle_task_verify(args, settings)

    if (
        args.command == "task"
        and args.task_command == "integrity"
        and str(settings.db_path) != ":memory:"
        and not settings.db_path.exists()
    ):
        print(f"Error: Database '{settings.db_path}' does not exist.", file=sys.stderr)
        return 1

    orchestrator, store = _create_orchestrator(settings)
    try:
        output = _handle_task_command(args, orchestrator, settings)
        _emit(output, as_json=args.json_output)
        if (
            args.command == "task"
            and args.task_command == "plan"
            and isinstance(output, dict)
            and output.get("plan", {}).get("status") == ResultStatus.FAILED.value
        ):
            return 1
        if (
            args.command == "task"
            and args.task_command == "develop"
            and isinstance(output, dict)
            and output.get("proposal", {}).get("status") == ResultStatus.FAILED.value
        ):
            return 1
        if (
            args.command == "task"
            and args.task_command == "review"
            and isinstance(output, dict)
            and output.get("review", {}).get("status") == ResultStatus.FAILED.value
        ):
            return 1
        if (
            args.command == "task"
            and args.task_command == "integrity"
            and isinstance(output, dict)
            and output.get("healthy") is False
        ):
            return 1
        return 0
    except (KernoError, ValueError) as exc:
        print(f"Error: {redact_text(str(exc))}", file=sys.stderr)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
