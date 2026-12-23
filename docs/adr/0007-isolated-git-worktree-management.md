# ADR-0007: Isolated Per-Task Git Worktree Management (Milestone 2, Slice 1)

- **Status:** Accepted
- **Date:** 2026-12-23
- **Deciders:** Kerno Engineering

## Context

Before any agent-proposed change can be applied or verified, Kerno needs a deterministic filesystem isolation boundary that never touches the user's main working tree. Milestone 2, Slice 1 introduces the first subprocess interaction with `git`, crossing the boundary from pure control-plane orchestration into local repository lifecycle management.

## Decision

1. **Standalone module:** Implement `GitWorktreeManager` in `src/autofoundry/workspace.py` with no imports from `providers`, `orchestrator`, or `storage`. CLI commands (`autofoundry workspace create|status|remove <task_id> [--repo PATH]`) invoke `GitWorktreeManager` directly without opening or mutating the SQLite database.
2. **Strict managed location and branch convention:**
   - Worktrees live solely under `<repo_root>/.autofoundry/worktrees/<task_id>`.
   - Branches use the dedicated prefix `af/<task_id>`.
   - Creation ownership metadata (`task_id`, `branch`, `base_commit_sha`, `branch_created`, `created_at`) is stored outside the worktree at `<repo_root>/.autofoundry/worktree-meta/<task_id>.json` so metadata never dirties `git status`.
3. **Hardened validation and subprocess execution:**
   - Task IDs must match `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$` and must not be Windows reserved device names; separators, dots, traversal, leading hyphens, `.git`, and `.env` targets are rejected.
   - Every path segment under the repo root is checked with `Path.is_symlink()` and resolved containment (`is_relative_to`) before creating, inspecting, or removing a worktree.
   - `git` is invoked exclusively with explicit argument lists, `--` separators, and `shell=False`. No LLM-supplied commands or arguments are ever passed to subprocesses.
4. **Non-destructive safety guarantees:**
   - `create` refuses dirty source repositories (`git status --porcelain=v1 --untracked-files=all`), unignored managed worktree/metadata paths (`git check-ignore`), existing worktree paths, existing metadata files (written exclusively with `"x"` mode), existing branches, and linked (non-main) worktrees.
   - `remove` refuses missing, unregistered, symlinked, main, dirty, or ignored-content worktrees (`git status --porcelain=v1 --untracked-files=all --ignored=matching`); never uses `--force` or `git branch -D`; and deletes `af/<task_id>` only via safe `git branch -d` when metadata confirms Kerno created it.
5. **Explicitly out of scope for Slice 1:** Patch application, patch dry-run, Docker sandboxing, verification execution, agent shell/tool access, automatic merge, and push.

## Consequences

- **Positive:** Clean, offline-testable isolation boundary that protects the user's main worktree, pre-existing branches, pre-existing metadata, and ignored files (such as `.env`).
- **Limitation:** Because `worktree-meta` is a local JSON file rather than a SQLite `TaskEvent`, worktree lifecycle events are not yet correlated in `task_events` (deferred to the slice that connects approved patches to task state).
- **Precondition:** Target repositories must ignore `.autofoundry/` (both worktree and metadata paths) in Git before creating a task worktree.
