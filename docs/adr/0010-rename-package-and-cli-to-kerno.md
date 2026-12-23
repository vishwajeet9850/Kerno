# ADR-0010: Rename Package, CLI, Env Vars, and Runtime Paths to `kerno`

- **Status:** Accepted
- **Date:** 2026-12-23
- **Deciders:** Kerno Engineering

## Context

The repository started under the working name **AUTOFOUNDRY** and retained `autofoundry` identifiers (`src/autofoundry/`, `autofoundry` CLI, `AUTOFOUNDRY_*` environment variables, `.autofoundry/` state directory, `af/<task_id>` worktree branches, and `AutoFoundryError`) after the product was rebranded to **Kerno**. Continuing to add milestones under two different names created unnecessary cognitive friction for users and contributors.

## Decision

Perform a clean cut rename to `kerno` with no compatibility aliases:

1. Move the Python package from `src/autofoundry/` to `src/kerno/` (`git mv` to preserve history).
2. Rename the distribution and CLI entry point in `pyproject.toml` from `autofoundry` to `kerno` (`kerno = "kerno.cli:main"`).
3. Rename the base exception class from `AutoFoundryError` to `KernoError`.
4. Rename environment variables from `AUTOFOUNDRY_*` to `KERNO_*` (including `KERNO_DB_PATH=.kerno/kerno.db`).
5. Rename managed runtime paths and Git worktree branch prefixes from `.autofoundry/` to `.kerno/` and `af/<task_id>` to `kerno/<task_id>`.
6. Update active documentation (`README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `docs/*.md`, `apps/*/README.md`, `packages/*/README.md`, `docs/adr/README.md`) to use `kerno`.
7. Leave historical milestone/audit reports (`docs/MILESTONE_*.md`) and previously accepted ADRs (`docs/adr/0001`–`0009`) unchanged as historical records.
8. Keep both `.kerno/` and legacy `.autofoundry/` in `.gitignore` so existing local databases copied to `.kerno/` remain ignored until manually removed.

## Consequences

- **Positive:** Product branding, package imports, CLI, environment variables, error hierarchy, managed directories, and worktree branch prefixes now consistently use `kerno`.
- **Breaking change:** Existing scripts, CI workflows, `.env` files, and external callers using `autofoundry` imports, `autofoundry` CLI commands, `AUTOFOUNDRY_*` env vars, `.autofoundry/` paths, or `af/` branch prefixes must switch to the `kerno` equivalents.
- **Note:** Existing `.autofoundry/*.db` local databases are left untouched; copies are placed under `.kerno/` (with `autofoundry.db` copied to `kerno.db`). Any existing target repository `.gitignore` must ignore `.kerno/` before running `kerno workspace create`.
