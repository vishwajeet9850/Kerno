"""Approval identity and authorization interfaces for AUTOFOUNDRY.

Milestone 0 operates under an explicit **trusted-local-user** assumption for
local CLI/process invocations: caller-supplied ``actor`` strings identify a
local operator label, NOT a cryptographically authenticated principal.

Remote HTTP servers and multi-user deployments MUST replace
``TrustedLocalUserAuthorizer`` with an authenticated ``ApprovalAuthorizer``
implementation verifying signed session tokens, OIDC assertions, or RBAC claims.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from autofoundry.models import AgentRole, TaskRecord, WorkflowState


class AuthorizationResult(BaseModel):
    """Outcome emitted by an ApprovalAuthorizer distinguishing identity from authority."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    authorized: bool
    principal_id: str = Field(min_length=1)
    auth_method: str = Field(min_length=1)
    reason: str = ""


@runtime_checkable
class ApprovalAuthorizer(Protocol):
    """Authorization boundary invoked before exiting ``AWAITING_APPROVAL``."""

    def authorize_approval(
        self,
        *,
        task: TaskRecord,
        claimed_actor: str,
        target_state: WorkflowState,
        approval_token: str | None = None,
    ) -> AuthorizationResult:
        """Evaluate whether ``claimed_actor``/``approval_token`` may approve or reject."""


class TrustedLocalUserAuthorizer:
    """Default local-only authorizer trusting the local OS/CLI caller.

    IMPORTANT: This does NOT perform cryptographic authentication. It only
    rejects non-human/agent actor labels (e.g. ``orchestrator``, ``architect``,
    ``mock:...``) and explicitly tags approvals as
    ``trusted_local_cli_unauthenticated`` in the audit log.
    """

    AUTH_METHOD = "trusted_local_cli_unauthenticated"

    def authorize_approval(
        self,
        *,
        task: TaskRecord,
        claimed_actor: str,
        target_state: WorkflowState,
        approval_token: str | None = None,
    ) -> AuthorizationResult:
        """Accept ``human`` or ``human:<nonempty>`` under the local-user trust model."""
        normalized = claimed_actor.strip()
        if normalized == AgentRole.HUMAN.value or (
            normalized.startswith("human:") and len(normalized) > len("human:")
        ):
            return AuthorizationResult(
                authorized=True,
                principal_id=normalized,
                auth_method=self.AUTH_METHOD,
                reason="Trusted local CLI operator label accepted (unauthenticated).",
            )
        return AuthorizationResult(
            authorized=False,
            principal_id=normalized or "<empty>",
            auth_method=self.AUTH_METHOD,
            reason=(
                "Approval requires a local human actor label ('human' or 'human:<id>'); "
                f"rejected '{claimed_actor}'."
            ),
        )
