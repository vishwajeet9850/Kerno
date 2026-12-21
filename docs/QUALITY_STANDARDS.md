# AUTOFOUNDRY — Engineering Quality Standards

---

## 1. Core Engineering Tenets

1. **Evidence Over Claims:** Never report a test suite, linter, or behavior as working without executing it after the final edit and verifying observed output.
2. **Small, Single-Purpose Modules:** Keep functions concise, shallowly nested, and focused; prefer explicit protocols and dataclasses/Pydantic models over implicit dictionary passing.
3. **Deterministic Core:** Avoid non-deterministic behavior, hidden global mutable state, or wall-clock assumptions in business logic (inject clocks/IDs or use UTC-aware timestamps cleanly).
4. **No Silent Failures:** Never swallow exceptions broadly (`except Exception: pass`) or silently skip failing checks. Raise typed domain errors with actionable context.
5. **Cross-Platform Discipline:** Core Python code must run cleanly on Windows, Linux, and macOS using `pathlib.Path`, `subprocess.run(..., shell=False)`, and UTF-8 explicit encoding.

---

## 2. Python Coding Standards

- **Runtime:** Python `>=3.12`.
- **Typing:** Full type annotations on all public functions, methods, classes, and module constants; use `from __future__ import annotations` where appropriate, `StrEnum`, and `Protocol`.
- **Formatting & Linting (`ruff`):**
  - Line length: `100` characters.
  - Double quotes, 4-space indentation.
  - Enabled rule families: `E`, `F`, `I` (isort), `UP` (pyupgrade), `B` (flake8-bugbear), `S` (flake8-bandit security checks in source), `SIM` (simplify), `RUF`.
  - Per-file ignores matching `pyproject.toml`: `S101` (`assert`) and `S603` (`subprocess.run`) in `tests/**/*.py`, and `S101` in `scripts/**/*.py`.
- **Data Models:** Use **Pydantic v2** (`BaseModel`, `ConfigDict(frozen=True, extra="forbid")` where immutable contracts are needed) at trust boundaries.

---

## 3. Testing Pyramid & Verification Rules

| Suite | Directory | Purpose | Offline Requirement |
| --- | --- | --- | --- |
| **Unit Tests** | `tests/unit/` | Fast isolated tests of state machine transitions, retry caps, Pydantic validation, `MockProvider`, and SQLite repository semantics. | 100% offline, deterministic, `< 5s`. |
| **Integration Tests** | `tests/integration/` | Multi-component workflows: orchestrator + SQLite WAL persistence + process-restart state recovery + CLI invocation. | 100% offline using `MockProvider` and temp directories. |
| **Acceptance Tests** | `tests/acceptance/` | End-to-end milestone verification scenarios (M1+ multi-agent pipelines, M2+ sandbox verification, M3+ Playwright UI flows). | Isolated test fixtures / optional gated live runs. |

### Mandatory Pre-Handoff Verification Commands
Every PR or milestone handoff must execute and report actual output from:
1. `ruff check .`
2. `ruff format --check .`
3. `pytest` (all unit & integration tests passing with zero skipped regressions)
4. Foundation smoke verification (`python scripts/verify_foundation.py` or `autofoundry` CLI verification)
5. `git status` and `git diff` review to confirm zero unintended files, secrets, or dead code.

---

## 4. Documentation & ADR Hygiene

- Significant architectural decisions (stack choices, storage shifts, auth policies, security invariants) must be recorded as numbered ADRs in `docs/adr/`.
- Documentation must never describe unimplemented features as shipped; mark future milestones explicitly.
- Keep `README.md`, `AGENTS.md`, `CONTRIBUTING.md`, and code synchronized on every milestone boundary.
