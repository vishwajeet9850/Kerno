"""Offline tests for Milestone 2, Slice 7 (part 1): Developer patch & explicit apply."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from kerno import (
    AgentResult,
    AgentRole,
    ConcurrentModificationError,
    EventType,
    GeminiProvider,
    GitWorktreeManager,
    InvalidStateTransitionError,
    MockProvider,
    Orchestrator,
    PatchAppliedPayload,
    ProposedPatch,
    ProviderResponseError,
    ResultStatus,
    SQLiteTaskEventStore,
    TaskEvent,
    WorkflowState,
)
from kerno.cli import main as cli_main
from kerno.orchestrator import PATCH_APPLIED_ACTOR
from kerno.providers.gemini import GeminiHttpRequest, GeminiHttpResponse
from kerno.security import redact_text

pytestmark = pytest.mark.integration

_TEST_SECRET = "sk-proj-PatchSecretDoNotLeak1234567890"  # noqa: S105
_TEST_API_KEY = "placeholder-gemini-patch-key-value"


def _git(repo: Path, *args: str) -> str:
    git_exe = shutil.which("git")
    assert git_exe is not None, "git executable required for patch apply tests"
    proc = subprocess.run(
        [git_exe, *args],
        cwd=str(repo),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if ".git" in rel.parts or ".kerno" in rel.parts:
            continue
        if p.is_file():
            snapshot[rel.as_posix()] = p.read_bytes()
    return snapshot


def _init_repo_with_worktree(tmp_path: Path, name: str, task_id: str) -> tuple[Path, Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.name", "Kerno Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text(".kerno/\n", encoding="utf-8", newline="\n")
    (repo / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", ".gitignore", "calc.py")
    _git(repo, "commit", "-m", "Initial commit")
    base_sha = _git(repo, "rev-parse", "HEAD")
    info = GitWorktreeManager(repo).create(task_id)
    return repo.resolve(), Path(info.worktree_path).resolve(), base_sha


def _advance_to_implementing_with_plan(
    orch: Orchestrator,
    task_id: str,
    *,
    provider_name: str = "mock",
) -> None:
    orch.create_task(
        title=f"Fix {task_id}",
        description="Fix add() to return a + b.",
        task_id=task_id,
    )
    orch.plan_task(task_id, provider_name=provider_name)
    orch.approve_task(task_id)


def _valid_fix_diff() -> str:
    return (
        "diff --git a/calc.py b/calc.py\n"
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )


def _record_dev_patch(
    db_path: Path,
    task_id: str,
    diff_text: str,
    *,
    status: ResultStatus = ResultStatus.SUCCESS,
    with_explicit_sha: bool = False,
) -> tuple[str, str]:
    sha = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()
    patch = ProposedPatch(
        unified_diff=diff_text,
        sha256=sha if with_explicit_sha else None,
    )
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        mock = MockProvider(
            scripted_results=[
                AgentResult(
                    role=AgentRole.ARCHITECT,
                    status=ResultStatus.SUCCESS,
                    summary="Plan: fix add() operator.",
                    recommended_next_state=WorkflowState.AWAITING_APPROVAL,
                ),
                AgentResult(
                    role=AgentRole.DEVELOPER,
                    status=status,
                    summary="Patch: replace subtraction with addition.",
                    proposed_patch=patch,
                    recommended_next_state=(
                        WorkflowState.REVIEWING if status == ResultStatus.SUCCESS else None
                    ),
                ),
            ]
        )
        orch = Orchestrator(store, providers={"mock": mock})
        _advance_to_implementing_with_plan(orch, task_id)
        orch.develop_task(task_id, provider_name="mock", secret_redactor=redact_text)
        events = orch.get_history(task_id)
        dev_ev = events[-1]
        assert dev_ev.event_type == EventType.AGENT_RESULT_RECORDED
        return dev_ev.event_id, dev_ev.payload["proposed_patch"]["sha256"]
    finally:
        store.close()


def test_apply_patch_cli_valid_calls_check_and_apply_and_touches_only_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, base_sha = _init_repo_with_worktree(tmp_path, "repo_ok", "patch-ok")
    db_path = tmp_path / "patch_ok.db"
    diff_text = _valid_fix_diff()
    expected_sha = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()
    main_before = _snapshot_tree(repo)
    dev_event_id, recorded_sha = _record_dev_patch(db_path, "patch-ok", diff_text)
    assert recorded_sha == expected_sha

    calls: list[tuple[str, str | None]] = []
    real_apply_check = GitWorktreeManager.apply_check
    real_apply = GitWorktreeManager.apply

    def spy_apply_check(self: GitWorktreeManager, task_id: str, patch_path: Any, **kw: Any) -> Any:
        calls.append(("apply_check", None))
        return real_apply_check(self, task_id, patch_path, **kw)

    def spy_apply(
        self: GitWorktreeManager,
        task_id: str,
        patch_path: Any,
        *,
        expected_sha256: str,
        **kw: Any,
    ) -> Any:
        calls.append(("apply", expected_sha256))
        return real_apply(self, task_id, patch_path, expected_sha256=expected_sha256, **kw)

    monkeypatch.setattr(GitWorktreeManager, "apply_check", spy_apply_check)
    monkeypatch.setattr(GitWorktreeManager, "apply", spy_apply)

    rc = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-ok",
            "--repo",
            str(repo),
            "--expected-sha256",
            expected_sha.upper(),
            "--event-id",
            dev_event_id,
            "--actor",
            "human:op1",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert calls == [("apply_check", None), ("apply", expected_sha)]
    assert out["checked"] is True
    assert out["applied"] is True
    assert out["source_event_id"] == dev_event_id
    assert out["task_state"] == WorkflowState.IMPLEMENTING.value
    assert out["apply"]["patch_sha256"] == expected_sha
    assert out["event"]["event_type"] == EventType.PATCH_APPLIED.value
    assert out["event"]["actor"] == PATCH_APPLIED_ACTOR
    assert out["event"]["from_state"] == WorkflowState.IMPLEMENTING.value
    assert out["event"]["to_state"] == WorkflowState.IMPLEMENTING.value
    # No host filesystem paths leak into the immutable event payload.
    ev_payload = out["event"]["payload"]
    assert "worktree_path" not in ev_payload
    assert "repo_root" not in ev_payload
    assert "patch_path" not in ev_payload
    assert ev_payload["source_event_id"] == dev_event_id
    assert ev_payload["patch_sha256"] == expected_sha
    assert ev_payload["patch_bytes"] == len(diff_text.encode("utf-8"))
    assert ev_payload["worktree_branch"] == "kerno/patch-ok"
    assert ev_payload["base_commit"] == base_sha
    assert ev_payload["worktree_ignored_policy"] == "included"
    assert ev_payload["requested_by"] == "human:op1"

    # Only the task worktree changed; main checkout is completely untouched.
    assert (wt_path / "calc.py").read_text(encoding="utf-8") == (
        "def add(a: int, b: int) -> int:\n    return a + b\n"
    )
    assert _snapshot_tree(repo) == main_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha

    # Reopen store across restart and verify integrity + live worktree fingerprint.
    reopened = SQLiteTaskEventStore(db_path)
    reopened.initialize()
    try:
        orch = Orchestrator(reopened)
        task = orch.get_task("patch-ok")
        assert task.state == WorkflowState.IMPLEMENTING
        assert task.retry_count == 0
        assert orch.check_task_integrity("patch-ok").healthy is True
        assert orch.check_store_integrity().healthy is True
        live_snap = GitWorktreeManager(repo).snapshot("patch-ok")
        assert ev_payload["worktree_fingerprint"] == live_snap.fingerprint
    finally:
        reopened.close()

    # Re-applying the same event is refused and does NOT discard worktree contents.
    rc_dup = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-ok",
            "--repo",
            str(repo),
            "--expected-sha256",
            expected_sha,
        ]
    )
    assert rc_dup == 1
    assert "already been applied" in capsys.readouterr().err
    assert "return a + b" in (wt_path / "calc.py").read_text(encoding="utf-8")


def test_apply_patch_exact_utf8_new_file_and_gemini_schema_support(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, base_sha = _init_repo_with_worktree(tmp_path, "repo_utf8", "patch-utf8")
    db_path = tmp_path / "patch_utf8.db"
    main_before = _snapshot_tree(repo)
    utf8_diff = (
        "diff --git a/notes.txt b/notes.txt\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/notes.txt\n"
        "@@ -0,0 +1,2 @@\n"
        "+café 🚀\n"
        "+line two\n"
    )
    expected_sha = hashlib.sha256(utf8_diff.encode("utf-8")).hexdigest()

    seen: list[GeminiHttpRequest] = []
    plan_res = AgentResult(
        role=AgentRole.ARCHITECT,
        status=ResultStatus.SUCCESS,
        summary="Plan: add UTF-8 notes file.",
        recommended_next_state=WorkflowState.AWAITING_APPROVAL,
    )
    dev_res = AgentResult(
        role=AgentRole.DEVELOPER,
        status=ResultStatus.SUCCESS,
        summary="Patch: add notes.txt.",
        proposed_patch=ProposedPatch(unified_diff=utf8_diff),
        recommended_next_state=WorkflowState.REVIEWING,
    )

    def fake_transport(req: GeminiHttpRequest) -> GeminiHttpResponse:
        seen.append(req)
        result = plan_res if len(seen) == 1 else dev_res
        body = {
            "responseId": f"resp-{len(seen)}",
            "candidates": [{"content": {"parts": [{"text": result.model_dump_json()}]}}],
            "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 8},
        }
        return GeminiHttpResponse(status_code=200, body=json.dumps(body).encode("utf-8"))

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        gemini = GeminiProvider(api_key=SecretStr(_TEST_API_KEY), transport=fake_transport)
        orch = Orchestrator(store, providers={"gemini": gemini})
        _advance_to_implementing_with_plan(orch, "patch-utf8", provider_name="gemini")
        env_redactor, env_err = GitWorktreeManager(repo).build_env_secret_redactor("patch-utf8")
        assert env_redactor is not None and env_err is None
        task, resp, _plan = orch.develop_task(
            "patch-utf8",
            provider_name="gemini",
            secret_redactor=env_redactor,
            secret_redactor_error=env_err,
        )
        assert task.state == WorkflowState.IMPLEMENTING
        assert resp.agent_result.proposed_patch is not None
        assert resp.agent_result.proposed_patch.compute_sha256() == expected_sha
    finally:
        store.close()

    assert seen[1].body is not None
    sent = json.loads(seen[1].body.decode("utf-8"))
    assert "proposed_patch" in sent["generationConfig"]["responseJsonSchema"]["properties"]

    rc = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-utf8",
            "--repo",
            str(repo),
            "--expected-sha256",
            expected_sha,
        ]
    )
    assert rc == 0
    capsys.readouterr()
    assert (wt_path / "notes.txt").read_bytes() == "café 🚀\nline two\n".encode()
    assert not (repo / "notes.txt").exists()
    assert _snapshot_tree(repo) == main_before
    assert _git(repo, "rev-parse", "HEAD") == base_sha


def test_apply_patch_rejects_digest_mismatch_and_db_tampering(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "repo_sha", "patch-sha")
    db_path = tmp_path / "patch_sha.db"
    wt_before = _snapshot_tree(wt_path)
    main_before = _snapshot_tree(repo)
    _ev_id, recorded_sha = _record_dev_patch(db_path, "patch-sha", _valid_fix_diff())

    wrong_sha = "0" * 64
    assert wrong_sha != recorded_sha
    rc_wrong = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-sha",
            "--repo",
            str(repo),
            "--expected-sha256",
            wrong_sha,
        ]
    )
    assert rc_wrong == 1
    assert "SHA-256 mismatch" in capsys.readouterr().err
    assert _snapshot_tree(wt_path) == wt_before
    assert _snapshot_tree(repo) == main_before

    # Simulate direct SQLite tampering on unified_diff (bypassing append-only trigger).
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP TRIGGER trg_task_events_no_update")
        row = conn.execute(
            "SELECT sequence_id, payload_json FROM task_events WHERE event_type = ? "
            "ORDER BY sequence_id DESC LIMIT 1",
            (EventType.AGENT_RESULT_RECORDED.value,),
        ).fetchone()
        assert row is not None
        payload = json.loads(row[1])
        payload["proposed_patch"]["unified_diff"] = payload["proposed_patch"][
            "unified_diff"
        ].replace("a + b", "a * b")
        conn.execute(
            "UPDATE task_events SET payload_json = ? WHERE sequence_id = ?",
            (json.dumps(payload), row[0]),
        )
        conn.commit()
    finally:
        conn.close()

    rc_tampered = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-sha",
            "--repo",
            str(repo),
            "--expected-sha256",
            recorded_sha,
        ]
    )
    assert rc_tampered == 1
    assert "do not match recorded SHA-256" in capsys.readouterr().err
    assert _snapshot_tree(wt_path) == wt_before
    assert _snapshot_tree(repo) == main_before

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        events = Orchestrator(store).get_history("patch-sha")
        assert all(ev.event_type != EventType.PATCH_APPLIED for ev in events)
    finally:
        store.close()


def test_apply_patch_rejects_bad_context_and_symlink_mode_without_modifying_trees(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "repo_bad", "patch-bad")
    db_path = tmp_path / "patch_bad.db"
    wt_before = _snapshot_tree(wt_path)
    main_before = _snapshot_tree(repo)

    # Syntactically valid unified diff whose context does not match calc.py.
    wrong_context_diff = (
        "diff --git a/calc.py b/calc.py\n"
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def nonexistent_fn():\n"
        "-    return 0\n"
        "+    return 1\n"
    )
    _ev1, sha1 = _record_dev_patch(db_path, "patch-bad", wrong_context_diff)
    rc_ctx = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-bad",
            "--repo",
            str(repo),
            "--expected-sha256",
            sha1,
        ]
    )
    assert rc_ctx == 1
    ctx_out = json.loads(capsys.readouterr().out)
    assert ctx_out["checked"] is True
    assert ctx_out["applied"] is False
    assert ctx_out["apply_check"]["valid"] is False
    assert _snapshot_tree(wt_path) == wt_before
    assert _snapshot_tree(repo) == main_before

    # Symlink creation patch passes syntax check and apply-check, rejected by workspace.apply().
    repo_sym, wt_sym, _sha_sym = _init_repo_with_worktree(tmp_path, "repo_sym", "patch-sym")
    wt_sym_before = _snapshot_tree(wt_sym)
    main_sym_before = _snapshot_tree(repo_sym)
    symlink_diff = (
        "diff --git a/escape_link b/escape_link\n"
        "new file mode 120000\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/escape_link\n"
        "@@ -0,0 +1,1 @@\n"
        "+../outside\n"
        "\\ No newline at end of file\n"
    )
    _ev2, sha2 = _record_dev_patch(db_path, "patch-sym", symlink_diff)
    rc_sym = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-sym",
            "--repo",
            str(repo_sym),
            "--expected-sha256",
            sha2,
        ]
    )
    assert rc_sym == 1
    sym_out = json.loads(capsys.readouterr().out)
    assert sym_out["applied"] is False
    assert "symlink" in sym_out["apply"]["message"].lower()
    assert _snapshot_tree(wt_sym) == wt_sym_before
    assert _snapshot_tree(repo_sym) == main_sym_before

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        for tid in ("patch-bad", "patch-sym"):
            assert all(e.event_type != EventType.PATCH_APPLIED for e in orch.get_history(tid))
            assert orch.check_task_integrity(tid).healthy is True
    finally:
        store.close()


def test_secret_in_patch_is_redacted_and_fails_closed_before_apply(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "repo_sec", "patch-sec")
    db_path = tmp_path / "patch_sec.db"
    wt_before = _snapshot_tree(wt_path)
    main_before = _snapshot_tree(repo)
    secret_diff = (
        "diff --git a/calc.py b/calc.py\n"
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a - b\n"
        f'+    return a + b  # "{_TEST_SECRET}"\n'
    )
    expected_pre_redaction_sha = hashlib.sha256(secret_diff.encode("utf-8")).hexdigest()
    with pytest.raises(ProviderResponseError, match="sensitive secret material"):
        _record_dev_patch(db_path, "patch-sec", secret_diff)

    # Raw SQLite database must not contain the secret or raw patch diff.
    conn = sqlite3.connect(str(db_path))
    try:
        dump_text = "\n".join(conn.iterdump())
    finally:
        conn.close()
    assert _TEST_SECRET not in dump_text
    assert "diff --git a/calc.py" not in dump_text
    assert "unified_diff" not in dump_text
    assert "patch_omitted" in dump_text

    # Attempting to apply when the tainted patch was rejected must fail closed cleanly.
    rc = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-sec",
            "--repo",
            str(repo),
            "--expected-sha256",
            expected_pre_redaction_sha,
        ]
    )
    assert rc == 1
    assert "is not an accepted SUCCESS result" in capsys.readouterr().err
    assert _snapshot_tree(wt_path) == wt_before
    assert _snapshot_tree(repo) == main_before

    # Verify secret passed in --actor is redacted in PATCH_APPLIED event.
    repo2, _wt2, _sha2 = _init_repo_with_worktree(tmp_path, "repo_sec_actor", "patch-sec-actor")
    _ev2, sha2 = _record_dev_patch(db_path, "patch-sec-actor", _valid_fix_diff())
    rc2 = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-sec-actor",
            "--repo",
            str(repo2),
            "--expected-sha256",
            sha2,
            "--actor",
            f"human:{_TEST_SECRET}",
        ]
    )
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert _TEST_SECRET not in json.dumps(out2)
    assert "[REDACTED]" in out2["event"]["payload"]["requested_by"]

    conn2 = sqlite3.connect(str(db_path))
    try:
        dump2 = "\n".join(conn2.iterdump())
    finally:
        conn2.close()
    assert _TEST_SECRET not in dump2


def test_cli_develop_redacts_patch_secret_and_exposes_apply_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "dev_cli_patch.db"
    diff_with_secret = (
        "diff --git a/calc.py b/calc.py\n"
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a - b\n"
        f'+    return a + b  # "{_TEST_SECRET}"\n'
    )
    orig_default = MockProvider._default_result

    def patched_default(request: Any) -> AgentResult:
        if request.role == AgentRole.DEVELOPER:
            return AgentResult(
                role=AgentRole.DEVELOPER,
                status=ResultStatus.SUCCESS,
                summary="Patch proposal with secret.",
                proposed_patch=ProposedPatch(unified_diff=diff_with_secret),
                recommended_next_state=WorkflowState.REVIEWING,
            )
        return orig_default(request)

    monkeypatch.setattr(MockProvider, "_default_result", staticmethod(patched_default))
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "create",
                "--task-id",
                "dev-cli-p",
                "--title",
                "CLI patch",
                "--description",
                "Verify CLI redaction and digest output.",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli_main(
            ["--db", str(db_path), "--json", "task", "plan", "dev-cli-p", "--provider", "mock"]
        )
        == 0
    )
    capsys.readouterr()
    assert cli_main(["--db", str(db_path), "--json", "task", "approve", "dev-cli-p"]) == 0
    capsys.readouterr()
    # Without --repo (no secret scanner), CLI rejects any returned proposed_patch pre-persistence.
    rc_no_repo = cli_main(
        ["--db", str(db_path), "--json", "task", "develop", "dev-cli-p", "--provider", "mock"]
    )
    cap_no_repo = capsys.readouterr()
    assert rc_no_repo == 1
    assert "secret scanner is required" in cap_no_repo.err
    assert _TEST_SECRET not in cap_no_repo.out
    assert _TEST_SECRET not in cap_no_repo.err

    # With --repo, tainted patch is also rejected without storing the secret or raw patch.
    cli_repo, _cli_wt, _cli_sha = _init_repo_with_worktree(tmp_path, "repo_cli_p", "dev-cli-p")
    rc_tainted = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "develop",
            "dev-cli-p",
            "--provider",
            "mock",
            "--repo",
            str(cli_repo),
        ]
    )
    cap_tainted = capsys.readouterr()
    assert rc_tainted == 1
    assert "sensitive secret material" in cap_tainted.err
    assert _TEST_SECRET not in cap_tainted.out
    assert _TEST_SECRET not in cap_tainted.err

    # Clean patch with --repo succeeds and advertises apply_patch.
    clean_diff = _valid_fix_diff()
    clean_sha = hashlib.sha256(clean_diff.encode("utf-8")).hexdigest()

    def clean_default(request: Any) -> AgentResult:
        if request.role == AgentRole.DEVELOPER:
            return AgentResult(
                role=AgentRole.DEVELOPER,
                status=ResultStatus.SUCCESS,
                summary="Clean patch proposal.",
                proposed_patch=ProposedPatch(unified_diff=clean_diff),
                recommended_next_state=WorkflowState.REVIEWING,
            )
        return orig_default(request)

    monkeypatch.setattr(MockProvider, "_default_result", staticmethod(clean_default))
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "develop",
                "dev-cli-p",
                "--provider",
                "mock",
                "--repo",
                str(cli_repo),
            ]
        )
        == 0
    )
    raw_out = capsys.readouterr().out
    assert _TEST_SECRET not in raw_out
    out = json.loads(raw_out)
    assert out["proposal"]["proposed_patch"]["sha256"] == clean_sha
    assert clean_sha in out["next_actions"]["apply_patch"]

    # Non-SUCCESS Developer result must not advertise apply_patch in next_actions.
    def non_success_default(request: Any) -> AgentResult:
        if request.role == AgentRole.DEVELOPER:
            return AgentResult(
                role=AgentRole.DEVELOPER,
                status=ResultStatus.CHANGES_REQUESTED,
                summary="Draft patch needs changes.",
                proposed_patch=ProposedPatch(unified_diff=clean_diff),
                recommended_next_state=None,
            )
        return orig_default(request)

    monkeypatch.setattr(MockProvider, "_default_result", staticmethod(non_success_default))
    assert (
        cli_main(
            [
                "--db",
                str(db_path),
                "--json",
                "task",
                "develop",
                "dev-cli-p",
                "--provider",
                "mock",
                "--repo",
                str(cli_repo),
            ]
        )
        == 0
    )
    non_ok_out = json.loads(capsys.readouterr().out)
    assert "apply_patch" not in non_ok_out["next_actions"]
    # record-event must not accept workspace.patch_applied as a role/status spoof.
    with pytest.raises(SystemExit) as exc_info:
        cli_main(
            [
                "--db",
                str(db_path),
                "task",
                "record-event",
                "dev-cli-p",
                "--role",
                PATCH_APPLIED_ACTOR,
                "--status",
                "success",
                "--summary",
                "spoof",
            ]
        )
    assert exc_info.value.code != 0


def test_apply_patch_guards_dirty_worktree_stale_event_actor_and_integrity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, wt_path, _base_sha = _init_repo_with_worktree(tmp_path, "repo_guard", "patch-guard")
    db_path = tmp_path / "patch_guard.db"
    diff_text = _valid_fix_diff()
    _ev1, sha1 = _record_dev_patch(db_path, "patch-guard", diff_text)

    # 1. Agent/LLM actor refused.
    rc_agent = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-guard",
            "--repo",
            str(repo),
            "--expected-sha256",
            sha1,
            "--actor",
            "developer",
        ]
    )
    assert rc_agent == 1
    assert "cannot apply workspace patch" in capsys.readouterr().err

    # 2. Dirty worktree refused without discarding existing local edits.
    (wt_path / "calc.py").write_text("# dirty local work\n", encoding="utf-8", newline="\n")
    rc_dirty = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-guard",
            "--repo",
            str(repo),
            "--expected-sha256",
            sha1,
        ]
    )
    assert rc_dirty == 1
    assert "not clean" in capsys.readouterr().err.lower()
    assert (wt_path / "calc.py").read_text(encoding="utf-8") == "# dirty local work\n"

    # 3. Non-SUCCESS Developer result refused.
    repo_fail, wt_fail, _sha_fail = _init_repo_with_worktree(tmp_path, "repo_fail", "patch-fail")
    _ev_f, sha_f = _record_dev_patch(
        db_path, "patch-fail", diff_text, status=ResultStatus.CHANGES_REQUESTED
    )
    rc_fail = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-fail",
            "--repo",
            str(repo_fail),
            "--expected-sha256",
            sha_f,
        ]
    )
    assert rc_fail == 1
    assert "not an accepted SUCCESS result" in capsys.readouterr().err
    assert "return a - b" in (wt_fail / "calc.py").read_text(encoding="utf-8")

    # 4. Stale Developer event superseded by a newer Developer event is refused.
    repo_stale, _wt_stale, _sha_s = _init_repo_with_worktree(tmp_path, "repo_stale", "patch-stale")
    old_ev_id, old_sha = _record_dev_patch(db_path, "patch-stale", diff_text)
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        orch.record_agent_result(
            "patch-stale",
            AgentResult(
                role=AgentRole.DEVELOPER,
                status=ResultStatus.SUCCESS,
                summary="Newer proposal without patch.",
            ),
        )
    finally:
        store.close()
    rc_stale = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-stale",
            "--repo",
            str(repo_stale),
            "--expected-sha256",
            old_sha,
            "--event-id",
            old_ev_id,
        ]
    )
    assert rc_stale == 1
    assert "stale" in capsys.readouterr().err.lower()

    # 5. Concurrent state drift during apply prevents PATCH_APPLIED without discarding edits.
    repo_race, wt_race, _sha_r = _init_repo_with_worktree(tmp_path, "repo_race", "patch-race")
    _ev_r, sha_r = _record_dev_patch(db_path, "patch-race", diff_text)
    real_apply = GitWorktreeManager.apply

    def racing_apply(
        self: GitWorktreeManager,
        task_id: str,
        patch_path: Any,
        *,
        expected_sha256: str,
        **kw: Any,
    ) -> Any:
        result = real_apply(self, task_id, patch_path, expected_sha256=expected_sha256, **kw)
        race_store = SQLiteTaskEventStore(db_path)
        race_store.initialize()
        try:
            Orchestrator(race_store).transition_task(task_id, WorkflowState.REVIEWING)
        finally:
            race_store.close()
        return result

    monkeypatch.setattr(GitWorktreeManager, "apply", racing_apply)
    rc_race = cli_main(
        [
            "--db",
            str(db_path),
            "--json",
            "task",
            "apply-patch",
            "patch-race",
            "--repo",
            str(repo_race),
            "--expected-sha256",
            sha_r,
        ]
    )
    assert rc_race == 1
    err_race = capsys.readouterr().err
    assert "NOT discarded" in err_race
    assert "return a + b" in (wt_race / "calc.py").read_text(encoding="utf-8")

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        with pytest.raises(ConcurrentModificationError):
            orch.record_patch_applied(
                "patch-race",
                PatchAppliedPayload(
                    source_event_id=_ev_r,
                    patch_sha256=sha_r,
                    patch_bytes=len(diff_text.encode("utf-8")),
                    worktree_branch="kerno/patch-race",
                    base_commit="b" * 40,
                    worktree_fingerprint="c" * 64,
                    summary="Should fail CAS.",
                ),
                expected_state=WorkflowState.IMPLEMENTING,
                expected_retry_count=0,
            )
        # Wrong state rejected by get_developer_patch_for_apply.
        with pytest.raises(InvalidStateTransitionError):
            orch.get_developer_patch_for_apply("patch-race", expected_sha256=sha_r)
        assert all(e.event_type != EventType.PATCH_APPLIED for e in orch.get_history("patch-race"))
    finally:
        store.close()


def test_integrity_check_flags_corrupted_patch_applied_event(tmp_path: Path) -> None:
    db_path = tmp_path / "patch_int.db"
    diff_text = _valid_fix_diff()
    dev_ev_id, sha = _record_dev_patch(db_path, "patch-int", diff_text)

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        orch = Orchestrator(store)
        task = orch.get_task("patch-int")
        dev_ev = orch.get_history("patch-int")[-1]
        dev_req_id = dev_ev.payload.get("request_id")
        # Bogus or missing source_request_id must be rejected by record_patch_applied.
        with pytest.raises(InvalidStateTransitionError, match="source_request_id"):
            orch.record_patch_applied(
                "patch-int",
                PatchAppliedPayload(
                    source_event_id=dev_ev_id,
                    source_request_id="req_mismatch",
                    patch_sha256=sha,
                    patch_bytes=len(diff_text.encode("utf-8")),
                    worktree_branch="kerno/patch-int",
                    base_commit="b" * 40,
                    worktree_fingerprint="c" * 64,
                    summary="Wrong request id.",
                ),
                expected_state=task.state,
                expected_retry_count=task.retry_count,
            )
        with pytest.raises(InvalidStateTransitionError, match="source_request_id"):
            orch.record_patch_applied(
                "patch-int",
                PatchAppliedPayload(
                    source_event_id=dev_ev_id,
                    source_request_id=None,
                    patch_sha256=sha,
                    patch_bytes=len(diff_text.encode("utf-8")),
                    worktree_branch="kerno/patch-int",
                    base_commit="b" * 40,
                    worktree_fingerprint="c" * 64,
                    summary="Missing request id.",
                ),
                expected_state=task.state,
                expected_retry_count=task.retry_count,
            )
        orch.record_patch_applied(
            "patch-int",
            PatchAppliedPayload(
                source_event_id=dev_ev_id,
                source_request_id=dev_req_id,
                patch_sha256=sha,
                patch_bytes=len(diff_text.encode("utf-8")),
                worktree_branch="kerno/patch-int",
                base_commit="b" * 40,
                worktree_fingerprint="c" * 64,
                summary="Recorded ok.",
            ),
            expected_state=task.state,
            expected_retry_count=task.retry_count,
        )
        assert orch.check_task_integrity("patch-int").healthy is True
    finally:
        store.close()

    # Corrupt actor and source_event_id directly in SQLite.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP TRIGGER trg_task_events_no_update")
        row = conn.execute(
            "SELECT sequence_id, payload_json FROM task_events WHERE event_type = ?",
            (EventType.PATCH_APPLIED.value,),
        ).fetchone()
        assert row is not None
        payload = json.loads(row[1])
        payload["patch_sha256"] = "f" * 64
        conn.execute(
            "UPDATE task_events SET actor = ?, payload_json = ? WHERE sequence_id = ?",
            ("human:spoofed", json.dumps(payload), row[0]),
        )
        conn.commit()
    finally:
        conn.close()

    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        report = Orchestrator(store).check_task_integrity("patch-int")
        assert report.healthy is False
        codes = {issue.code for issue in report.issues}
        assert "patch_applied_payload_invalid" in codes
        assert len(report.issues) >= 2
    finally:
        store.close()

    # Integrity check must also flag a forged PATCH_APPLIED referencing a superseded patch
    # or a redacted/tampered source Developer diff.
    db_path2 = tmp_path / "patch_int_stale.db"
    old_ev_id, old_sha = _record_dev_patch(db_path2, "patch-int-2", diff_text)
    store2 = SQLiteTaskEventStore(db_path2)
    store2.initialize()
    try:
        orch2 = Orchestrator(store2)
        old_ev = orch2.get_history("patch-int-2")[-1]
        orch2.record_agent_result(
            "patch-int-2",
            AgentResult(
                role=AgentRole.DEVELOPER,
                status=ResultStatus.SUCCESS,
                summary="Superseding proposal.",
            ),
        )
        forged_payload = PatchAppliedPayload(
            source_event_id=old_ev_id,
            source_request_id=old_ev.payload.get("request_id"),
            patch_sha256=old_sha,
            patch_bytes=len(diff_text.encode("utf-8")),
            worktree_branch="kerno/patch-int-2",
            base_commit="b" * 40,
            worktree_fingerprint="c" * 64,
            summary="Forged stale apply.",
        )
        store2.append_event(
            TaskEvent(
                event_id="evt_forged_stale_apply",
                task_id="patch-int-2",
                event_type=EventType.PATCH_APPLIED,
                from_state=WorkflowState.IMPLEMENTING,
                to_state=WorkflowState.IMPLEMENTING,
                actor=PATCH_APPLIED_ACTOR,
                payload=forged_payload.model_dump(mode="json"),
            )
        )
        rep2 = orch2.check_task_integrity("patch-int-2")
        assert rep2.healthy is False
        assert any("latest accepted Developer patch" in issue.message for issue in rep2.issues)
    finally:
        store2.close()

    # Forged PATCH_APPLIED against a tampered/redacted source Developer diff must fail integrity.
    db_path3 = tmp_path / "patch_int_redacted.db"
    secret_diff = (
        "diff --git a/calc.py b/calc.py\n"
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a - b\n"
        f'+    return a + b  # "{_TEST_SECRET}"\n'
    )
    sec_sha = hashlib.sha256(secret_diff.encode("utf-8")).hexdigest()
    store3 = SQLiteTaskEventStore(db_path3)
    store3.initialize()
    try:
        orch3 = Orchestrator(
            store3,
            providers={
                "mock": MockProvider(
                    scripted_results=[
                        AgentResult(
                            role=AgentRole.ARCHITECT,
                            status=ResultStatus.SUCCESS,
                            summary="Plan.",
                            recommended_next_state=WorkflowState.AWAITING_APPROVAL,
                        )
                    ]
                )
            },
        )
        _advance_to_implementing_with_plan(orch3, "patch-int-3")
        sec_ev_id = "evt_tampered_redacted_dev"
        store3.append_event(
            TaskEvent(
                event_id=sec_ev_id,
                task_id="patch-int-3",
                event_type=EventType.AGENT_RESULT_RECORDED,
                from_state=WorkflowState.IMPLEMENTING,
                to_state=WorkflowState.IMPLEMENTING,
                actor="developer",
                payload={
                    "role": AgentRole.DEVELOPER.value,
                    "status": ResultStatus.SUCCESS.value,
                    "summary": "Tampered redacted source diff.",
                    "proposed_patch": {
                        "format": "unified_diff",
                        "unified_diff": redact_text(secret_diff),
                        "sha256": sec_sha,
                    },
                },
            )
        )
        sec_ev = orch3.get_history("patch-int-3")[-1]
        store3.append_event(
            TaskEvent(
                event_id="evt_forged_redacted_apply",
                task_id="patch-int-3",
                event_type=EventType.PATCH_APPLIED,
                from_state=WorkflowState.IMPLEMENTING,
                to_state=WorkflowState.IMPLEMENTING,
                actor=PATCH_APPLIED_ACTOR,
                payload=PatchAppliedPayload(
                    source_event_id=sec_ev_id,
                    source_request_id=sec_ev.payload.get("request_id"),
                    patch_sha256=sec_sha,
                    patch_bytes=len(secret_diff.encode("utf-8")),
                    worktree_branch="kerno/patch-int-3",
                    base_commit="b" * 40,
                    worktree_fingerprint="c" * 64,
                    summary="Forged redacted apply.",
                ).model_dump(mode="json"),
            )
        )
        rep3 = orch3.check_task_integrity("patch-int-3")
        assert rep3.healthy is False
        assert any("pinned SHA-256 digest" in issue.message for issue in rep3.issues)
    finally:
        store3.close()
