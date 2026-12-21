# Kerno

**A deterministic foundation for controlled, multi-model AI software engineering.**

Kerno coordinates software engineering work through explicit workflow states, validated data, bounded retries, and an append-only event history. Its aim is to make AI-assisted development observable and reviewable, with clear boundaries around provider access and execution.

The repository is actively building that foundation. It currently includes the deterministic orchestration and persistence core, an offline mock provider, and an official Gemini API adapter. **The autonomous coding loop and unrestricted prompt execution are not implemented.** The Python distribution and import package are still named `autofoundry` while the project is branded Kerno.

## What Kerno does today

- Models tasks and agent/provider payloads with strict Pydantic v2 schemas.
- Enforces workflow transitions, approval states, terminal-state rules, and retry limits in a deterministic state machine.
- Stores task events in an append-only SQLite log and recovers task state after restart.
- Supports an offline `MockProvider` and an official Gemini REST adapter using API-key header authentication.
- Validates provider responses and blocks redirects that could send the Gemini API key to another origin.
- Supports cancellable Gemini TCP/TLS setup and in-flight HTTP requests, with cancellation recorded through the orchestration workflow.
- Provides a CLI for task management, provider checks, and the offline mock workflow.

## Project status

**Milestone 1-A is in progress.** The Gemini adapter and provider foundation are implemented, with offline regression coverage. A live Gemini API check has not been run. Other provider adapters, model routing, streaming, and database migration/lease work remain open.

Kerno does not yet execute arbitrary user prompts as an autonomous coding loop. Prompt-injection defenses and runtime guardrails are part of Milestone 1-B; isolated workspaces and sandboxed code execution are planned for Milestone 2. See the [roadmap](docs/ROADMAP.md) for the full plan and completion state.

## Quickstart

Requires Python 3.12 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

On Windows, run the virtual environment executables directly if PowerShell blocks activation scripts. On Linux or macOS, use `.venv/bin/` executables.

Create and run a task with the offline mock provider:

```powershell
.\.venv\Scripts\autofoundry.exe --db .autofoundry/demo.db task create --title "Foundation check" --description "Verify the deterministic workflow"
.\.venv\Scripts\autofoundry.exe --db .autofoundry/demo.db task list
```

Then use the task ID printed by `task create`:

```powershell
.\.venv\Scripts\autofoundry.exe --db .autofoundry/demo.db task show <task_id>
.\.venv\Scripts\autofoundry.exe --db .autofoundry/demo.db task run-mock <task_id>
.\.venv\Scripts\autofoundry.exe --db .autofoundry/demo.db task history <task_id>
```

The Gemini adapter uses an official API key supplied through the project's provider configuration. See [provider integration guidance](docs/PROVIDER_INTEGRATIONS.md) before enabling live connectivity.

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
