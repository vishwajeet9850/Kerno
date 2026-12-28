# Kerno

**A deterministic foundation for controlled, multi-model AI software engineering.**

Kerno coordinates software engineering work through explicit workflow states, validated data, bounded retries, and an append-only event history. Its aim is to make AI-assisted development observable and reviewable, with clear boundaries around provider access and execution.

The repository is actively building that foundation. It currently includes the deterministic orchestration and persistence core, an offline mock provider, official Gemini, OpenAI, and Anthropic API adapters, and a single-step planning CLI. **The autonomous coding loop and unrestricted multi-step execution are not implemented.**

## What Kerno does today

- Models tasks and agent/provider payloads with strict Pydantic v2 schemas.
- Enforces workflow transitions, approval states, terminal-state rules, and retry limits in a deterministic state machine.
- Stores task events in an append-only SQLite log and recovers task state after restart.
- Supports an offline `MockProvider` and official Gemini, OpenAI, and Anthropic REST adapters using API-key header authentication behind a shared abortable HTTPS transport.
- Validates provider responses and blocks redirects that could send API keys to another origin.
- Supports cancellable TCP/TLS setup and in-flight HTTP requests, with cancellation recorded through the orchestration workflow.
- Provides a CLI for task management, provider checks, single-step planning with human approval, single-step proposal-only Developer and Reviewer requests, the offline mock workflow, and isolated Git worktree/patch/verification operations (`create`, `status`, `apply-check`, `apply`, `verify`, `remove`, plus `task verify` in M2 Slice 5).

## Project status

**Milestone 1-A and 1-B are in progress.** The Gemini, OpenAI, and Anthropic adapters, provider foundation, and single-step Architect/Developer/Reviewer CLIs are implemented with offline regression coverage. Live Architect, Developer, and Reviewer calls succeeded with `gemini-3.5-flash-lite` (using `responseJsonSchema` structured output); live OpenAI and Anthropic API checks have not yet been run. Cloud IAM/ADC wiring, model routing, streaming, and database migration/lease work remain open.

Kerno does not yet execute arbitrary user prompts as an autonomous coding loop. Full prompt-injection defenses, payload-size limits, and runtime guardrails are part of Milestone 1-B. Milestone 2 includes isolated Git worktrees, SHA-256-verified patch operations, and the hardened non-root Docker verification sandbox (`kerno workspace verify`, M2 Slice 4). M2 Slice 5 (`kerno workspace verify --check/--fail-fast` and `kerno task verify` for fixed `pytest`, `Ruff check`, and `Ruff format --check` checks with immutable `VERIFICATION_RECORDED` events) is in progress; type checks (`mypy`/`pyright`), `Bandit`, and `Gitleaks` remain deferred. See the [roadmap](docs/ROADMAP.md) for the full plan and completion state.

## Quickstart

Requires Python 3.12 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

On Windows, run the virtual environment executables directly if PowerShell blocks activation scripts. On Linux or macOS, use `.venv/bin/` executables.

Run the single-step planning workflow with the offline mock provider:

For the commands below, copy the returned task ID into a PowerShell variable such as $taskId = "task_...", then use $taskId in place of <task_id>. Do not type the angle-bracket placeholder literally; PowerShell treats < as an operator.

1. Create a task:

```powershell
.\.venv\Scripts\kerno.exe --db .kerno/demo.db task create --title "Foundation check" --description "Verify the deterministic planning workflow"
```

2. Submit a single planning step using the task ID printed by `task create`:

```powershell
.\.venv\Scripts\kerno.exe --db .kerno/demo.db task plan <task_id> --provider mock
```

The validated plan is persisted and pauses in `AWAITING_APPROVAL` for human review.

3. Inspect the task state and event history:

```powershell
.\.venv\Scripts\kerno.exe --db .kerno/demo.db task show <task_id>
.\.venv\Scripts\kerno.exe --db .kerno/demo.db task history <task_id>
```

4. Approve the plan to advance to `IMPLEMENTING`, or reject it to revise or cancel:

```powershell
.\.venv\Scripts\kerno.exe --db .kerno/demo.db task approve <task_id>
# Or return to PLANNING for another planning step:
.\.venv\Scripts\kerno.exe --db .kerno/demo.db task reject <task_id> --return-to-planning
# Or cancel the task:
.\.venv\Scripts\kerno.exe --db .kerno/demo.db task reject <task_id>
```

5. After approving the plan into `IMPLEMENTING`, submit one proposal-only Developer step using the approved Architect plan as untrusted context:

```powershell
.\.venv\Scripts\kerno.exe --db .kerno/demo.db task develop <task_id> --provider mock
```

This step has no shell, filesystem, repository, or tool access. It persists and displays the validated proposal while keeping the task in `IMPLEMENTING` without applying code changes or auto-advancing state.

