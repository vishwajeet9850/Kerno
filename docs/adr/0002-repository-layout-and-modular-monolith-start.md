# ADR-0002: Repository Layout & Modular Monolith Start (`src/autofoundry/`)

- **Status:** Accepted
- **Date:** 2026-12-16
- **Milestone:** Milestone 0 (Foundation Sprint)

## Context

The target AUTOFOUNDRY vision separates `apps/` (`backend`, `frontend`) and `packages/` (`orchestrator`, `providers`, `agent_runtime`, `verification`, `project_memory`) alongside `docs/`, `tests/`, `infrastructure/`, and `scripts/`. However, splitting a tiny Milestone 0 backend into five separate Python distributions with independent `pyproject.toml` files before interfaces stabilize creates unnecessary build, editable-install, and dependency boilerplate.

## Decision

1. **Keep the full target directory skeleton** (`apps/`, `packages/`, `docs/`, `tests/{unit,integration,acceptance}/`, `infrastructure/`, `scripts/`) with concise boundary `README.md` charters in deferred directories (`apps/*`, `packages/*`, `infrastructure/`) explicitly marking them as unimplemented Milestone 1–3 extraction targets.
2. **House the Milestone 0 executable Python package under `src/autofoundry/`** as a single PEP 621 / `src`-layout distribution configured in the root `pyproject.toml`.
3. **Mirror future package boundaries inside `src/autofoundry/`** (`models.py`, `state_machine.py`, `storage/`, `providers/`, `orchestrator.py`, `config.py`, `cli.py`) using inward-only imports (`cli` -> `orchestrator` -> `state_machine` / `models` / port protocols).
4. **Extract to `packages/` and `apps/` only when needed** (e.g., when `apps/backend` adds FastAPI server dependencies or `agent_runtime` adds Docker SDK dependencies that core CLI users shouldn't be forced to install).

## Consequences

- **Positive:** Single `pip install -e .` command; standard `src/` layout prevents Python working-directory import shadowing; zero fake placeholder Python packages; crystal-clear migration path to a Python workspace (uv/setuptools) as subsystems mature.
- **Negative / Trade-offs:** Requires discipline during code review to preserve internal module boundaries inside `src/autofoundry/` so future extraction remains trivial.

## Alternatives Rejected

- **Five separate Python packages in Milestone 0:** Rejected due to premature multi-package build complexity with near-empty modules.
- **Scaffolding empty FastAPI & React apps in Milestone 0:** Explicitly rejected to comply with the restriction against building decorative dashboards or premature complete apps before the core engine works.
