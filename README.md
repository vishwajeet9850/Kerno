# AUTOFOUNDRY

> **Autonomous, Multi-Model AI Software Engineering Platform — Foundation Sprint (Milestone 0)**

AUTOFOUNDRY is an open-source, deterministic orchestration platform where specialized AI roles collaborate under strict control-plane governance to plan, implement, independently review, and empirically verify software changes.

---

## Project Status: Milestone 0 (Engineering Foundation)

**Implemented & Verified in Milestone 0:**
- Installable Python 3.12+ package (`autofoundry`) with `autofoundry` CLI entry point.
- Strict **Pydantic v2** schemas for tasks, workflow states, events, agent results, and provider payloads.
- **Deterministic workflow state machine** (`autofoundry.state_machine`) enforcing allowed transitions, terminal immutability, human approval states (`AWAITING_APPROVAL`), and hard retry ceilings.
- **Append-only SQLite event log + projection** (`autofoundry.storage.SQLiteTaskEventStore`) with WAL mode and full state recovery across process restarts.
- **Vendor-neutral `ProviderAdapter` interface** (`autofoundry.providers.base`) and offline **`MockProvider`** (`autofoundry.providers.mock`) requiring zero API credits or network access.
- Comprehensive architectural, competitive, security, provider-compliance, and ADR documentation in [`docs/`](./docs/).

**Planned for Subsequent Milestones (Not Yet Implemented):**
- Live official OpenAI, Google Gemini/Vertex, and Anthropic Claude provider adapters (Milestone 1).
- Git worktree isolation, Docker sandboxing, and deterministic automated verification engine (Milestone 2).
- FastAPI control-plane server, persistent cross-task project memory, PostgreSQL backend adapter, and React + TypeScript + Vite console (Milestone 3).

---

## Quickstart (Offline Foundation)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

> **Windows Note:** PowerShell `ExecutionPolicy` blocks `.\.venv\Scripts\Activate.ps1` on many systems. Running executables directly via `.\.venv\Scripts\python.exe`, `.\.venv\Scripts\autofoundry.exe`, `.\.venv\Scripts\ruff.exe`, and `.\.venv\Scripts\pytest.exe` works without altering execution policy. (If script execution is permitted, you may activate via `.\.venv\Scripts\Activate.ps1`, or on Linux/macOS via `source .venv/bin/activate`.)

Verify the foundation using the CLI or smoke script:

```powershell
.\.venv\Scripts\autofoundry.exe --db .autofoundry/demo.db task create --title "Initial foundation check" --description "Verify deterministic workflow"
.\.venv\Scripts\autofoundry.exe --db .autofoundry/demo.db task list
.\.venv\Scripts\autofoundry.exe --db .autofoundry/demo.db task show <task_id>
.\.venv\Scripts\autofoundry.exe --db .autofoundry/demo.db task run-mock <task_id>
.\.venv\Scripts\autofoundry.exe --db .autofoundry/demo.db task history <task_id>
```

Run automated checks:

```powershell
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
.\.venv\Scripts\pytest.exe
.\.venv\Scripts\python.exe scripts/verify_foundation.py
```

---

## Documentation Map

- [Product Brief](./docs/PRODUCT_BRIEF.md)
- [Technical Requirements](./docs/REQUIREMENTS.md)
- [Competitive & Ecosystem Analysis](./docs/COMPETITIVE_ANALYSIS.md)
- [System Architecture](./docs/ARCHITECTURE.md)
- [Provider Integration Feasibility & Compliance Matrix](./docs/PROVIDER_INTEGRATIONS.md)
- [Security Architecture & Threat Model](./docs/SECURITY.md)
- [Engineering Quality Standards](./docs/QUALITY_STANDARDS.md)
- [Engineering Roadmap](./docs/ROADMAP.md)
- [Architecture Decision Records (ADRs)](./docs/adr/README.md)
- [Agent Guidelines](./AGENTS.md) · [Contributing Guide](./CONTRIBUTING.md)
