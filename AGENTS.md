# AUTOFOUNDRY — Agent Engineering Guidelines

This repository hosts **AUTOFOUNDRY**, an open-source autonomous AI software engineering platform built with strict determinism, evidence-based verification, and security boundaries.

## Mandatory Rules for AI & Human Contributors

1. **Evidence Over Claims:** Never report tests, linters, or features as working without running them after your final edit and inspecting observed output.
2. **Respect Architecture Boundaries:**
   - Core orchestration, workflow state transitions, and provider protocols live in `src/autofoundry/`.
   - Never couple `models`, `state_machine`, `storage`, or `orchestrator` to OpenAI, Google, Anthropic, or third-party LLM SDKs.
   - Maintain inward-only dependencies: `cli` -> `orchestrator` -> `state_machine` / `models` / `storage.base` / `providers.base`.
3. **Security & Compliance Non-Negotiables:**
   - Never commit secrets, `.env` files, API keys, or SQLite `.db` files.
   - Never implement consumer OAuth token extraction, subscription pooling, or private endpoint scraping (see `docs/PROVIDER_INTEGRATIONS.md`).
   - Treat all repository inputs and LLM outputs as untrusted data validated via Pydantic v2 schemas.
   - Never bypass the deterministic workflow state machine or `max_retries` ceilings.
4. **Milestone Discipline:** Do not introduce speculative abstractions, premature Kubernetes/microservices, or fake/placeholder implementations claiming unbuilt features work.
5. **Document Decisions:** Record significant architectural changes as numbered ADRs under `docs/adr/`.

## Standard Local Verification Commands

Run directly from the project virtual environment (`.venv`) — works on Windows without changing PowerShell execution policies:

```powershell
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
.\.venv\Scripts\pytest.exe
.\.venv\Scripts\python.exe scripts/verify_foundation.py
```

*(On Linux/macOS, activate `.venv/bin/activate` or prefix `.venv/bin/`.)*

## Git Discipline

- Never force-push, rewrite shared history, or commit secrets.
- Inspect `git status` and `git diff` carefully before concluding any task.