6. Optionally run one proposal-only Reviewer step against the approved plan and successful Developer proposal:

```powershell
.\.venv\Scripts\kerno.exe --db .kerno/demo.db task review <task_id> --provider mock
```

This step has no shell, filesystem, repository, or tool access. It does not run tests or claim code was applied or verified, and it keeps the task in `REVIEWING` without auto-advancing state.

You can also run the full offline mock lifecycle on a task with `task run-mock <task_id>` or list tasks with `task list`. Passing a live provider (`gemini`, `openai`, or `anthropic`) to `--provider` requires that provider's configured official API credentials. See [provider integration guidance](docs/PROVIDER_INTEGRATIONS.md) before enabling live connectivity.

### Isolated worktree and patch workflow

When the target repository has a clean working tree and ignores `.kerno/` in `.gitignore`, you can manage a dedicated task worktree under `.kerno/worktrees/<task_id>` on branch `kerno/<task_id>`:

```powershell
# 1. Create an isolated worktree (refuses dirty repos or unignored .kerno/ paths)
.\.venv\Scripts\kerno.exe workspace create <task_id> --repo .

# 2. Inspect worktree status (read-only)
.\.venv\Scripts\kerno.exe workspace status <task_id> --repo .

# 3. Validate a local patch without applying it (returns patch_sha256)
.\.venv\Scripts\kerno.exe workspace apply-check <task_id> --patch path/to/change.patch --repo .

# 4. Explicitly apply the exact SHA-256-verified patch inside the task worktree
.\.venv\Scripts\kerno.exe workspace apply <task_id> --patch path/to/change.patch --expected-sha256 <sha256> --repo .

# 5. Run fixed pytest inside an already-built local Docker image (read-only worktree mount, no network)
.\.venv\Scripts\kerno.exe workspace verify <task_id> --image <local-image> --repo .

# 5b. Optionally select fixed allowlisted checks and fail-fast mode (M2 Slice 5; DB-free)
.\.venv\Scripts\kerno.exe workspace verify <task_id> --image <local-image> --repo . --check pytest --check ruff_check --check ruff_format_check --fail-fast

# 5c. DB-backed verification persisting immutable VERIFICATION_RECORDED event (requires VERIFYING state; no auto-transition)
.\.venv\Scripts\kerno.exe --db .kerno/demo.db task verify <task_id> --image <local-image> --repo .

# 6. Safely remove a clean managed worktree (never force-removes or deletes ignored files)
.\.venv\Scripts\kerno.exe workspace remove <task_id> --repo .
```

`workspace apply-check` and `workspace apply` read the patch file as data (rejecting symlinks, non-regular files, and patches larger than `1_048_576` bytes), pipe bytes over `stdin` with `shell=False`, never pass `--unsafe-paths`, and never run tests, commit, merge, or push. `workspace apply` requires a clean worktree, a matching 64-character hex SHA-256 digest, a passing `git apply --check`, and rejects patches that create, modify, rename, type-change, or delete Git symlinks (`120000`) or submodules (`160000`) using an isolated temporary Git index. `workspace verify` never pulls images automatically, runs as an explicit non-root numeric `UID:GID` (default `65534:65534`), mounts only the task worktree read-only, keeps a bounded writable `/tmp` (`mode=1777`), disables networking, drops capabilities, enforces CPU/memory/PID/tmpfs/time limits, passes no host API keys, overrides image `ENTRYPOINT` with `--entrypoint=python`, and returns bounded redacted output for `python -m pytest -p no:cacheprovider`. Passing repeatable `--check` (`pytest`, `ruff_check`, `ruff_format_check`) and/or `--fail-fast` runs the fixed allowlisted suite (`ruff` uses `--no-cache`). `task verify` requires the task to be in `VERIFYING` before launching Docker, runs the suite outside any SQLite lock, and appends an immutable, CAS-checked `VERIFICATION_RECORDED` event without auto-transitioning workflow state. Type checks (`mypy`/`pyright`), `Bandit`, and `Gitleaks` are deferred and not yet implemented.

## Verification

Run the repository checks from the project virtual environment:

```powershell
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
.\.venv\Scripts\pytest.exe
.\.venv\Scripts\python.exe scripts/verify_foundation.py
```

## Documentation

- [Product brief](docs/PRODUCT_BRIEF.md) | [Architecture](docs/ARCHITECTURE.md) | [Requirements](docs/REQUIREMENTS.md)
- [Roadmap](docs/ROADMAP.md) | [Security model](docs/SECURITY.md) | [Provider integrations](docs/PROVIDER_INTEGRATIONS.md)
- [Architecture decision records](docs/adr/README.md) | [Contributing guide](CONTRIBUTING.md) | [Agent guidelines](AGENTS.md)

This repository currently has no license. Public availability does not grant reuse rights; a license may be added later.
