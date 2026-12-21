# AUTOFOUNDRY — Milestone 0.3 Independent Audit Corrections Report

- **Date:** 2026-12-16
- **Source Audit:** Independent GPT-6 engineering review of Milestone 0.2 source code (`AUD-014` through `AUD-017`, plus Milestone 1 `M1-A` / `M1-B` boundary clarification)
- **Scope Discipline:** Targeted security and integrity hardening only; zero real provider adapters, frontend components, or unrelated architectural rewrites added.

---

## 1. Corrections Summary

### AUD-014 — Approval Identity & Authorization Boundary *(Resolved)*
- **Root Cause:** `_is_human_actor()` accepted any caller-supplied `"human"` or `"human:<id>"` string, documentation described this as authenticated authorization, and `record_agent_result` allowed an AI-submitted `AgentResult(role=AgentRole.HUMAN, ...)` to resolve `actor="human"` and bypass `AWAITING_APPROVAL`.
- **Technical Corrections:**
  - Added [auth.py](file:///d:/Projects/New%20folder/src/autofoundry/auth.py) defining `AuthorizationResult`, the `ApprovalAuthorizer` `Protocol`, and `TrustedLocalUserAuthorizer` (`AUTH_METHOD = "trusted_local_cli_unauthenticated"`).
  - Updated `Orchestrator.__init__`, `transition_task`, `approve_task`, and `reject_task` in [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py) to evaluate `self._authorizer.authorize_approval(...)`, raise `AuthorizationError` ([errors.py](file:///d:/Projects/New%20folder/src/autofoundry/errors.py)) on denial, and record `principal_id` + `auth_method` inside approval audit events.
  - Blocked `AgentRole.HUMAN` and `AgentRole.ORCHESTRATOR` in `record_agent_result` and `execute_provider_step`, and restricted CLI `task record-event --role` in [cli.py](file:///d:/Projects/New%20folder/src/autofoundry/cli.py) to `[architect, developer, reviewer, verifier]`.
  - Synchronized [SECURITY.md](file:///d:/Projects/New%20folder/docs/SECURITY.md) and [ADR-0005](file:///d:/Projects/New%20folder/docs/adr/0005-security-boundaries-and-human-approval-gates.md) to document the **trusted-local-user** assumption for local CLI usage and mandate an authenticated `ApprovalAuthorizer` before remote/multi-user execution.
- **Test Evidence:** `test_approval_authorizer_boundary_and_ai_human_claim_blocked` verifies unauthenticated local audit tagging, token-enforcing custom `ApprovalAuthorizer` denial/acceptance, and rejection of AI `AgentResult(role=AgentRole.HUMAN)` attempts in `AWAITING_APPROVAL`.

### AUD-015 — Complete Persisted-Field Secret Redaction *(Resolved)*
- **Root Cause:** `SQLiteTaskEventStore` previously wrote `task.title`, `task.description`, and `event.actor` unredacted, and `_ASSIGNMENT_PATTERN` missed JSON-formatted secrets (`{"api_key": "..."}`), URL userinfo passwords, `Authorization: Basic`, `x-api-key` headers, and quoted secrets containing spaces.
- **Technical Corrections:**
  - Hardened [security.py](file:///d:/Projects/New%20folder/src/autofoundry/security.py) (`redact_text`, `redact_value`, `contains_secret_token`, expanded sensitive key detection) while keeping legitimate non-secret identifiers (`task_id="token-service-v2"`, `actor="human:token-admin"`) and token counters (`input_tokens`, `output_tokens`) intact.
  - Updated [sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py) and [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py) to sanitize `title`, `description`, `metadata`, `actor`, and `payload` consistently inside the store boundary and reject identifiers (`task_id`, `event_id`) containing known secret token prefixes.
  - Documented the inherent limitations of pattern-based secret detection in [security.py](file:///d:/Projects/New%20folder/src/autofoundry/security.py), [SECURITY.md](file:///d:/Projects/New%20folder/docs/SECURITY.md), and [ADR-0005](file:///d:/Projects/New%20folder/docs/adr/0005-security-boundaries-and-human-approval-gates.md).
- **Test Evidence:** `test_redact_text_handles_json_url_basic_quoted_and_preserves_normal_ids` ([test_security.py](file:///d:/Projects/New%20folder/tests/unit/test_security.py)) and raw SQLite table inspection `test_full_sqlite_field_redaction_and_identifier_preservation` ([test_audit_regressions.py](file:///d:/Projects/New%20folder/tests/integration/test_audit_regressions.py)).

### AUD-016 — Rejected Agent-Result Integrity & Atomic Transitions *(Resolved)*
- **Root Cause:** `record_agent_result` appended `AGENT_RESULT_RECORDED` before validating recommendations/roles, conflating accepted and rejected submissions, and ran accepted result + state transition as two separate DB transactions.
- **Technical Corrections:**
  - Added `EventType.AGENT_RESULT_REJECTED` in [models.py](file:///d:/Projects/New%20folder/src/autofoundry/models.py).
  - Updated `record_agent_result` in [orchestrator.py](file:///d:/Projects/New%20folder/src/autofoundry/orchestrator.py) to validate stage-role, recommendation compatibility, and state-machine legality **before** recording `AGENT_RESULT_RECORDED`; rejected submissions log `AGENT_RESULT_REJECTED` (with `reason` and `submitted_result`) and raise without emitting `AGENT_RESULT_RECORDED` or inflating `get_task_token_usage()`.
  - Added `TaskEventStore.update_task_and_append_events` in [storage/base.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/base.py) and [storage/sqlite.py](file:///d:/Projects/New%20folder/src/autofoundry/storage/sqlite.py) so accepted `AGENT_RESULT_RECORDED` + `STATE_TRANSITIONED` + `tasks` update commit atomically inside one `BEGIN IMMEDIATE` transaction.
- **Test Evidence:** `test_untrusted_invalid_recommendation_does_not_corrupt_state` ([test_orchestrator_recovery.py](file:///d:/Projects/New%20folder/tests/integration/test_orchestrator_recovery.py)) and `test_rejected_agent_result_audit_and_atomic_db_rollback` ([test_audit_regressions.py](file:///d:/Projects/New%20folder/tests/integration/test_audit_regressions.py)) including simulated mid-transaction `OperationalError` rollback verification.

### AUD-017 — Strict Workflow Stage-Role Enforcement *(Resolved)*
- **Root Cause:** `execute_provider_step` verified that `task.state` was active, not that `role == _STATE_TO_ROLE[task.state]`, and `record_agent_result` skipped role validation when `recommended_next_state` was `None` or `apply_recommended_transition=False`.
- **Technical Corrections:** Added `_validate_stage_role(state, role)` enforcing `PLANNING -> ARCHITECT`, `IMPLEMENTING -> DEVELOPER`, `REVIEWING -> REVIEWER`, `VERIFYING -> VERIFIER` (and rejecting `HUMAN`/`ORCHESTRATOR` or inactive/terminal states) both **before** provider invocation in `execute_provider_step` and unconditionally inside `record_agent_result`.
- **Test Evidence:** Parametrized `test_stage_role_mapping_blocks_wrong_role_before_provider_and_on_external_results` covering all 32 invalid `(WorkflowState, AgentRole)` pairs across `PENDING`, `PLANNING`, `AWAITING_APPROVAL`, `IMPLEMENTING`, `REVIEWING`, and `VERIFYING`.

### Milestone 1 Boundary Clarification (`M1-A` vs. `M1-B`) *(Completed)*
- Updated [ROADMAP.md](file:///d:/Projects/New%20folder/docs/ROADMAP.md) and [PROVIDER_INTEGRATIONS.md](file:///d:/Projects/New%20folder/docs/PROVIDER_INTEGRATIONS.md) splitting Milestone 1 into **M1-A** (official adapters, auth, model configuration, connectivity tests, usage tracking, error handling) and **M1-B** (user-prompt execution, prompt-injection boundaries, payload-size limits, output validation, tool permission enforcement), prohibiting unrestricted autonomous execution before M1-B gates are verified.

---

## 2. Verification Results

Executed on `2026-12-16` after all Milestone 0.3 edits:

- `.\.venv\Scripts\ruff.exe check .` -> `All checks passed!` (exit code `0`)
- `.\.venv\Scripts\ruff.exe format --check .` -> `52 files already formatted` (exit code `0`)
- `.\.venv\Scripts\pytest.exe -v` -> **`91 passed`** (`0` failed, `0` xfailed, `0` skipped; exit code `0`)
- `.\.venv\Scripts\python.exe scripts/verify_foundation.py` -> `OK: Task 'verify-task-001' verified across restart -> state=COMPLETED, total_events=15` (exit code `0`)

---

## 3. Remaining Limitations

1. **Local Unauthenticated CLI Boundary:** Default `TrustedLocalUserAuthorizer` trusts the local OS/CLI user and does not perform cryptographic user authentication (`trusted_local_cli_unauthenticated`). Remote API or multi-user deployments must inject an authenticated `ApprovalAuthorizer`.
2. **Pattern-Based Redaction Scope:** Regex and sensitive-key heuristics cannot detect arbitrary high-entropy secrets lacking known prefixes/key labels, or encoded/split secrets. Architectural secret isolation (keeping credentials out of prompts and execution sandboxes) remains essential in M1-B and M2.
3. **Provider & Sandbox Scope:** Only offline `MockProvider` is implemented; real adapters (`M1-A`), prompt/payload guardrails (`M1-B`), and isolated worktree/Docker verification (`M2`) remain unimplemented by design.
