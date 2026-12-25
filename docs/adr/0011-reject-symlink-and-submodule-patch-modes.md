# ADR-0011: Reject Symlink (`120000`) and Submodule (`160000`) Patch Modes

- **Status:** Accepted
- **Date:** 2026-12-23
- **Deciders:** Kerno Engineering

## Context

`kerno workspace apply` (ADR-0009) binds patch bytes to an expected SHA-256 digest and runs `git apply --check -` and `git apply -` without `--unsafe-paths`. While Git rejects path traversal, absolute paths, and `.git` targets, it still allows patches that create, modify, rename, type-change, or delete Git symlinks (`120000`) or submodule/gitlink entries (`160000`). Both entry types can escape or alter the workspace isolation boundary.

## Decision

Before running `git apply -`, `GitWorktreeManager.apply()` inspects the exact verified in-memory patch bytes using Git's own patch parser against an isolated temporary index and temporary object directory:

1. Resolve the repository's object directory via `git rev-parse --path-format=absolute --git-path objects`.
2. Inside a `TemporaryDirectory`, set `GIT_INDEX_FILE` to a scratch index, `GIT_OBJECT_DIRECTORY` to a scratch objects directory, and `GIT_ALTERNATE_OBJECT_DIRECTORIES` to the repository's object directory (preserving any existing alternates).
3. Run `git -c core.splitIndex=false read-tree HEAD`, then `git -c core.splitIndex=false apply --cached -` with the exact verified `patch_data` bytes on `stdin`, then `git -c core.splitIndex=false diff-index --cached --raw -z --no-renames HEAD`. Passing `-c core.splitIndex=false` per invocation prevents repositories with `core.splitIndex=true` from writing `sharedindex.*` files into the real Git directory without changing repository config.
4. Parse the NUL-delimited raw diff records strictly (failing closed on malformed or unexpected output) and reject the patch with `checked=False`, `applied=False` if any entry's `old_mode` or `new_mode` is `120000` (symlink) or `160000` (submodule).
5. Redact any Git stderr/stdout and offending path descriptions with `redact_text()`.

## Why Not a Regex on Patch Text

- A naïve regex on raw patch text produces false positives when normal source files contain literal lines such as `new file mode 120000` or `create mode 160000`.
- Checking only `git apply --summary` misses mode-less modifications to existing `120000` symlinks or `160000` submodules and omits the source path on 100% symlink renames.
- Using an isolated temporary index + object store delegates parsing entirely to Git, catches create/delete/modify/rename/typechange uniformly, and leaves the worktree, real index, and real `.git/objects` untouched.

## Consequences

- **Positive:** Symlink (`120000`) and submodule (`160000`) patch mutations are rejected deterministically before any worktree modification, while normal files (including executable `100755` files and files mentioning mode strings in their content) continue to apply cleanly.
- **Limitation:** Does not replace semantic review, `.gitmodules` policy checks, or sandboxed verification. Docker, test execution, agent command access, merge, and push remain out of scope.
