# ADR-0012: Sandboxed Docker Verification (`kerno workspace verify`, Milestone 2, Slice 4)

- **Status:** Accepted
- **Date:** 2026-12-25
- **Deciders:** Kerno Engineering

## Context

After creating an isolated task worktree (ADR-0007), validating a patch (ADR-0008), and explicitly applying a SHA-256-verified patch (ADR-0009, ADR-0011), Kerno needs a deterministic way to run the project's test suite against the task worktree without executing untrusted test code directly on the host machine.

## Decision

1. **Standalone verifier module:** Implement `DockerVerifier` in `src/kerno/verify.py` (with `WorkspaceVerifyConfig`, `WorkspaceVerifyResult`, and `MAX_VERIFY_OUTPUT_BYTES = 65_536`). Reuse `GitWorktreeManager.require_registered_worktree()` (allows dirty worktrees containing applied patches; rejects invalid task IDs, missing/unregistered/symlinked worktrees, and the main checkout).
2. **CLI contract:** Add `kerno workspace verify <task_id> --image <image> [--repo PATH] [--timeout SECONDS] [--cpus N] [--memory LIMIT] [--pids-limit N] [--tmpfs-mb N] [--user UID:GID]`. Emit `WorkspaceVerifyResult` (including the executed numeric `user`) and exit `0` only when the container exits `0` without timing out; exit `1` on test failure, timeout, or precondition/availability error.
3. **Explicit pre-built image (no auto-pull):**
   - Require `--image` explicitly; validate syntax (`^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$`, no leading `-`, no whitespace or shell metacharacters).
   - Verify local availability with `docker image inspect -- <image>` before launching a container, and always pass `--pull=never` to `docker run`.
   - If Docker or the image is unavailable, fail clearly with `WorkspaceError` without altering the worktree.
4. **Hardened container boundary:**
   - Mount **only** the resolved task worktree read-only (`--mount type=bind,source=<resolved_wt>,target=/workspace,readonly`), rejecting source paths containing commas, CR, LF, or NUL to avoid `--mount` CSV injection. Do not mount the main repository or host `.git` directory.
   - Disable networking (`--network=none`).
   - Run as an explicit non-root numeric user (`--user=<uid>:<gid>`, default `65534:65534`), rejecting usernames as well as UID or GID `0` to prevent root execution inside the container.
   - Read-only container root (`--read-only`) with bounded writable temporary space (`--tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777,size=<N>m`, default `64m`) so `/tmp` stays writable by the non-root user for `pytest`.
   - Drop all capabilities (`--cap-drop=ALL`) and disallow privilege escalation (`--security-opt=no-new-privileges`).
   - Enforce resource limits: `--cpus` (default `1.0`, range `(0, 16]`), `--memory` and matching `--memory-swap` (default `512m`, range `64m`–`16g`), `--pids-limit` (default `128`, range `16`–`4096`), and wall-clock timeout (default `120s`, range `(0, 600]`).
   - Clean up containers with `--rm`, and on timeout kill the local `docker` client and issue a best-effort `docker rm -f -- <container_name>`.
5. **Strict environment and command boundaries:**
   - Invoke `docker` exclusively with explicit argument lists and `shell=False`.
   - Override the image's configured `ENTRYPOINT` by passing `--entrypoint=python` before the image reference, and execute only the fixed arguments `-m pytest -p no:cacheprovider` (effective command `python -m pytest -p no:cacheprovider`). Never accept command strings or arguments from an LLM or caller.
   - Pass an explicit minimal host environment allowlist (`PATH`, OS basics, Docker connection vars only) to the `docker` subprocess — never provider API keys (`OPENAI_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_APPLICATION_CREDENTIALS`), `KERNO_*`, or unrelated host environment variables.
   - Inside the container, pass only `PYTHONDONTWRITEBYTECODE=1`, `TMPDIR=/tmp`, and `HOME=/tmp`.
6. **Bounded, redacted output:**
   - Capture `stdout` and `stderr` via streaming readers capped at `MAX_VERIFY_OUTPUT_BYTES = 65_536` bytes per stream while draining excess output to prevent pipe deadlocks.
   - Record truncation flags (`stdout_truncated`, `stderr_truncated`), decode with `errors="replace"`, and redact output with `redact_text()`.
7. **Explicitly out of scope for Slice 4:** Automatic image building or pulling, host-side test execution, tests that require access to the main repo's `.git` metadata, LLM-chosen commands/flags, SQLite event correlation, merging, and pushing.

## Consequences

- **Positive:** Tests execute inside a heavily constrained, offline, read-only-root container against only the targeted task worktree, with no host secret leakage and bounded output/time/resource usage.
- **Limitation:** Because the host `.git` directory is not mounted and the worktree is mounted read-only, tests that require mutating repository files outside `/tmp` or running `git` commands against the linked worktree's `.git` file will not work in this slice. Docker daemon access itself remains a host trust boundary.
