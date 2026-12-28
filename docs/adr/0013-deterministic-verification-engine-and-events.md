# ADR-0013: Deterministic Verification Engine & Immutable `VERIFICATION_RECORDED` Events (Milestone 2, Slice 5)

- **Status:** Accepted
- **Date:** 2026-12-25
- **Milestone:** Milestone 2, Slice 5 (VerificationEngine)

## Context

Milestone 2 Slice 4 (`ADR-0012`) added `kerno workspace verify` to execute a single fixed `python -m pytest -p no:cacheprovider` command inside a hardened, non-root, offline Docker container with a read-only worktree mount and bounded redacted output. However, it lacked:

1. Multi-check deterministic verification covering code quality and formatting (`ruff check` and `ruff format --check`) alongside `pytest`.
2. Immutable, task-correlated persistence of verification evidence inside SQLite `task_events` without coupling `models.py` or `orchestrator.py` to Docker or subprocess execution.
3. Strict reconciliation of persisted verification events in `Orchestrator.check_task_integrity()`.

## Decision

1. **Inward-Only Boundary Separation:**
   - `src/kerno/models.py` defines pure Pydantic v2 schemas (`frozen=True, extra="forbid"`): `EventType.VERIFICATION_RECORDED` (`"verification.recorded"`), `VerificationCheck(StrEnum)` (`pytest`, `ruff_check`, `ruff_format_check`), `VerificationCheckEvidence` (bounded redacted excerpts; no `container_name` or host paths), `VerificationResultPayload`, byte-size constants, and `validate_verification_payload_limits()`. Zero Docker, workspace, or subprocess imports enter `models.py` or `orchestrator.py`.
   - `src/kerno/verify.py` imports `VerificationCheck` from `kerno.models`, defines the immutable `MappingProxyType` registry of fixed check arguments, keeps Slice 4 `WorkspaceVerifyConfig` / `WorkspaceVerifyResult` / `DockerVerifier.verify()` backward-compatible, and adds `VerificationSuiteConfig`, `VerificationCheckResult`, `VerificationSuiteResult`, `DockerVerifier.verify_suite()`, and `to_event_payload()` (UTF-8-safe byte trimming without splitting multibyte code points).
   - `src/kerno/cli.py` coordinates `kerno task verify` by snapshotting the task, verifying `WorkflowState.VERIFYING` *before* launching Docker, executing `DockerVerifier.verify_suite()` outside any SQLite lock, converting the result with `to_event_payload()`, and persisting it via `Orchestrator.record_verification_result()`.

2. **Fixed Allowlisted Checks & Hardened Execution:**
   - Only three fixed checks are permitted, all executed via `--entrypoint=python` to override any hostile image default `ENTRYPOINT`:
     - `pytest`: `("-m", "pytest", "-p", "no:cacheprovider")`
     - `ruff_check`: `("-m", "ruff", "check", "--no-cache", ".")`
     - `ruff_format_check`: `("-m", "ruff", "format", "--check", "--no-cache", ".")`
   - Every check runs sequentially in its own isolated container with `--rm`, `--pull=never`, `--network=none`, `--read-only`, `--user=65534:65534` (root rejected), bounded writable `/tmp` (`mode=1777`), `--cap-drop=ALL`, `--security-opt=no-new-privileges`, CPU/memory/PID/tmpfs/timeout limits, read-only worktree bind mount, minimal host env allowlist, and `shell=False`.
   - Container cleanup (`docker rm -f`) runs inside `try ... finally` on timeouts and `BaseException` (e.g., `KeyboardInterrupt`), re-raising interruptions unmodified.
   - Default mode runs all selected checks (`fail_fast=False`). When `fail_fast=True` stops execution after a failure or timeout, remaining checks are explicitly recorded with `status="skipped"`, `container_name=None`, `exit_code=None`, `passed=False`, and `timed_out=False`.

3. **Immutable Non-Transitioning Evidence Events & Schema Stability:**
   - `Orchestrator.record_verification_result()` requires `expected_state == WorkflowState.VERIFYING`, re-validates payload schema and byte bounds (`MAX_VERIFICATION_PAYLOAD_BYTES = 32_768`, `MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES = 4_096` per stream per check), redacts values, and appends `VERIFICATION_RECORDED` with `from_state == to_state == VERIFYING` and `actor = "verifier:docker"` via `append_event_if_task_matches()`.
   - No unchained fallback is permitted on race: concurrent state or `retry_count` changes during Docker execution raise `ConcurrentModificationError`.
   - `VERIFICATION_RECORDED` never auto-transitions workflow state, never mutates `retry_count`, and cannot be spoofed through `kerno task record-event` (which remains restricted to `AgentResult`).
   - SQLite schema remains at version `1`; `storage/base.py` and `storage/sqlite.py` require no changes. Existing append-only triggers continue blocking `UPDATE`/`DELETE`.

4. **Integrity Reconciliation:**
   - `VERIFICATION_RECORDED` stays out of `transition_types` in `check_task_integrity()`.
   - `check_task_integrity()` additionally verifies `from_state == to_state == VERIFYING`, `actor == "verifier:docker"`, and valid `VerificationResultPayload` within byte bounds, emitting `IntegrityIssue(code="verification_payload_invalid", field="payload", ...)` on corruption.

5. **CLI Surface:**
   - `kerno workspace verify` remains DB-free and backward-compatible when `--check` and `--fail-fast` are omitted; passing repeatable `--check` and/or `--fail-fast` runs `DockerVerifier.verify_suite()`.
   - `kerno task verify <task_id> --image <image> [...]` provides the DB-backed verification flow persisting `VERIFICATION_RECORDED` without auto-transitioning state.

## Consequences

- **Positive:** Consistent offline and sandboxed verification across `pytest`, `ruff check`, and `ruff format --check`; bounded, redacted, immutable audit evidence in SQLite; zero schema migration; clean inward-only package boundaries; preserved human control and retry ceilings.
- **Negative / Trade-offs:** Sequential per-check containers incur modest startup overhead compared to one shared container; older binaries without `EventType.VERIFICATION_RECORDED` will reject DBs containing those events in `_row_to_event()`.

## Alternatives Rejected

- **Accepting arbitrary commands or CLI flags from callers/LLMs:** Rejected because it violates the deterministic sandbox security boundary.
- **Auto-transitioning `VERIFYING -> COMPLETED / IMPLEMENTING / FAILED`:** Rejected for Slice 5 to preserve explicit human/orchestrator control and keep verification strictly observational.
- **Coupling `orchestrator.py` or `models.py` to `verify.py` / Docker:** Rejected because it violates inward-only dependency rules in `AGENTS.md`.
- **Storing full 64 KiB × 2 × N raw stdout/stderr logs in SQLite:** Rejected to prevent DB bloat; events store UTF-8-safe 4 KiB excerpts with explicit truncation flags while runtime results keep bounded 64 KiB streams.

## Deferred / Out of Scope

- Type checks (`mypy`/`pyright`), `Bandit`, and `Gitleaks` scans remain deferred and unimplemented.
- Cryptographic event hash-chaining (`prev_event_hash` / `AUD-012`) remains deferred.
- Auto-transitions, retry loops, stagnation detection, `git merge`/`git push`, and SQLite schema migrations (`v1 -> v2+`) are out of scope for Slice 5.
