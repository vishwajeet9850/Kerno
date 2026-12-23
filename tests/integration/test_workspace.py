"""Offline tests for Milestone 2, Slice 1 GitWorktreeManager and workspace CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from autofoundry import GitWorktreeManager, WorkspaceError, validate_task_id
from autofoundry.cli import main as cli_main

pytestmark = pytest.mark.integration


def _git(repo: Path, *args: str) -> str:
    git_exe = shutil.which("git")
    assert git_exe is not None, "git executable required for workspace tests"
    proc = subprocess.run(
        [git_exe, *args],
        cwd=str(repo),
        shell=False,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> tuple[Path, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Kerno Test")
    _git(path, "config", "user.email", "test@example.invalid")
    (path / ".gitignore").write_text(".autofoundry/\n", encoding="utf-8")
    (path / "README.md").write_text("hello kerno\n", encoding="utf-8")
    _git(path, "add", ".gitignore", "README.md")
    _git(path, "commit", "-m", "Initial commit")
    head = _git(path, "rev-parse", "HEAD")
    return path.resolve(), head


def test_workspace_clean_create_status_remove_and_main_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, base_sha = _init_repo(tmp_path / "repo")
    main_branch_before = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")

    # 1. Create via CLI
    rc_create = cli_main(["--json", "workspace", "create", "task_001", "--repo", str(repo)])
    assert rc_create == 0
    created = json.loads(capsys.readouterr().out)
    wt_path = repo / ".autofoundry" / "worktrees" / "task_001"
    meta_path = repo / ".autofoundry" / "worktree-meta" / "task_001.json"

    assert created["task_id"] == "task_001"
    assert created["branch"] == "af/task_001"
    assert created["exists"] is True
    assert created["registered"] is True
    assert created["clean"] is True
    assert created["base_commit_sha"] == base_sha
    assert created["head_commit_sha"] == base_sha
    assert created["branch_created"] is True
    assert Path(created["worktree_path"]) == wt_path.resolve()
    assert wt_path.is_dir()
    assert meta_path.is_file()
    assert (wt_path / "README.md").read_text(encoding="utf-8") == "hello kerno\n"

    # Main worktree remains completely unchanged.
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == main_branch_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert (repo / "README.md").read_text(encoding="utf-8") == "hello kerno\n"

    # 2. Status via CLI
    rc_status = cli_main(["--json", "workspace", "status", "task_001", "--repo", str(repo)])
    assert rc_status == 0
    status = json.loads(capsys.readouterr().out)
    assert status["exists"] is True
    assert status["registered"] is True
    assert status["clean"] is True
    assert status["base_commit_sha"] == base_sha
    assert status["branch"] == "af/task_001"

    # 3. Remove via CLI
    rc_remove = cli_main(["--json", "workspace", "remove", "task_001", "--repo", str(repo)])
    assert rc_remove == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed["removed"] is True
    assert removed["exists"] is False
    assert removed["registered"] is False
    assert removed["branch_deleted"] is True
    assert not wt_path.exists()
    assert not meta_path.exists()
    assert _git(repo, "branch", "--list", "af/task_001") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""

    # 4. Status after removal reports absent without errors.
    rc_after = cli_main(["--json", "workspace", "status", "task_001", "--repo", str(repo)])
    assert rc_after == 0
    after = json.loads(capsys.readouterr().out)
    assert after["exists"] is False
    assert after["registered"] is False


def test_workspace_refuses_dirty_source_and_dirty_worktree_removal(tmp_path: Path) -> None:
    repo, _base_sha = _init_repo(tmp_path / "dirty_repo")
    mgr = GitWorktreeManager(repo)

    # Dirty via untracked file
    dirty_file = repo / "untracked.txt"
    dirty_file.write_text("uncommitted\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="not clean"):
        mgr.create("task-dirty-src")
    assert not (repo / ".autofoundry" / "worktrees" / "task-dirty-src").exists()
    assert _git(repo, "branch", "--list", "af/task-dirty-src") == ""
    dirty_file.unlink()

    # Dirty via modified tracked file
    (repo / "README.md").write_text("modified\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="not clean"):
        mgr.create("task-dirty-mod")
    (repo / "README.md").write_text("hello kerno\n", encoding="utf-8")

    # Clean create succeeds, then dirtying the worktree refuses removal.
    info = mgr.create("task-dirty-wt")
    wt_path = Path(info.worktree_path)
    (wt_path / "notes.txt").write_text("work in progress\n", encoding="utf-8")

    st = mgr.status("task-dirty-wt")
    assert st.clean is False
    assert any("notes.txt" in line for line in st.status_lines)

    with pytest.raises(WorkspaceError, match="uncommitted or untracked"):
        mgr.remove("task-dirty-wt")
    assert wt_path.exists()
    assert _git(repo, "branch", "--list", "af/task-dirty-wt") != ""

    # Clean up the worktree file and verify safe removal now works.
    (wt_path / "notes.txt").unlink()
    rem = mgr.remove("task-dirty-wt")
    assert rem.removed is True
    assert rem.branch_deleted is True


def test_workspace_preserves_preexisting_or_unmerged_branches(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path / "branches_repo")
    mgr = GitWorktreeManager(repo)

    # 1. Pre-existing branch refuses create.
    _git(repo, "branch", "af/preexisting")
    with pytest.raises(WorkspaceError, match="already exists"):
        mgr.create("preexisting")
    assert _git(repo, "rev-parse", "af/preexisting") == base_sha

    # 2. Removing a worktree without ownership metadata keeps the branch.
    info = mgr.create("no-meta")
    meta_path = repo / ".autofoundry" / "worktree-meta" / "no-meta.json"
    meta_path.unlink()
    rem = mgr.remove("no-meta")
    assert rem.removed is True
    assert rem.branch_deleted is False
    assert _git(repo, "branch", "--list", "af/no-meta") != ""
    assert not Path(info.worktree_path).exists()

    # 3. Unmerged commit on owned branch is NOT force-deleted by safe remove.
    info2 = mgr.create("unmerged")
    wt2 = Path(info2.worktree_path)
    (wt2 / "feature.txt").write_text("new commit\n", encoding="utf-8")
    _git(wt2, "add", "feature.txt")
    _git(wt2, "commit", "-m", "Worktree commit")
    rem2 = mgr.remove("unmerged")
    assert rem2.removed is True
    assert rem2.branch_deleted is False
    assert rem2.note is not None
    assert _git(repo, "branch", "--list", "af/unmerged") != ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "../escape",
        "..\\escape",
        "a/b",
        "a\\b",
        "/abs",
        "C:\\abs",
        ".",
        "..",
        ".git",
        ".env",
        ".env.local",
        "task..1",
        "task.1",
        "--force",
        "-b",
        "CON",
        "nul",
        "a" * 65,
    ],
)
def test_workspace_rejects_invalid_and_traversal_task_ids(
    tmp_path: Path,
    bad_id: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(WorkspaceError):
        validate_task_id(bad_id)

    repo, _ = _init_repo(tmp_path / "val_repo")
    rc = cli_main(["workspace", "create", "--repo", str(repo), "--", bad_id])
    assert rc == 1
    assert "Error:" in capsys.readouterr().err


def test_workspace_rejects_symlinks_unregistered_dirs_linked_repo_and_forbidden_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = _init_repo(tmp_path / "sec_repo")
    mgr = GitWorktreeManager(repo)

    # 1. --repo targeting .git or .env is rejected.
    with pytest.raises(WorkspaceError, match="Forbidden repository path component"):
        GitWorktreeManager(repo / ".git").create("ok-1")
    env_dir = tmp_path / ".env"
    env_dir.mkdir()
    with pytest.raises(WorkspaceError, match="Forbidden repository path component"):
        GitWorktreeManager(env_dir).create("ok-1")

    # 2. Unregistered directory at managed path cannot be removed.
    unreg = repo / ".autofoundry" / "worktrees" / "unreg-1"
    unreg.mkdir(parents=True)
    (unreg / "keep.txt").write_text("do not delete\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="not a registered Git worktree"):
        mgr.remove("unreg-1")
    assert (unreg / "keep.txt").exists()

    # 3. Linked worktree cannot be used as the source repo for create.
    created = mgr.create("linked-src")
    with pytest.raises(WorkspaceError, match="main worktree"):
        GitWorktreeManager(created.worktree_path).create("nested-1")
    mgr.remove("linked-src")

    # 4. Symlink escape detection (real symlink when permitted, plus simulated fallback).
    escape_target = tmp_path / "outside"
    escape_target.mkdir()
    sym_path = repo / ".autofoundry" / "worktrees" / "sym-1"
    sym_path.parent.mkdir(parents=True, exist_ok=True)
    real_symlink_created = False
    try:
        os.symlink(escape_target, sym_path, target_is_directory=True)
        real_symlink_created = True
    except (OSError, NotImplementedError):
        pass

    if real_symlink_created:
        with pytest.raises(WorkspaceError, match="symlink"):
            mgr.remove("sym-1")
        with pytest.raises(WorkspaceError, match="symlink"):
            mgr.status("sym-1")
    else:
        orig_is_symlink = Path.is_symlink

        def fake_is_symlink(self: Path) -> bool:
            if self == sym_path:
                return True
            return orig_is_symlink(self)

        monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
        with pytest.raises(WorkspaceError, match="symlink"):
            mgr.remove("sym-1")
        with pytest.raises(WorkspaceError, match="symlink"):
            mgr.status("sym-1")


def test_workspace_uses_shell_false_and_never_uses_force_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = _init_repo(tmp_path / "spy_repo")
    recorded_calls: list[tuple[list[str], bool]] = []
    real_run = subprocess.run

    def spy_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        recorded_calls.append((list(cmd), bool(kwargs.get("shell", False))))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("autofoundry.workspace.subprocess.run", spy_run)
    mgr = GitWorktreeManager(repo)
    mgr.create("spy-1")
    mgr.status("spy-1")
    mgr.remove("spy-1")

    assert recorded_calls
    for cmd, used_shell in recorded_calls:
        assert used_shell is False
        assert "--force" not in cmd
        assert "-f" not in cmd
        assert "-D" not in cmd


def test_workspace_refuses_create_when_managed_paths_not_git_ignored(tmp_path: Path) -> None:
    repo = tmp_path / "no_ignore_repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Kerno Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "README.md").write_text("no gitignore\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "Initial commit")
    repo = repo.resolve()
    head_before = _git(repo, "rev-parse", "HEAD")

    mgr = GitWorktreeManager(repo)
    with pytest.raises(WorkspaceError, match="not ignored by Git"):
        mgr.create("task-no-ignore")

    assert not (repo / ".autofoundry").exists()
    assert _git(repo, "branch", "--list", "af/task-no-ignore") == ""
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert [p.name for p in repo.iterdir() if p.name != ".git"] == ["README.md"]


def test_workspace_refuses_create_when_metadata_path_only_unignored(tmp_path: Path) -> None:
    repo = tmp_path / "partial_ignore_repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Kerno Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text(".autofoundry/worktrees/\n", encoding="utf-8")
    (repo / "README.md").write_text("partial gitignore\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "README.md")
    _git(repo, "commit", "-m", "Initial commit")
    repo = repo.resolve()

    mgr = GitWorktreeManager(repo)
    with pytest.raises(WorkspaceError, match=r"metadata path.*not ignored by Git"):
        mgr.create("task-meta-unignored")

    assert not (repo / ".autofoundry").exists()
    assert _git(repo, "branch", "--list", "af/task-meta-unignored") == ""


def test_workspace_refuses_remove_with_ignored_env_file_and_keeps_it(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path / "ignored_wt_repo")
    # Add .env ignore rule in a committed .gitignore so the worktree inherits it.
    (repo / ".gitignore").write_text(".autofoundry/\n.env\nignored_dir/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "Ignore .env and ignored_dir")

    mgr = GitWorktreeManager(repo)
    info = mgr.create("task-ignored")
    wt_path = Path(info.worktree_path)
    env_file = wt_path / ".env"
    env_file.write_text("PLACEHOLDER=do_not_delete\n", encoding="utf-8")
    ignored_dir = wt_path / "ignored_dir"
    ignored_dir.mkdir()
    (ignored_dir / "keep.txt").write_text("keep\n", encoding="utf-8")

    with pytest.raises(WorkspaceError, match="ignored"):
        mgr.remove("task-ignored")

    assert wt_path.exists()
    assert env_file.is_file()
    assert env_file.read_text(encoding="utf-8") == "PLACEHOLDER=do_not_delete\n"
    assert (ignored_dir / "keep.txt").is_file()
    assert _git(repo, "branch", "--list", "af/task-ignored") != ""


def test_workspace_refuses_create_when_metadata_already_exists(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path / "existing_meta_repo")
    meta_path = repo / ".autofoundry" / "worktree-meta" / "task-meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    original = '{"sentinel": "preserve-me"}\n'
    meta_path.write_text(original, encoding="utf-8")

    mgr = GitWorktreeManager(repo)
    with pytest.raises(WorkspaceError, match="metadata already exists"):
        mgr.create("task-meta")

    assert meta_path.read_text(encoding="utf-8") == original
    assert not (repo / ".autofoundry" / "worktrees" / "task-meta").exists()
    assert _git(repo, "branch", "--list", "af/task-meta") == ""
