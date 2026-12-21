"""Deterministic offline mock provider for testing without API credits."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable

from autofoundry.errors import ProviderError
from autofoundry.models import (
    AgentResult,
    AgentRole,
    ProviderRequest,
    ProviderResponse,
    ResultStatus,
    TokenUsage,
    WorkflowState,
)

_DEFAULT_NEXT_STATE: dict[AgentRole, WorkflowState] = {
    AgentRole.ARCHITECT: WorkflowState.IMPLEMENTING,
    AgentRole.DEVELOPER: WorkflowState.REVIEWING,
    AgentRole.REVIEWER: WorkflowState.VERIFYING,
    AgentRole.VERIFIER: WorkflowState.COMPLETED,
}


class MockProvider:
    """Offline ProviderAdapter returning deterministic, configurable AgentResults."""

    def __init__(
        self,
        *,
        provider_name: str = "mock",
        model_name: str = "mock-offline-v1",
        scripted_results: Iterable[AgentResult | Exception] | None = None,
    ) -> None:
        self._name = provider_name
        self._model_name = model_name
        self._scripted: deque[AgentResult | Exception] = deque(scripted_results or ())
        self.requests: list[ProviderRequest] = []

    @property
    def name(self) -> str:
        """Return the adapter identifier."""
        return self._name

    @property
    def model_name(self) -> str:
        """Return the simulated model identifier."""
        return self._model_name

    def enqueue(self, item: AgentResult | Exception) -> None:
        """Queue a scripted AgentResult or Exception for subsequent calls."""
        self._scripted.append(item)

    def execute(self, request: ProviderRequest) -> ProviderResponse:
        """Return the next scripted result or a deterministic role-default result."""
        started = time.perf_counter()
        self.requests.append(request)
        if self._scripted:
            outcome = self._scripted.popleft()
            if isinstance(outcome, Exception):
                if isinstance(outcome, ProviderError):
                    raise outcome
                raise ProviderError(self._name, str(outcome)) from outcome
            result = outcome
        else:
            result = self._default_result(request)

        elapsed_ms = max(0.001, round((time.perf_counter() - started) * 1000.0, 3))
        input_tokens = max(1, len(request.prompt.split()))
        output_tokens = max(1, len(result.summary.split()))
        return ProviderResponse(
            request_id=request.request_id,
            provider_name=self._name,
            model_name=self._model_name,
            agent_result=result,
            usage=TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens),
            raw_response_id=f"mock-{len(self.requests):04d}",
            latency_ms=elapsed_ms,
        )

    @staticmethod
    def _default_result(request: ProviderRequest) -> AgentResult:
        next_state = _DEFAULT_NEXT_STATE.get(request.role)
        return AgentResult(
            role=request.role,
            status=ResultStatus.SUCCESS,
            summary=(
                f"Mock {request.role.value} completed offline step for task '{request.task_id}'."
            ),
            artifacts=[f"mock://{request.task_id}/{request.role.value}.json"],
            recommended_next_state=next_state,
            confidence=1.0,
            metadata={"offline": True},
        )
