"""Offline tests for Milestone 2, Slice 1 GitWorktreeManager and workspace CLI."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from kerno import (
    MAX_PATCH_BYTES,
    GitWorktreeManager,
    PatchApplyResult,
    PatchCheckResult,
    WorkspaceError,
    validate_task_id,
)
from kerno.cli import main as cli_main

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
    (path / ".gitignore").write_text(".kerno/\n", encoding="utf-8")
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
    wt_path = repo / ".kerno" / "worktrees" / "task_001"
    meta_path = repo / ".kerno" / "worktree-meta" / "task_001.json"

    assert created["task_id"] == "task_001"
    assert created["branch"] == "kerno/task_001"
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
    assert status["branch"] == "kerno/task_001"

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
    assert _git(repo, "branch", "--list", "kerno/task_001") == ""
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
    assert not (repo / ".kerno" / "worktrees" / "task-dirty-src").exists()
    assert _git(repo, "branch", "--list", "kerno/task-dirty-src") == ""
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
    assert _git(repo, "branch", "--list", "kerno/task-dirty-wt") != ""

    # Clean up the worktree file and verify safe removal now works.
    (wt_path / "notes.txt").unlink()
    rem = mgr.remove("task-dirty-wt")
    assert rem.removed is True
    assert rem.branch_deleted is True


def test_workspace_preserves_preexisting_or_unmerged_branches(tmp_path: Path) -> None:
    repo, base_sha = _init_repo(tmp_path / "branches_repo")
    mgr = GitWorktreeManager(repo)

    # 1. Pre-existing branch refuses create.
    _git(repo, "branch", "kerno/preexisting")
    with pytest.raises(WorkspaceError, match="already exists"):
        mgr.create("preexisting")
    assert _git(repo, "rev-parse", "kerno/preexisting") == base_sha

    # 2. Removing a worktree without ownership metadata keeps the branch.
    info = mgr.create("no-meta")
    meta_path = repo / ".kerno" / "worktree-meta" / "no-meta.json"
    meta_path.unlink()
    rem = mgr.remove("no-meta")
    assert rem.removed is True
    assert rem.branch_deleted is False
    assert _git(repo, "branch", "--list", "kerno/no-meta") != ""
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
    assert _git(repo, "branch", "--list", "kerno/unmerged") != ""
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
    unreg = repo / ".kerno" / "worktrees" / "unreg-1"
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
    sym_path = repo / ".kerno" / "worktrees" / "sym-1"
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

    monkeypatch.setattr("kerno.workspace.subprocess.run", spy_run)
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

    assert not (repo / ".kerno").exists()
    assert _git(repo, "branch", "--list", "kerno/task-no-ignore") == ""
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert [p.name for p in repo.iterdir() if p.name != ".git"] == ["README.md"]


def test_workspace_refuses_create_when_metadata_path_only_unignored(tmp_path: Path) -> None:
    repo = tmp_path / "partial_ignore_repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Kerno Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text(".kerno/worktrees/\n", encoding="utf-8")
    (repo / "README.md").write_text("partial gitignore\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "README.md")
    _git(repo, "commit", "-m", "Initial commit")
    repo = repo.resolve()

    mgr = GitWorktreeManager(repo)
    with pytest.raises(WorkspaceError, match=r"metadata path.*not ignored by Git"):
        mgr.create("task-meta-unignored")

    assert not (repo / ".kerno").exists()
    assert _git(repo, "branch", "--list", "kerno/task-meta-unignored") == ""


def test_workspace_refuses_remove_with_ignored_env_file_and_keeps_it(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path / "ignored_wt_repo")
    # Add .env ignore rule in a committed .gitignore so the worktree inherits it.
    (repo / ".gitignore").write_text(".kerno/\n.env\nignored_dir/\n", encoding="utf-8")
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
    assert _git(repo, "branch", "--list", "kerno/task-ignored") != ""


def test_workspace_refuses_create_when_metadata_already_exists(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path / "existing_meta_repo")
    meta_path = repo / ".kerno" / "worktree-meta" / "task-meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    original = '{"sentinel": "preserve-me"}\n'
    meta_path.write_text(original, encoding="utf-8")

    mgr = GitWorktreeManager(repo)
    with pytest.raises(WorkspaceError, match="metadata already exists"):
        mgr.create("task-meta")

    assert meta_path.read_text(encoding="utf-8") == original
    assert not (repo / ".kerno" / "worktrees" / "task-meta").exists()
    assert _git(repo, "branch", "--list", "kerno/task-meta") == ""


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if ".git" in rel.parts or ".kerno" in rel.parts:
            continue
        if p.is_file():
            snapshot[rel.as_posix()] = p.read_bytes()
    return snapshot


def test_workspace_apply_check_valid_patch_is_read_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, base_sha = _init_repo(tmp_path / "apply_ok_repo")
    mgr = GitWorktreeManager(repo)
    info = mgr.create("patch-ok")
    wt_path = Path(info.worktree_path)

    main_before = _snapshot_tree(repo)
    wt_before = _snapshot_tree(wt_path)
    wt_branch_before = _git(wt_path, "rev-parse", "--abbrev-ref", "HEAD")

    patch_text = (
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n"
        "+++ b/README.md\n"
        "@@ -1 +1,2 @@\n"
        " hello kerno\n"
        "+checked only\n"
        "diff --git a/added.txt b/added.txt\n"
        "new file mode 100644\n"
        "index 0000000..9daeafb\n"
        "--- /dev/null\n"
        "+++ b/added.txt\n"
        "@@ -0,0 +1 @@\n"
        "+test\n"
    )
    patch_bytes = patch_text.encode("utf-8")
    patch_file = tmp_path / "valid.patch"
    patch_file.write_bytes(patch_bytes)

    rc = cli_main(
        [
            "--json",
            "workspace",
            "apply-check",
            "patch-ok",
            "--patch",
            str(patch_file),
            "--repo",
            str(repo),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    result = PatchCheckResult.model_validate(payload)
    assert result.valid is True
    assert result.applied is False
    assert result.branch == "kerno/patch-ok"
    assert result.patch_bytes == len(patch_bytes)
    assert result.patch_sha256 == hashlib.sha256(patch_bytes).hexdigest()
    assert result.max_patch_bytes == MAX_PATCH_BYTES
    assert result.details is None

    # Worktree files, branch, HEAD, and main checkout must remain untouched.
    assert _snapshot_tree(wt_path) == wt_before
    assert not (wt_path / "added.txt").exists()
    assert _git(wt_path, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha
    assert _git(wt_path, "rev-parse", "--abbrev-ref", "HEAD") == wt_branch_before
    assert _snapshot_tree(repo) == main_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha


@pytest.mark.parametrize(
    ("name", "patch_bytes"),
    [
        (
            "conflicting",
            (
                b"diff --git a/README.md b/README.md\n"
                b"--- a/README.md\n"
                b"+++ b/README.md\n"
                b"@@ -1 +1 @@\n"
                b"-does not match\n"
                b"+replacement\n"
            ),
        ),
        ("malformed", b"not a valid git patch at all\n"),
        ("empty", b"   \n\t\n"),
        (
            "traversal",
            (
                b"diff --git a/../escape.txt b/../escape.txt\n"
                b"new file mode 100644\n"
                b"index 0000000..9daeafb\n"
                b"--- /dev/null\n"
                b"+++ b/../escape.txt\n"
                b"@@ -0,0 +1 @@\n"
                b"+nope\n"
            ),
        ),
        (
            "dotgit",
            (
                b"diff --git a/.git/config b/.git/config\n"
                b"--- a/.git/config\n"
                b"+++ b/.git/config\n"
                b"@@ -1 +1,2 @@\n"
                b" [core]\n"
                b"+\tbad = true\n"
            ),
        ),
        ("non_utf8", b"diff --git a/README.md b/README.md\n\xff\xfe\xfd\n"),
    ],
)
def test_workspace_apply_check_invalid_patches_leave_repo_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    patch_bytes: bytes,
) -> None:
    repo, base_sha = _init_repo(tmp_path / f"apply_bad_{name}")
    mgr = GitWorktreeManager(repo)
    info = mgr.create("patch-bad")
    wt_path = Path(info.worktree_path)

    main_before = _snapshot_tree(repo)
    wt_before = _snapshot_tree(wt_path)

    patch_file = tmp_path / f"{name}.patch"
    patch_file.write_bytes(patch_bytes)

    rc = cli_main(
        [
            "--json",
            "workspace",
            "apply-check",
            "patch-bad",
            "--patch",
            str(patch_file),
            "--repo",
            str(repo),
        ]
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    result = PatchCheckResult.model_validate(payload)
    assert result.valid is False
    assert result.applied is False
    assert result.patch_bytes == len(patch_bytes)
    assert result.patch_sha256 == hashlib.sha256(patch_bytes).hexdigest()

    assert _snapshot_tree(wt_path) == wt_before
    assert not (wt_path.parent / "escape.txt").exists()
    assert _git(wt_path, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha
    assert _git(wt_path, "rev-parse", "--abbrev-ref", "HEAD") == "kerno/patch-bad"
    assert _snapshot_tree(repo) == main_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha


def test_workspace_apply_check_requires_existing_registered_clean_worktree(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path / "apply_pre_repo")
    mgr = GitWorktreeManager(repo)
    patch_file = tmp_path / "ok.patch"
    patch_file.write_text(
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n"
        "+++ b/README.md\n"
        "@@ -1 +1,2 @@\n"
        " hello kerno\n"
        "+x\n",
        encoding="utf-8",
    )

    # Missing worktree
    with pytest.raises(WorkspaceError, match="does not exist"):
        mgr.apply_check("missing-wt", patch_file)

    # Unregistered directory at managed path
    unreg = repo / ".kerno" / "worktrees" / "unreg-wt"
    unreg.mkdir(parents=True)
    with pytest.raises(WorkspaceError, match="does not exist"):
        mgr.apply_check("unreg-wt", patch_file)

    # Dirty worktree (modified tracked file, then untracked file)
    info = mgr.create("dirty-wt")
    wt_path = Path(info.worktree_path)
    (wt_path / "README.md").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="not clean"):
        mgr.apply_check("dirty-wt", patch_file)

    (wt_path / "README.md").write_text("hello kerno\n", encoding="utf-8")
    (wt_path / "scratch.txt").write_text("untracked\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="not clean"):
        mgr.apply_check("dirty-wt", patch_file)


def test_workspace_apply_check_rejects_symlink_non_file_and_oversized_patches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = _init_repo(tmp_path / "apply_guard_repo")
    mgr = GitWorktreeManager(repo)
    mgr.create("guard-wt")

    # Missing patch file
    with pytest.raises(WorkspaceError, match="could not be accessed"):
        mgr.apply_check("guard-wt", tmp_path / "does_not_exist.patch")

    # Directory passed as patch
    patch_dir = tmp_path / "not_a_file"
    patch_dir.mkdir()
    with pytest.raises(WorkspaceError, match="not a regular file"):
        mgr.apply_check("guard-wt", patch_dir)

    # Empty patch path string
    with pytest.raises(WorkspaceError, match="non-empty"):
        mgr.apply_check("guard-wt", "")

    # Symlinked patch path (real symlink when permitted, else simulated)
    target = tmp_path / "real.patch"
    target.write_text("dummy\n", encoding="utf-8")
    link = tmp_path / "link.patch"
    real_symlink_created = False
    try:
        os.symlink(target, link)
        real_symlink_created = True
    except (OSError, NotImplementedError):
        pass

    if real_symlink_created:
        with pytest.raises(WorkspaceError, match="symlink"):
            mgr.apply_check("guard-wt", link)
    else:
        orig_is_symlink = Path.is_symlink

        def fake_is_symlink(self: Path) -> bool:
            if self == target:
                return True
            return orig_is_symlink(self)

        monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
        with pytest.raises(WorkspaceError, match="symlink"):
            mgr.apply_check("guard-wt", target)
        monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)

    # Size limit boundary check (custom small limit)
    exact_patch = tmp_path / "exact.patch"
    exact_data = (
        b"diff --git a/README.md b/README.md\n"
        b"--- a/README.md\n"
        b"+++ b/README.md\n"
        b"@@ -1 +1,2 @@\n"
        b" hello kerno\n"
        b"+ok\n"
    )
    exact_patch.write_bytes(exact_data)
    ok_res = mgr.apply_check("guard-wt", exact_patch, max_patch_bytes=len(exact_data))
    assert ok_res.valid is True
    assert ok_res.applied is False

    with pytest.raises(WorkspaceError, match="exceeds maximum size"):
        mgr.apply_check("guard-wt", exact_patch, max_patch_bytes=len(exact_data) - 1)

    # Default MAX_PATCH_BYTES boundary check
    oversized = tmp_path / "oversized.patch"
    oversized.write_bytes(b"a" * (MAX_PATCH_BYTES + 1))
    with pytest.raises(WorkspaceError, match=str(MAX_PATCH_BYTES)):
        mgr.apply_check("guard-wt", oversized)


def test_workspace_apply_check_uses_stdin_shell_false_and_no_unsafe_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = _init_repo(tmp_path / "apply_spy_repo")
    mgr = GitWorktreeManager(repo)
    mgr.create("spy-patch")

    patch_bytes = (
        b"diff --git a/README.md b/README.md\n"
        b"--- a/README.md\n"
        b"+++ b/README.md\n"
        b"@@ -1 +1,2 @@\n"
        b" hello kerno\n"
        b"+spy\n"
    )
    patch_file = tmp_path / "spy.patch"
    patch_file.write_bytes(patch_bytes)

    apply_calls: list[tuple[list[str], bool, bytes | None]] = []
    real_run = subprocess.run

    def spy_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        cmd_list = list(cmd)
        if len(cmd_list) >= 2 and cmd_list[1] == "apply":
            apply_calls.append((cmd_list, bool(kwargs.get("shell", False)), kwargs.get("input")))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("kerno.workspace.subprocess.run", spy_run)
    res = mgr.apply_check("spy-patch", patch_file)
    assert res.valid is True
    assert res.applied is False

    assert len(apply_calls) == 1
    cmd, used_shell, stdin_data = apply_calls[0]
    assert used_shell is False
    assert cmd[1:] == ["apply", "--check", "-"]
    assert "--unsafe-paths" not in cmd
    assert str(patch_file) not in cmd
    assert stdin_data == patch_bytes


def test_workspace_apply_check_redacts_secret_in_git_error_details(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path / "apply_redact_repo")
    mgr = GitWorktreeManager(repo)
    mgr.create("redact-wt")

    placeholder = "sk-" + "proj-TestPlaceholderValue9876543210"
    patch_file = tmp_path / "secret.patch"
    patch_file.write_text(
        f"diff --git a/{placeholder}.txt b/{placeholder}.txt\n"
        f"--- a/{placeholder}.txt\n"
        f"+++ b/{placeholder}.txt\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n",
        encoding="utf-8",
    )

    res = mgr.apply_check("redact-wt", patch_file)
    assert res.valid is False
    assert res.applied is False
    assert res.details is not None
    assert placeholder not in res.details


def test_workspace_apply_valid_patch_changes_only_task_worktree(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, base_sha = _init_repo(tmp_path / "m2s3_ok_repo")
    mgr = GitWorktreeManager(repo)
    info = mgr.create("apply-ok")
    wt_path = Path(info.worktree_path)

    main_before = _snapshot_tree(repo)
    patch_bytes = (
        b"diff --git a/README.md b/README.md\n"
        b"--- a/README.md\n"
        b"+++ b/README.md\n"
        b"@@ -1 +1,2 @@\n"
        b" hello kerno\n"
        b"+applied line\n"
        b"diff --git a/added.txt b/added.txt\n"
        b"new file mode 100644\n"
        b"index 0000000..9daeafb\n"
        b"--- /dev/null\n"
        b"+++ b/added.txt\n"
        b"@@ -0,0 +1 @@\n"
        b"+test\n"
    )
    digest = hashlib.sha256(patch_bytes).hexdigest()
    patch_file = tmp_path / "apply.patch"
    patch_file.write_bytes(patch_bytes)

    rc = cli_main(
        [
            "--json",
            "workspace",
            "apply",
            "apply-ok",
            "--patch",
            str(patch_file),
            "--expected-sha256",
            digest.upper(),
            "--repo",
            str(repo),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    result = PatchApplyResult.model_validate(payload)
    assert result.checked is True
    assert result.applied is True
    assert result.patch_sha256 == digest
    assert result.expected_sha256 == digest
    assert result.patch_bytes == len(patch_bytes)
    assert result.max_patch_bytes == MAX_PATCH_BYTES
    assert result.branch == "kerno/apply-ok"
    assert result.status_lines
    assert result.details is None

    # Only the task worktree changed, and nothing was committed.
    assert (wt_path / "README.md").read_text(encoding="utf-8") == "hello kerno\napplied line\n"
    assert (wt_path / "added.txt").read_text(encoding="utf-8") == "test\n"
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha
    assert _git(wt_path, "rev-parse", "--abbrev-ref", "HEAD") == "kerno/apply-ok"

    # Main checkout remains completely untouched.
    assert _snapshot_tree(repo) == main_before
    assert not (repo / "added.txt").exists()
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


@pytest.mark.parametrize("bad_digest", ["0" * 64, "abc123", "z" * 64, ""])
def test_workspace_apply_rejects_wrong_or_malformed_sha256_without_changes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_digest: str,
) -> None:
    repo, base_sha = _init_repo(tmp_path / "m2s3_digest_repo")
    mgr = GitWorktreeManager(repo)
    info = mgr.create("digest-wt")
    wt_path = Path(info.worktree_path)
    main_before = _snapshot_tree(repo)
    wt_before = _snapshot_tree(wt_path)

    patch_file = tmp_path / "digest.patch"
    patch_file.write_bytes(
        b"diff --git a/README.md b/README.md\n"
        b"--- a/README.md\n"
        b"+++ b/README.md\n"
        b"@@ -1 +1,2 @@\n"
        b" hello kerno\n"
        b"+should not apply\n"
    )

    rc = cli_main(
        [
            "workspace",
            "apply",
            "digest-wt",
            "--patch",
            str(patch_file),
            "--expected-sha256",
            bad_digest,
            "--repo",
            str(repo),
        ]
    )
    assert rc == 1
    assert "Error:" in capsys.readouterr().err
    assert _snapshot_tree(wt_path) == wt_before
    assert _git(wt_path, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha
    assert _snapshot_tree(repo) == main_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""


@pytest.mark.parametrize(
    ("name", "patch_bytes"),
    [
        (
            "conflicting",
            (
                b"diff --git a/README.md b/README.md\n"
                b"--- a/README.md\n"
                b"+++ b/README.md\n"
                b"@@ -1 +1 @@\n"
                b"-does not match\n"
                b"+replacement\n"
            ),
        ),
        ("malformed", b"not a valid git patch at all\n"),
        ("empty", b"   \n\t\n"),
        (
            "traversal",
            (
                b"diff --git a/../escape.txt b/../escape.txt\n"
                b"new file mode 100644\n"
                b"index 0000000..9daeafb\n"
                b"--- /dev/null\n"
                b"+++ b/../escape.txt\n"
                b"@@ -0,0 +1 @@\n"
                b"+nope\n"
            ),
        ),
        (
            "dotgit",
            (
                b"diff --git a/.git/config b/.git/config\n"
                b"--- a/.git/config\n"
                b"+++ b/.git/config\n"
                b"@@ -1 +1,2 @@\n"
                b" [core]\n"
                b"+\tbad = true\n"
            ),
        ),
        (
            "abs_posix",
            (
                b"diff --git a//tmp/escape_abs.txt b//tmp/escape_abs.txt\n"
                b"new file mode 100644\n"
                b"index 0000000..9daeafb\n"
                b"--- /dev/null\n"
                b"+++ b//tmp/escape_abs.txt\n"
                b"@@ -0,0 +1 @@\n"
                b"+nope\n"
            ),
        ),
        (
            "abs_win",
            (
                b"diff --git a/C:/escape_win.txt b/C:/escape_win.txt\n"
                b"new file mode 100644\n"
                b"index 0000000..9daeafb\n"
                b"--- /dev/null\n"
                b"+++ b/C:/escape_win.txt\n"
                b"@@ -0,0 +1 @@\n"
                b"+nope\n"
            ),
        ),
    ],
)
def test_workspace_apply_invalid_or_unsafe_patches_make_no_changes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    patch_bytes: bytes,
) -> None:
    repo, base_sha = _init_repo(tmp_path / f"m2s3_bad_{name}")
    mgr = GitWorktreeManager(repo)
    info = mgr.create("bad-wt")
    wt_path = Path(info.worktree_path)
    main_before = _snapshot_tree(repo)
    wt_before = _snapshot_tree(wt_path)

    digest = hashlib.sha256(patch_bytes).hexdigest()
    patch_file = tmp_path / f"{name}.patch"
    patch_file.write_bytes(patch_bytes)

    rc = cli_main(
        [
            "--json",
            "workspace",
            "apply",
            "bad-wt",
            "--patch",
            str(patch_file),
            "--expected-sha256",
            digest,
            "--repo",
            str(repo),
        ]
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    result = PatchApplyResult.model_validate(payload)
    assert result.checked is False
    assert result.applied is False
    assert _snapshot_tree(wt_path) == wt_before
    assert not (wt_path.parent / "escape.txt").exists()
    assert _git(wt_path, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha
    assert _snapshot_tree(repo) == main_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha


def test_workspace_apply_requires_clean_registered_worktree_and_file_guards(
    tmp_path: Path,
) -> None:
    repo, _ = _init_repo(tmp_path / "m2s3_guard_repo")
    mgr = GitWorktreeManager(repo)
    patch_bytes = (
        b"diff --git a/README.md b/README.md\n"
        b"--- a/README.md\n"
        b"+++ b/README.md\n"
        b"@@ -1 +1,2 @@\n"
        b" hello kerno\n"
        b"+guard\n"
    )
    digest = hashlib.sha256(patch_bytes).hexdigest()
    patch_file = tmp_path / "guard.patch"
    patch_file.write_bytes(patch_bytes)

    # Missing worktree
    with pytest.raises(WorkspaceError, match="does not exist"):
        mgr.apply("missing-wt", patch_file, expected_sha256=digest)

    # Unregistered directory at managed path
    unreg = repo / ".kerno" / "worktrees" / "unreg-wt"
    unreg.mkdir(parents=True)
    with pytest.raises(WorkspaceError, match="does not exist"):
        mgr.apply("unreg-wt", patch_file, expected_sha256=digest)

    # Dirty worktree (modified tracked file)
    info = mgr.create("dirty-apply-wt")
    wt_path = Path(info.worktree_path)
    (wt_path / "README.md").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="not clean"):
        mgr.apply("dirty-apply-wt", patch_file, expected_sha256=digest)
    assert (wt_path / "README.md").read_text(encoding="utf-8") == "dirty\n"

    # Dirty worktree (untracked file)
    (wt_path / "README.md").write_text("hello kerno\n", encoding="utf-8")
    (wt_path / "extra.txt").write_text("untracked\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="not clean"):
        mgr.apply("dirty-apply-wt", patch_file, expected_sha256=digest)
    (wt_path / "extra.txt").unlink()

    # Oversized patch rejected even when expected digest matches
    oversized = tmp_path / "oversized.patch"
    big_data = b"a" * (MAX_PATCH_BYTES + 1)
    oversized.write_bytes(big_data)
    big_digest = hashlib.sha256(big_data).hexdigest()
    with pytest.raises(WorkspaceError, match=str(MAX_PATCH_BYTES)):
        mgr.apply("dirty-apply-wt", oversized, expected_sha256=big_digest)
    assert _git(wt_path, "status", "--porcelain=v1", "--untracked-files=all") == ""

    # Directory passed as patch
    patch_dir = tmp_path / "patch_dir"
    patch_dir.mkdir()
    with pytest.raises(WorkspaceError, match="not a regular file"):
        mgr.apply("dirty-apply-wt", patch_dir, expected_sha256=digest)


def test_workspace_apply_reruns_check_and_applies_exact_verified_bytes_over_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _ = _init_repo(tmp_path / "m2s3_spy_repo")
    mgr = GitWorktreeManager(repo)
    info = mgr.create("spy-apply")
    wt_path = Path(info.worktree_path)

    patch_bytes = (
        b"diff --git a/README.md b/README.md\n"
        b"--- a/README.md\n"
        b"+++ b/README.md\n"
        b"@@ -1 +1,2 @@\n"
        b" hello kerno\n"
        b"+verified bytes\n"
    )
    digest = hashlib.sha256(patch_bytes).hexdigest()
    patch_file = tmp_path / "spy_apply.patch"
    patch_file.write_bytes(patch_bytes)

    apply_calls: list[tuple[list[str], bool, bytes | None, dict[str, str] | None]] = []
    real_run = subprocess.run

    def spy_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        cmd_list = list(cmd)
        if "apply" in cmd_list[1:]:
            apply_calls.append(
                (cmd_list, bool(kwargs.get("shell", False)), kwargs.get("input"), kwargs.get("env"))
            )
            # Tamper with the patch file on disk between --check and apply to prove
            # only the exact in-memory verified bytes are sent to git apply.
            if "--check" in cmd_list:
                patch_file.write_bytes(
                    b"diff --git a/README.md b/README.md\n"
                    b"--- a/README.md\n"
                    b"+++ b/README.md\n"
                    b"@@ -1 +1,2 @@\n"
                    b" hello kerno\n"
                    b"+tampered bytes\n"
                )
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr("kerno.workspace.subprocess.run", spy_run)
    res = mgr.apply("spy-apply", patch_file, expected_sha256=digest)
    assert res.checked is True
    assert res.applied is True

    assert len(apply_calls) == 3
    check_cmd, check_shell, check_stdin, _check_env = apply_calls[0]
    inspect_cmd, inspect_shell, inspect_stdin, inspect_env = apply_calls[1]
    apply_cmd, apply_shell, apply_stdin, _apply_env = apply_calls[2]
    assert check_shell is False
    assert inspect_shell is False
    assert apply_shell is False
    assert check_cmd[1:] == ["apply", "--check", "-"]
    assert inspect_cmd[1:] == ["-c", "core.splitIndex=false", "apply", "--cached", "-"]
    assert apply_cmd[1:] == ["apply", "-"]
    assert inspect_env is not None
    assert "GIT_INDEX_FILE" in inspect_env
    assert "GIT_OBJECT_DIRECTORY" in inspect_env
    assert "GIT_ALTERNATE_OBJECT_DIRECTORIES" in inspect_env
    for cmd_i in (check_cmd, inspect_cmd, apply_cmd):
        assert "--unsafe-paths" not in cmd_i
        assert str(patch_file) not in cmd_i
    assert check_stdin == patch_bytes
    assert inspect_stdin == patch_bytes
    assert apply_stdin == patch_bytes
    assert (wt_path / "README.md").read_text(encoding="utf-8") == "hello kerno\nverified bytes\n"


def test_workspace_apply_redacts_secret_in_error_details(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path / "m2s3_redact_repo")
    mgr = GitWorktreeManager(repo)
    mgr.create("redact-apply")

    placeholder = "sk-" + "proj-TestPlaceholderValue9876543210"
    patch_bytes = (
        f"diff --git a/{placeholder}.txt b/{placeholder}.txt\n"
        f"--- a/{placeholder}.txt\n"
        f"+++ b/{placeholder}.txt\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    ).encode()
    digest = hashlib.sha256(patch_bytes).hexdigest()
    patch_file = tmp_path / "secret_apply.patch"
    patch_file.write_bytes(patch_bytes)

    res = mgr.apply("redact-apply", patch_file, expected_sha256=digest)
    assert res.checked is False
    assert res.applied is False
    assert res.details is not None
    assert placeholder not in res.details


def _init_repo_with_symlink_and_submodule(path: Path) -> tuple[Path, str, str, str]:
    """Create a repo with tracked mode 120000 symlink and 160000 submodule entries."""
    repo, _ = _init_repo(path)
    git_exe = shutil.which("git")
    assert git_exe is not None

    def _hash_blob(data: bytes) -> str:
        proc = subprocess.run(
            [git_exe, "hash-object", "-w", "--stdin"],
            cwd=str(repo),
            input=data,
            shell=False,
            capture_output=True,
            check=True,
        )
        return proc.stdout.decode("ascii").strip()

    oid_link = _hash_blob(b"target.txt")
    _git(repo, "update-index", "--add", "--cacheinfo", "120000", oid_link, "existing_link")
    _git(repo, "checkout", "--", "existing_link")
    _git(repo, "commit", "-m", "Add tracked symlink")
    sub_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-index", "--add", "--cacheinfo", "160000", sub_sha, "existing_sub")
    (repo / "existing_sub").mkdir(exist_ok=True)
    _git(repo, "commit", "-m", "Add tracked submodule")
    # Also create a second symlink target blob only for patch construction.
    oid_link_new = _hash_blob(b"other.txt")
    return repo, oid_link, oid_link_new, sub_sha


@pytest.mark.parametrize(
    "case_name",
    [
        "create_symlink",
        "delete_symlink",
        "modify_symlink",
        "rename_symlink",
        "typechange_to_symlink",
        "create_submodule",
        "delete_submodule",
        "modify_submodule",
        "typechange_to_submodule",
    ],
)
def test_workspace_apply_rejects_symlink_and_submodule_modes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case_name: str,
) -> None:
    repo, oid_link, oid_link_new, sub_sha = _init_repo_with_symlink_and_submodule(
        tmp_path / f"mode_{case_name}"
    )
    mgr = GitWorktreeManager(repo)
    info = mgr.create("mode-wt")
    wt_path = Path(info.worktree_path)
    base_sha = _git(repo, "rev-parse", "HEAD")
    real_obj_dir = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects"))

    next_sub_sha = "1" * 40
    patches: dict[str, tuple[bytes, str]] = {
        "create_symlink": (
            (
                f"diff --git a/new_link b/new_link\n"
                f"new file mode 120000\n"
                f"index 0000000..{oid_link[:7]}\n"
                f"--- /dev/null\n"
                f"+++ b/new_link\n"
                f"@@ -0,0 +1 @@\n"
                f"+target.txt\n"
                f"\\ No newline at end of file\n"
            ).encode(),
            "120000",
        ),
        "delete_symlink": (
            (
                f"diff --git a/existing_link b/existing_link\n"
                f"deleted file mode 120000\n"
                f"index {oid_link[:7]}..0000000\n"
                f"--- a/existing_link\n"
                f"+++ /dev/null\n"
                f"@@ -1 +0,0 @@\n"
                f"-target.txt\n"
                f"\\ No newline at end of file\n"
            ).encode(),
            "120000",
        ),
        "modify_symlink": (
            (
                f"diff --git a/existing_link b/existing_link\n"
                f"index {oid_link[:7]}..{oid_link_new[:7]} 120000\n"
                f"--- a/existing_link\n"
                f"+++ b/existing_link\n"
                f"@@ -1 +1 @@\n"
                f"-target.txt\n"
                f"\\ No newline at end of file\n"
                f"+other.txt\n"
                f"\\ No newline at end of file\n"
            ).encode(),
            "120000",
        ),
        "rename_symlink": (
            (
                b"diff --git a/existing_link b/renamed_link\n"
                b"similarity index 100%\n"
                b"rename from existing_link\n"
                b"rename to renamed_link\n"
            ),
            "120000",
        ),
        "typechange_to_symlink": (
            (
                "diff --git a/README.md b/README.md\n"
                "deleted file mode 100644\n"
                "index 0000000..0000000\n"
                "--- a/README.md\n"
                "+++ /dev/null\n"
                "@@ -1 +0,0 @@\n"
                "-hello kerno\n"
                f"diff --git a/README.md b/README.md\n"
                f"new file mode 120000\n"
                f"index 0000000..{oid_link[:7]}\n"
                f"--- /dev/null\n"
                f"+++ b/README.md\n"
                f"@@ -0,0 +1 @@\n"
                f"+target.txt\n"
                f"\\ No newline at end of file\n"
            ).encode(),
            "120000",
        ),
        "create_submodule": (
            (
                f"diff --git a/new_sub b/new_sub\n"
                f"new file mode 160000\n"
                f"index 0000000..{sub_sha[:7]}\n"
                f"--- /dev/null\n"
                f"+++ b/new_sub\n"
                f"@@ -0,0 +1 @@\n"
                f"+Subproject commit {sub_sha}\n"
            ).encode(),
            "160000",
        ),
        "delete_submodule": (
            (
                f"diff --git a/existing_sub b/existing_sub\n"
                f"deleted file mode 160000\n"
                f"index {sub_sha[:7]}..0000000\n"
                f"--- a/existing_sub\n"
                f"+++ /dev/null\n"
                f"@@ -1 +0,0 @@\n"
                f"-Subproject commit {sub_sha}\n"
            ).encode(),
            "160000",
        ),
        "modify_submodule": (
            (
                f"diff --git a/existing_sub b/existing_sub\n"
                f"index {sub_sha[:7]}..{next_sub_sha[:7]} 160000\n"
                f"--- a/existing_sub\n"
                f"+++ b/existing_sub\n"
                f"@@ -1 +1 @@\n"
                f"-Subproject commit {sub_sha}\n"
                f"+Subproject commit {next_sub_sha}\n"
            ).encode(),
            "160000",
        ),
        "typechange_to_submodule": (
            (
                "diff --git a/README.md b/README.md\n"
                "deleted file mode 100644\n"
                "index 0000000..0000000\n"
                "--- a/README.md\n"
                "+++ /dev/null\n"
                "@@ -1 +0,0 @@\n"
                "-hello kerno\n"
                f"diff --git a/README.md b/README.md\n"
                f"new file mode 160000\n"
                f"index 0000000..{sub_sha[:7]}\n"
                f"--- /dev/null\n"
                f"+++ b/README.md\n"
                f"@@ -0,0 +1 @@\n"
                f"+Subproject commit {sub_sha}\n"
            ).encode(),
            "160000",
        ),
    }

    patch_bytes, expected_mode = patches[case_name]
    digest = hashlib.sha256(patch_bytes).hexdigest()
    patch_file = tmp_path / f"{case_name}.patch"
    patch_file.write_bytes(patch_bytes)

    main_before = _snapshot_tree(repo)
    wt_before = _snapshot_tree(wt_path)
    objs_before = sorted(
        str(p.relative_to(real_obj_dir)) for p in real_obj_dir.rglob("*") if p.is_file()
    )

    rc = cli_main(
        [
            "--json",
            "workspace",
            "apply",
            "mode-wt",
            "--patch",
            str(patch_file),
            "--expected-sha256",
            digest,
            "--repo",
            str(repo),
        ]
    )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    result = PatchApplyResult.model_validate(payload)
    assert result.checked is False
    assert result.applied is False
    assert result.details is not None
    assert expected_mode in result.details

    assert _snapshot_tree(wt_path) == wt_before
    assert _git(wt_path, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha
    assert _snapshot_tree(repo) == main_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    objs_after = sorted(
        str(p.relative_to(real_obj_dir)) for p in real_obj_dir.rglob("*") if p.is_file()
    )
    assert objs_after == objs_before


def test_workspace_apply_allows_normal_files_mentioning_mode_strings_and_executable(
    tmp_path: Path,
) -> None:
    repo, base_sha = _init_repo(tmp_path / "mode_allow_repo")
    mgr = GitWorktreeManager(repo)
    info = mgr.create("allow-wt")
    wt_path = Path(info.worktree_path)
    main_before = _snapshot_tree(repo)

    patch_bytes = (
        b"diff --git a/README.md b/README.md\n"
        b"--- a/README.md\n"
        b"+++ b/README.md\n"
        b"@@ -1 +1,4 @@\n"
        b" hello kerno\n"
        b"+new file mode 120000\n"
        b"+create mode 160000 fake_sub\n"
        b"+delete mode 120000 fake_link\n"
        b"diff --git a/run.sh b/run.sh\n"
        b"new file mode 100755\n"
        b"index 0000000..9daeafb\n"
        b"--- /dev/null\n"
        b"+++ b/run.sh\n"
        b"@@ -0,0 +1 @@\n"
        b"+test\n"
    )
    digest = hashlib.sha256(patch_bytes).hexdigest()
    patch_file = tmp_path / "allow.patch"
    patch_file.write_bytes(patch_bytes)

    res = mgr.apply("allow-wt", patch_file, expected_sha256=digest)
    assert res.checked is True
    assert res.applied is True
    assert "new file mode 120000" in (wt_path / "README.md").read_text(encoding="utf-8")
    assert "create mode 160000 fake_sub" in (wt_path / "README.md").read_text(encoding="utf-8")
    assert (wt_path / "run.sh").read_text(encoding="utf-8") == "test\n"
    assert _git(wt_path, "rev-parse", "HEAD") == base_sha
    assert _snapshot_tree(repo) == main_before
    assert _git(repo, "status", "--porcelain=v1", "--untracked-files=all") == ""


def test_workspace_apply_temp_index_disables_split_index_without_side_effects(
    tmp_path: Path,
) -> None:
    repo, oid_link, _oid_link_new, sub_sha = _init_repo_with_symlink_and_submodule(
        tmp_path / "split_index_repo"
    )
    _git(repo, "config", "core.splitIndex", "true")
    mgr = GitWorktreeManager(repo)
    info = mgr.create("split-wt")
    wt_path = Path(info.worktree_path)

    main_git_dir = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-dir"))
    wt_git_dir = Path(_git(wt_path, "rev-parse", "--path-format=absolute", "--git-dir"))
    real_obj_dir = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects"))

    def _shared_indexes(git_dir: Path) -> dict[str, bytes]:
        return {
            str(p.relative_to(git_dir)): p.read_bytes()
            for p in sorted(git_dir.rglob("sharedindex.*"))
            if p.is_file()
        }

    main_shared_before = _shared_indexes(main_git_dir)
    wt_shared_before = _shared_indexes(wt_git_dir)
    objs_before = sorted(
        str(p.relative_to(real_obj_dir)) for p in real_obj_dir.rglob("*") if p.is_file()
    )

    # 1. Symlink create patch rejected without creating sharedindex.* or real objects.
    symlink_patch = (
        f"diff --git a/bad_link b/bad_link\n"
        f"new file mode 120000\n"
        f"index 0000000..{oid_link[:7]}\n"
        f"--- /dev/null\n"
        f"+++ b/bad_link\n"
        f"@@ -0,0 +1 @@\n"
        f"+target.txt\n"
        f"\\ No newline at end of file\n"
    ).encode()
    symlink_file = tmp_path / "split_symlink.patch"
    symlink_file.write_bytes(symlink_patch)
    sym_res = mgr.apply(
        "split-wt",
        symlink_file,
        expected_sha256=hashlib.sha256(symlink_patch).hexdigest(),
    )
    assert sym_res.checked is False
    assert sym_res.applied is False
    assert sym_res.details is not None
    assert "120000" in sym_res.details

    # 2. Submodule create patch rejected without creating sharedindex.* or real objects.
    submodule_patch = (
        f"diff --git a/bad_sub b/bad_sub\n"
        f"new file mode 160000\n"
        f"index 0000000..{sub_sha[:7]}\n"
        f"--- /dev/null\n"
        f"+++ b/bad_sub\n"
        f"@@ -0,0 +1 @@\n"
        f"+Subproject commit {sub_sha}\n"
    ).encode()
    submodule_file = tmp_path / "split_submodule.patch"
    submodule_file.write_bytes(submodule_patch)
    sub_res = mgr.apply(
        "split-wt",
        submodule_file,
        expected_sha256=hashlib.sha256(submodule_patch).hexdigest(),
    )
    assert sub_res.checked is False
    assert sub_res.applied is False
    assert sub_res.details is not None
    assert "160000" in sub_res.details

    assert _shared_indexes(main_git_dir) == main_shared_before
    assert _shared_indexes(wt_git_dir) == wt_shared_before
    objs_after_rejected = sorted(
        str(p.relative_to(real_obj_dir)) for p in real_obj_dir.rglob("*") if p.is_file()
    )
    assert objs_after_rejected == objs_before

    # 3. Normal file patch still applies cleanly without creating sharedindex.* files.
    ok_patch = (
        b"diff --git a/README.md b/README.md\n"
        b"--- a/README.md\n"
        b"+++ b/README.md\n"
        b"@@ -1 +1,2 @@\n"
        b" hello kerno\n"
        b"+split index ok\n"
    )
    ok_file = tmp_path / "split_ok.patch"
    ok_file.write_bytes(ok_patch)
    ok_res = mgr.apply(
        "split-wt",
        ok_file,
        expected_sha256=hashlib.sha256(ok_patch).hexdigest(),
    )
    assert ok_res.checked is True
    assert ok_res.applied is True
    assert (wt_path / "README.md").read_text(encoding="utf-8") == "hello kerno\nsplit index ok\n"

    # Repo config remains untouched and no sharedindex.* files were created or altered.
    assert _git(repo, "config", "--get", "core.splitIndex") == "true"
    assert _shared_indexes(main_git_dir) == main_shared_before
    assert _shared_indexes(wt_git_dir) == wt_shared_before
