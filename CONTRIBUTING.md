# Contributing to AUTOFOUNDRY

Thank you for contributing to **AUTOFOUNDRY**. We optimize for engineering correctness, security, and maintainability over hasty feature velocity.

## Development Setup (Milestone 0)

Prerequisites:
- Python **3.12+**
- Git

Create an isolated virtual environment and install editable package + dev tools:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

> **Windows PowerShell Note:** If `.\.venv\Scripts\Activate.ps1` is blocked by PowerShell's script execution policy, do **not** weaken system policy; invoke `.\.venv\Scripts\python.exe`, `.\.venv\Scripts\ruff.exe`, and `.\.venv\Scripts\pytest.exe` directly. *(On Linux/macOS: `source .venv/bin/activate`.)*

Copy `.env.example` to `.env` if you want custom local configuration (optional for Milestone 0 offline tests).

## Verification Before Submitting Changes

All checks must pass after your final edit:

```powershell
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
.\.venv\Scripts\pytest.exe
.\.venv\Scripts\python.exe scripts/verify_foundation.py
```

## Architecture & Review Expectations

- Review [docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md), [docs/QUALITY_STANDARDS.md](./docs/QUALITY_STANDARDS.md), and [docs/SECURITY.md](./docs/SECURITY.md) before modifying core subsystems.
- Significant architectural changes require an ADR in [docs/adr/](./docs/adr/README.md).
- Provider adapters must adhere strictly to [docs/PROVIDER_INTEGRATIONS.md](./docs/PROVIDER_INTEGRATIONS.md) (official APIs/IAM/approved OAuth only; zero consumer token scraping).
- Keep PRs focused, review your own diff, and include real command/test output evidence in PR descriptions.
