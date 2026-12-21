"""Unit tests for ProviderAdapter protocol and offline MockProvider."""

from __future__ import annotations

import pytest

from autofoundry.errors import ProviderError
from autofoundry.models import AgentResult, AgentRole, ProviderRequest, ResultStatus, WorkflowState
from autofoundry.providers import MockProvider, ProviderAdapter

pytestmark = pytest.mark.unit


def _request(role: AgentRole) -> ProviderRequest:
    return ProviderRequest(
        request_id="req_001",
        task_id="task_001",
        role=role,
        prompt="Analyze and execute step offline.",
    )


def test_mock_provider_implements_provider_adapter_protocol() -> None:
    provider = MockProvider()
    assert isinstance(provider, ProviderAdapter)
    assert provider.name == "mock"


@pytest.mark.parametrize(
    ("role", "expected_next"),
    [
        (AgentRole.ARCHITECT, WorkflowState.IMPLEMENTING),
        (AgentRole.DEVELOPER, WorkflowState.REVIEWING),
        (AgentRole.REVIEWER, WorkflowState.VERIFYING),
        (AgentRole.VERIFIER, WorkflowState.COMPLETED),
    ],
)
def test_mock_provider_default_role_responses(
    role: AgentRole,
    expected_next: WorkflowState,
) -> None:
    provider = MockProvider()
    response = provider.execute(_request(role))

    assert response.provider_name == "mock"
    assert response.agent_result.role == role
    assert response.agent_result.status == ResultStatus.SUCCESS
    assert response.agent_result.recommended_next_state == expected_next
    assert response.usage.total_tokens >= 2
    assert len(provider.requests) == 1


def test_mock_provider_scripted_outcomes_and_errors() -> None:
    scripted = AgentResult(
        role=AgentRole.REVIEWER,
        status=ResultStatus.CHANGES_REQUESTED,
        summary="Missing error handling.",
        recommended_next_state=WorkflowState.IMPLEMENTING,
    )
    provider = MockProvider(scripted_results=[scripted, RuntimeError("simulated timeout")])

    first = provider.execute(_request(AgentRole.REVIEWER))
    assert first.agent_result.status == ResultStatus.CHANGES_REQUESTED
    assert first.agent_result.recommended_next_state == WorkflowState.IMPLEMENTING

    with pytest.raises(ProviderError, match="simulated timeout"):
        provider.execute(_request(AgentRole.DEVELOPER))
