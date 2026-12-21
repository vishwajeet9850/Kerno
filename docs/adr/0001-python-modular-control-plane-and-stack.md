# ADR-0001: Python 3.12+ Modular Control Plane & Initial Stack

- **Status:** Accepted
- **Date:** 2026-12-16
- **Milestone:** Milestone 0 (Foundation Sprint)

## Context

AUTOFOUNDRY requires a reliable, maintainable, open-source foundation that supports local single-developer usage first and scales cleanly toward team deployments and commercial cloud offerings without premature operational complexity.

## Decision

1. **Core Backend Language & Validation:** Adopt **Python 3.12+** with **Pydantic v2** for all domain schemas, inter-agent contracts, and configuration validation.
2. **Initial Persistence:** Use **SQLite** (WAL mode) behind an explicit repository interface (`TaskEventStore`) in Milestones 0–2, deferring **PostgreSQL** support to Milestone 3 via an additional adapter implementing the same contract.
3. **API & Web Stack (Deferred to M1/M3):** Adopt **FastAPI** for backend REST/SSE/WebSocket endpoints and **React + TypeScript + Vite** for the frontend control center once core orchestration and verification work reliably via CLI.
4. **Isolation & Quality Tooling:** Use **Git worktrees** and **Docker** containers for execution isolation (M2+), **Pytest** + **Ruff** + **Bandit** for backend verification, and **Playwright** for future frontend acceptance tests.
5. **Explicit Deferral of Distributed Complexity:** Do **not** introduce Kubernetes, microservices, or distributed message brokers (Kafka/RabbitMQ) in early milestones.

## Consequences

- **Positive:** Zero external database or cluster prerequisites for local developers; strong Python AI/SDK alignment (compatible with OpenHands SDK patterns if reused later); rapid, deterministic offline testing.
- **Negative / Trade-offs:** Single-node SQLite limits multi-writer horizontal scaling until the PostgreSQL adapter lands in Milestone 3; Windows environments without Docker Desktop (confirmed in initial workspace audit) must fall back carefully or fail closed when container sandboxing is requested in Milestone 2.

## Alternatives Rejected

- **TypeScript/Node.js backend (like Fusion/Shep):** Rejected because AUTOFOUNDRY's verification, LLM orchestration, and OpenHands SDK reuse options align much more strongly with Python 3.12+.
- **Rust core (like Consilium):** Rejected to preserve higher velocity for schema evolution, FastAPI integration, and ecosystem SDK compatibility.
- **PostgreSQL + Kubernetes from Day 1:** Rejected as premature infrastructure overhead violating the KISS / incremental foundation mandate.
