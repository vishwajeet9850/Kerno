# Architecture Decision Records (ADRs)

This directory records key architectural and engineering decisions for **Kerno** (historically initialized as `AUTOFOUNDRY`). Decisions follow a lightweight MADR-inspired format (`Context`, `Decision`, `Consequences`, `Alternatives Rejected`).

| ID | Title | Status |
| --- | --- | --- |
| [ADR-0001](./0001-python-modular-control-plane-and-stack.md) | Python 3.12+ Modular Control Plane & Initial Stack | Accepted |
| [ADR-0002](./0002-repository-layout-and-modular-monolith-start.md) | Repository Layout & Modular Monolith Start (`src/autofoundry/`) | Accepted |
| [ADR-0003](./0003-deterministic-state-machine-and-append-only-event-log.md) | Deterministic State Machine & Append-Only SQLite Event Log | Accepted |
| [ADR-0004](./0004-provider-abstraction-and-official-auth-only.md) | Vendor-Neutral `ProviderAdapter` & Official Auth Compliance | Accepted |
| [ADR-0005](./0005-security-boundaries-and-human-approval-gates.md) | Trust Boundaries, Isolation Model & Human Approval Gates | Accepted |
| [ADR-0006](./0006-synchronous-abortable-http-cancellation.md) | Synchronous Abortable HTTP Cancellation | Accepted |
| [ADR-0007](./0007-isolated-git-worktree-management.md) | Isolated Per-Task Git Worktree Management (Milestone 2, Slice 1) | Accepted |
| [ADR-0008](./0008-read-only-patch-apply-check.md) | Read-Only Patch Validation (`workspace apply-check`, Milestone 2, Slice 2) | Accepted |
| [ADR-0009](./0009-explicit-patch-apply.md) | Explicit SHA-256-Verified Patch Application (`workspace apply`, Milestone 2, Slice 3) | Accepted |
| [ADR-0010](./0010-rename-package-and-cli-to-kerno.md) | Rename Package, CLI, Env Vars, and Runtime Paths to `kerno` | Accepted |
| [ADR-0011](./0011-reject-symlink-and-submodule-patch-modes.md) | Reject Symlink (`120000`) and Submodule (`160000`) Patch Modes | Accepted |
| [ADR-0012](./0012-sandboxed-docker-workspace-verify.md) | Sandboxed Docker Verification (`kerno workspace verify`, Milestone 2, Slice 4) | Accepted |
| [ADR-0013](./0013-deterministic-verification-engine-and-events.md) | Deterministic Verification Engine & Immutable `VERIFICATION_RECORDED` Events (Milestone 2, Slice 5) | Accepted |
| [ADR-0014](./0014-verified-workspace-human-approval.md) | Human Approval for Verified Workspace Changes (Milestone 2, Slice 6) | Accepted |
| [ADR-0015](./0015-developer-proposed-patch-and-explicit-apply.md) | Developer Proposed Patch & Explicit Task-Correlated Apply (Milestone 2, Slice 7, Part 1) | Accepted |
| [ADR-0016](./0016-safe-verification-retry-patch-revert.md) | Safe Human-Invoked Verification Retry & Exact Patch Revert (Milestone 2, Slice 7, Part 2) | Accepted |
| [ADR-0017](./0017-review-worktree-diff-and-retry-feedback.md) | Bounded Worktree Diff Review & Current-Attempt Retry Feedback (Milestone 2, Slice 8) | Accepted |
