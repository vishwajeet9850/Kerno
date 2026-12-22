"""Offline boundary tests for M1-B UTF-8 byte payload-size limits (AUD-013)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from autofoundry import (
    AgentResult,
    AgentRole,
    AnthropicProvider,
    EventType,
    InvalidStateTransitionError,
    MockProvider,
    Orchestrator,
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    ProviderResponseError,
    ResultStatus,
    RetryPolicy,
    ReviewFinding,
    SQLiteTaskEventStore,
    TokenUsage,
    WorkflowState,
)
from autofoundry.models import (
    MAX_FINDING_EVIDENCE_BYTES,
    MAX_FINDING_LOCATION_BYTES,
    MAX_FINDING_MESSAGE_BYTES,
    MAX_REQUEST_CONTEXT_ARTIFACT_BYTES,
    MAX_REQUEST_CONTEXT_ARTIFACTS_COUNT,
    MAX_REQUEST_CONTEXT_ARTIFACTS_TOTAL_BYTES,
    MAX_REQUEST_METADATA_BYTES,
    MAX_REQUEST_PROMPT_BYTES,
    MAX_REQUEST_SYSTEM_INSTRUCTION_BYTES,
    MAX_RESULT_ARTIFACT_BYTES,
    MAX_RESULT_ARTIFACTS_COUNT,
    MAX_RESULT_ARTIFACTS_TOTAL_BYTES,
    MAX_RESULT_FINDINGS_COUNT,
    MAX_RESULT_FINDINGS_TOTAL_BYTES,
    MAX_RESULT_METADATA_BYTES,
    MAX_RESULT_SUMMARY_BYTES,
    format_validation_error,
)
from autofoundry.providers.anthropic import AnthropicHttpRequest, AnthropicHttpResponse

pytestmark = pytest.mark.integration

_FAKE_SECRET = "sk-ant-limitsecret0123456789abcdef"  # noqa: S105


def _emoji_of_bytes(target_bytes: int) -> str:
    """Return a UTF-8 string of exact byte length using 4-byte emoji (plus ASCII pad)."""
    n_emoji, rem = divmod(target_bytes, 4)
    return ("🚀" * n_emoji) + ("a" * rem)


def _json_dict_of_bytes(target_bytes: int) -> dict[str, str]:
    """Return ``{"v": "..."}`` whose compact UTF-8 JSON representation is exactly target_bytes."""
    overhead = len(b'{"v":""}')
    assert target_bytes >= overhead
    return {"v": _emoji_of_bytes(target_bytes - overhead)}


def _base_request(**overrides: object) -> ProviderRequest:
    kwargs: dict[str, object] = {
        "request_id": "req_lim_1",
        "task_id": "task_lim_1",
        "role": AgentRole.ARCHITECT,
        "prompt": "ok",
    }
    kwargs.update(overrides)
    return ProviderRequest(**kwargs)  # type: ignore[arg-type]


def _base_result(**overrides: object) -> AgentResult:
    kwargs: dict[str, object] = {
        "role": AgentRole.ARCHITECT,
        "status": ResultStatus.SUCCESS,
        "summary": "ok",
    }
    kwargs.update(overrides)
    return AgentResult(**kwargs)  # type: ignore[arg-type]


def test_request_utf8_byte_limits_at_and_over_bounds() -> None:
    # prompt (exact UTF-8 bytes with 4-byte emoji)
    exact_prompt = _emoji_of_bytes(MAX_REQUEST_PROMPT_BYTES)
    assert len(exact_prompt.encode("utf-8")) == MAX_REQUEST_PROMPT_BYTES
    assert _base_request(prompt=exact_prompt).prompt == exact_prompt
    with pytest.raises(ValidationError) as exc_info:
        _base_request(prompt=exact_prompt + "x")
    assert "prompt" in format_validation_error(exc_info.value)

    # system_instruction
    exact_sys = _emoji_of_bytes(MAX_REQUEST_SYSTEM_INSTRUCTION_BYTES)
    assert _base_request(system_instruction=exact_sys).system_instruction == exact_sys
    with pytest.raises(ValidationError):
        _base_request(system_instruction=exact_sys + "é")

    # context_artifacts count, item bytes, total bytes
    assert (
        len(
            _base_request(
                context_artifacts=["a"] * MAX_REQUEST_CONTEXT_ARTIFACTS_COUNT
            ).context_artifacts
        )
        == MAX_REQUEST_CONTEXT_ARTIFACTS_COUNT
    )
    with pytest.raises(ValidationError):
        _base_request(context_artifacts=["a"] * (MAX_REQUEST_CONTEXT_ARTIFACTS_COUNT + 1))

    exact_item = _emoji_of_bytes(MAX_REQUEST_CONTEXT_ARTIFACT_BYTES)
    assert _base_request(context_artifacts=[exact_item]).context_artifacts == [exact_item]
    with pytest.raises(ValidationError):
        _base_request(context_artifacts=[exact_item + "a"])

    # 8 items * 4096 bytes == 32768 bytes (exact total limit); adding 1 byte fails.
    exact_total_items = [exact_item] * (
        MAX_REQUEST_CONTEXT_ARTIFACTS_TOTAL_BYTES // MAX_REQUEST_CONTEXT_ARTIFACT_BYTES
    )
    assert len(_base_request(context_artifacts=exact_total_items).context_artifacts) == 8
    with pytest.raises(ValidationError):
        _base_request(context_artifacts=[*exact_total_items, "a"])

    # metadata JSON UTF-8 bytes
    exact_meta = _json_dict_of_bytes(MAX_REQUEST_METADATA_BYTES)
    assert _base_request(metadata=exact_meta).metadata == exact_meta
    with pytest.raises(ValidationError):
        _base_request(metadata=_json_dict_of_bytes(MAX_REQUEST_METADATA_BYTES + 1))
    with pytest.raises(ValidationError):
        _base_request(metadata={"bad": object()})


def test_result_and_finding_utf8_byte_limits_at_and_over_bounds() -> None:
    # summary: 1024 4-byte emoji == 4096 bytes passes; 1025 emoji == 4100 bytes fails.
    exact_summary = _emoji_of_bytes(MAX_RESULT_SUMMARY_BYTES)
    assert len(exact_summary) < MAX_RESULT_SUMMARY_BYTES
    assert len(exact_summary.encode("utf-8")) == MAX_RESULT_SUMMARY_BYTES
    assert _base_result(summary=exact_summary).summary == exact_summary
    with pytest.raises(ValidationError):
        _base_result(summary=exact_summary + "🚀")

    # artifacts count, item bytes, total bytes
    assert (
        len(_base_result(artifacts=["a"] * MAX_RESULT_ARTIFACTS_COUNT).artifacts)
        == MAX_RESULT_ARTIFACTS_COUNT
    )
    with pytest.raises(ValidationError):
        _base_result(artifacts=["a"] * (MAX_RESULT_ARTIFACTS_COUNT + 1))

    exact_art = _emoji_of_bytes(MAX_RESULT_ARTIFACT_BYTES)
    assert _base_result(artifacts=[exact_art]).artifacts == [exact_art]
    with pytest.raises(ValidationError):
        _base_result(artifacts=[exact_art + "a"])

    exact_total_arts = [exact_art] * (MAX_RESULT_ARTIFACTS_TOTAL_BYTES // MAX_RESULT_ARTIFACT_BYTES)
    assert len(_base_result(artifacts=exact_total_arts).artifacts) == 8
    with pytest.raises(ValidationError):
        _base_result(artifacts=[*exact_total_arts, "a"])

    # ReviewFinding individual fields
    exact_loc = _emoji_of_bytes(MAX_FINDING_LOCATION_BYTES)
    exact_msg = _emoji_of_bytes(MAX_FINDING_MESSAGE_BYTES)
    exact_ev = _emoji_of_bytes(MAX_FINDING_EVIDENCE_BYTES)
    f_ok = ReviewFinding(severity="low", location=exact_loc, message=exact_msg, evidence=exact_ev)
    assert f_ok.location == exact_loc
    with pytest.raises(ValidationError):
        ReviewFinding(severity="low", location=exact_loc + "a", message="m")
    with pytest.raises(ValidationError):
        ReviewFinding(severity="low", location="l", message=exact_msg + "a")
    with pytest.raises(ValidationError):
        ReviewFinding(severity="low", location="l", message="m", evidence=exact_ev + "a")

    # findings count and total JSON bytes
    small_finding = ReviewFinding(severity="low", location="a", message="b")
    assert (
        len(_base_result(findings=[small_finding] * MAX_RESULT_FINDINGS_COUNT).findings)
        == MAX_RESULT_FINDINGS_COUNT
    )
    with pytest.raises(ValidationError):
        _base_result(findings=[small_finding] * (MAX_RESULT_FINDINGS_COUNT + 1))

    # Build findings whose total JSON exceeds MAX_RESULT_FINDINGS_TOTAL_BYTES.
    heavy_finding = ReviewFinding(
        severity="high",
        location="loc",
        message="msg",
        evidence="€" * 1000,  # 3000 UTF-8 bytes
    )
    with pytest.raises(ValidationError) as f_exc:
        _base_result(findings=[heavy_finding] * 12)
    assert "findings" in format_validation_error(f_exc.value)
    assert len(format_validation_error(f_exc.value)) < 500

    # Verify exact total boundary with crafted compact JSON list.
    exact_findings: list[ReviewFinding] = []
    # Add 4 heavy findings and pad the 5th to land exactly on MAX_RESULT_FINDINGS_TOTAL_BYTES.
    for _ in range(4):
        exact_findings.append(
            ReviewFinding(severity="low", location="l", message="m", evidence="a" * 4000)
        )
    while True:
        cur_bytes = len(
            json.dumps(
                [f.model_dump(mode="json") for f in exact_findings],
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        )
        remaining = MAX_RESULT_FINDINGS_TOTAL_BYTES - cur_bytes
        if remaining <= 4000:
            break
        exact_findings.append(
            ReviewFinding(severity="low", location="l", message="m", evidence="a" * 3500)
        )
    template = ReviewFinding(severity="low", location="l", message="m", evidence="a")
    base_with_one = len(
        json.dumps(
            [f.model_dump(mode="json") for f in [*exact_findings, template]],
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )
    pad_len = MAX_RESULT_FINDINGS_TOTAL_BYTES - base_with_one + 1
    assert pad_len >= 1
    exact_findings.append(
        ReviewFinding(severity="low", location="l", message="m", evidence="a" * pad_len)
    )
    assert len(_base_result(findings=exact_findings).findings) == len(exact_findings)
    over_findings = [
        *exact_findings[:-1],
        ReviewFinding(severity="low", location="l", message="m", evidence="a" * (pad_len + 1)),
    ]
    with pytest.raises(ValidationError):
        _base_result(findings=over_findings)

    # result metadata JSON UTF-8 bytes
    exact_rmeta = _json_dict_of_bytes(MAX_RESULT_METADATA_BYTES)
    assert _base_result(metadata=exact_rmeta).metadata == exact_rmeta
    with pytest.raises(ValidationError):
        _base_result(metadata=_json_dict_of_bytes(MAX_RESULT_METADATA_BYTES + 1))


def test_orchestrator_rejects_oversized_requests_before_dispatch_and_transition(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "req_limits.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()
    try:
        mock = MockProvider()
        orch = Orchestrator(store, providers={"mock": mock})

        # 1. plan_task rejects oversized focus without leaving PENDING or calling provider.
        orch.create_task("Plan limit", "desc", task_id="rl-plan")
        huge_focus = f"{_FAKE_SECRET} " + ("🚀" * (MAX_REQUEST_PROMPT_BYTES // 4))
        with pytest.raises(ProviderError) as plan_exc:
            orch.plan_task("rl-plan", provider_name="mock", prompt=huge_focus)
        assert plan_exc.value.error_code == "invalid_request"
        assert plan_exc.value.retryable is False
        assert _FAKE_SECRET not in str(plan_exc.value)
        assert len(str(plan_exc.value)) < 500
        assert orch.get_task("rl-plan").state == WorkflowState.PENDING
        assert [e.event_type for e in orch.get_history("rl-plan")] == [EventType.TASK_CREATED]
        assert mock.requests == []

        # 2. execute_provider_step rejects oversized prompt before PROVIDER_REQUESTED or dispatch.
        orch.transition_task("rl-plan", WorkflowState.PLANNING)
        with pytest.raises(ProviderError) as step_exc:
            orch.execute_provider_step(
                "rl-plan", AgentRole.ARCHITECT, huge_focus, provider_name="mock"
            )
        assert step_exc.value.error_code == "invalid_request"
        assert step_exc.value.retryable is False
        assert _FAKE_SECRET not in str(step_exc.value)
        assert mock.requests == []
        assert all(
            e.event_type != EventType.PROVIDER_REQUESTED for e in orch.get_history("rl-plan")
        )

        # 3. review_task rejects oversized focus without transitioning IMPLEMENTING -> REVIEWING.
        orch.create_task("Rev limit", "desc", task_id="rl-rev")
        orch.plan_task("rl-rev", provider_name="mock")
        orch.approve_task("rl-rev")
        orch.develop_task("rl-rev", provider_name="mock")
        count_before = len(mock.requests)
        with pytest.raises(ProviderError) as rev_exc:
            orch.review_task("rl-rev", provider_name="mock", prompt=huge_focus)
        assert rev_exc.value.error_code == "invalid_request"
        assert _FAKE_SECRET not in str(rev_exc.value)
        assert orch.get_task("rl-rev").state == WorkflowState.IMPLEMENTING
        assert len(mock.requests) == count_before
    finally:
        store.close()


def test_orchestrator_rejects_oversized_provider_and_direct_results_without_persisting_blob(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "res_limits.db"
    store = SQLiteTaskEventStore(db_path)
    store.initialize()

    class OversizedAdapter:
        name = "oversized"
        model_name = "oversized-v1"

        def __init__(self) -> None:
            self.calls = 0

        def execute(self, request: ProviderRequest) -> ProviderResponse:
            self.calls += 1
            huge_result = AgentResult.model_construct(
                role=request.role,
                status=ResultStatus.SUCCESS,
                summary=f"{_FAKE_SECRET} " + ("🚀" * 1200),
                artifacts=[],
                findings=[],
                recommended_next_state=WorkflowState.IMPLEMENTING,
                confidence=1.0,
                metadata={},
            )
            return ProviderResponse(
                request_id=request.request_id,
                provider_name=self.name,
                model_name=self.model_name,
                agent_result=huge_result,
                usage=TokenUsage(input_tokens=99, output_tokens=500),
            )

    try:
        bad_adapter = OversizedAdapter()
        mock = MockProvider()
        orch = Orchestrator(
            store,
            providers={"oversized": bad_adapter, "mock": mock},
            retry_policy=RetryPolicy(max_attempts=3, backoff_seconds=0.0),
        )
        orch.create_task("Res limit", "desc", task_id="res-1")
        orch.transition_task("res-1", WorkflowState.PLANNING)

        # Provider returning oversized model_construct result must fail cleanly with no retry.
        with pytest.raises(ProviderResponseError) as exc_info:
            orch.execute_provider_step(
                "res-1", AgentRole.ARCHITECT, "Plan", provider_name="oversized"
            )
        assert bad_adapter.calls == 1
        assert exc_info.value.retryable is False
        assert _FAKE_SECRET not in str(exc_info.value)
        assert "4096" in str(exc_info.value)
        assert orch.get_task("res-1").state == WorkflowState.PLANNING
        assert orch.get_task_token_usage("res-1").total_tokens == 0
        events = orch.get_history("res-1")
        assert not any(e.event_type == EventType.AGENT_RESULT_RECORDED for e in events)
        failed = [e for e in events if e.event_type == EventType.PROVIDER_FAILED]
        assert len(failed) == 1
        assert failed[0].payload["failure"]["error_code"] == "invalid_response"
        assert failed[0].payload["failure"]["retryable"] is False

        # Direct record_agent_result with oversized model_construct result logs compact rejection.
        huge_direct = AgentResult.model_construct(
            role=AgentRole.ARCHITECT,
            status=ResultStatus.SUCCESS,
            summary=f"{_FAKE_SECRET} " + ("x" * (MAX_RESULT_SUMMARY_BYTES + 100)),
            artifacts=[],
            findings=[],
            recommended_next_state=None,
            confidence=1.0,
            metadata={},
        )
        with pytest.raises(ProviderResponseError) as dir_exc:
            orch.record_agent_result("res-1", huge_direct)
        assert _FAKE_SECRET not in str(dir_exc.value)
        assert orch.get_task_token_usage("res-1").total_tokens == 0
        rejected = [
            e for e in orch.get_history("res-1") if e.event_type == EventType.AGENT_RESULT_REJECTED
        ]
        assert len(rejected) == 1
        assert "submitted_result" not in rejected[0].payload
        assert rejected[0].payload["submitted_result_meta"] == {
            "role": AgentRole.ARCHITECT.value,
            "status": ResultStatus.SUCCESS.value,
            "payload_rejected": "size_limit_exceeded",
        }

        # Oversized rejected DEVELOPER result supersedes an earlier SUCCESS Developer proposal.
        orch.create_task("Dev reject", "desc", task_id="dev-lim")
        orch.plan_task("dev-lim", provider_name="mock")
        orch.approve_task("dev-lim")
        orch.develop_task("dev-lim", provider_name="mock")
        huge_dev = AgentResult.model_construct(
            role=AgentRole.DEVELOPER,
            status=ResultStatus.SUCCESS,
            summary="é" * (MAX_RESULT_SUMMARY_BYTES // 2 + 1),
            artifacts=[],
            findings=[],
            recommended_next_state=None,
            confidence=1.0,
            metadata={},
        )
        with pytest.raises(ProviderResponseError):
            orch.record_agent_result("dev-lim", huge_dev)
        with pytest.raises(InvalidStateTransitionError, match="no successful Developer proposal"):
            orch.review_task("dev-lim", provider_name="mock")
    finally:
        store.close()

    raw = sqlite3.connect(str(db_path))
    dump_text = "\n".join(raw.iterdump())
    raw.close()
    assert _FAKE_SECRET not in dump_text
    assert ("x" * 200) not in dump_text
    assert ("🚀" * 100) not in dump_text


def test_anthropic_adapter_rejects_oversized_result_without_echoing_secret_or_input() -> None:
    huge_payload = {
        "id": "msg_huge",
        "role": "assistant",
        "stop_reason": "end_turn",
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    {
                        "role": "architect",
                        "status": "success",
                        "summary": f"{_FAKE_SECRET} " + ("🚀" * 1200),
                    }
                ),
            }
        ],
        "usage": {"input_tokens": 10, "output_tokens": 2000},
    }

    def fake_transport(req: AnthropicHttpRequest) -> AnthropicHttpResponse:
        return AnthropicHttpResponse(
            status_code=200,
            body=json.dumps(huge_payload).encode("utf-8"),
        )

    provider = AnthropicProvider(
        api_key=SecretStr("placeholder-ant-key"),
        transport=fake_transport,
    )
    req = _base_request()
    with pytest.raises(ProviderResponseError) as exc_info:
        provider.execute(req)
    msg = str(exc_info.value)
    assert "summary" in msg
    assert "4096" in msg
    assert _FAKE_SECRET not in msg
    assert "🚀" not in msg
    assert len(msg) < 500


def test_bounded_json_byte_check_stops_early_and_matches_exact_sizing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autofoundry import models as m

    # 1. Exact UTF-8 JSON sizing parity including escapes, multibyte chars, and shared refs.
    shared = {"emoji": "🚀", "quote": 'a"b\\c\n', "flag": True, "none": None, "num": 42}
    complex_meta = {"a": shared, "b": shared, "items": [1, False, 3.5, "€"], "k": "v"}
    expected_bytes = len(
        json.dumps(
            complex_meta,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    )
    assert m._check_json_bytes_bounded(complex_meta, "metadata", MAX_REQUEST_METADATA_BYTES) == (
        expected_bytes
    )

    # 2. Early stop: non-JSON sentinel AFTER the byte budget is exceeded must never be visited.
    early_stop_meta = {
        "fill": "a" * MAX_REQUEST_METADATA_BYTES,
        "never_reached": object(),
    }
    with pytest.raises(ValidationError) as exc_info:
        _base_request(metadata=early_stop_meta)
    err_text = format_validation_error(exc_info.value)
    assert "exceeds limit" in err_text
    assert "JSON-serializable" not in err_text

    # 3. Single oversized string must fail in O(1) without calling json.dumps on it.
    orig_dumps = m.json.dumps

    def forbid_huge_dumps(obj: object, *args: object, **kwargs: object) -> str:
        if isinstance(obj, str) and len(obj) > MAX_REQUEST_METADATA_BYTES:
            raise AssertionError("json.dumps must not be called on an oversized string")
        return orig_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(m.json, "dumps", forbid_huge_dumps)
    with pytest.raises(ValidationError) as str_exc:
        _base_result(metadata={"blob": "x" * 2_000_000})
    assert "exceeds limit" in format_validation_error(str_exc.value)

    # 4. Cyclic dict and excessive nesting depth fail cleanly (no RecursionError).
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    with pytest.raises(ValidationError, match="JSON-serializable"):
        _base_request(metadata=cyclic)

    nested: dict[str, object] = {}
    cur = nested
    for _ in range(70):
        nxt: dict[str, object] = {}
        cur["c"] = nxt
        cur = nxt
    with pytest.raises(ValidationError, match="nesting depth"):
        _base_result(metadata=nested)

    # 5. Huge integer exceeding Python's 4300-digit int-to-str cap fails as exceeds limit.
    with pytest.raises(ValidationError, match="exceeds limit"):
        _base_request(metadata={"huge_int": 10**5000})

    # 6. model_construct with non-dict metadata is rejected cleanly.
    bad_req = ProviderRequest.model_construct(
        request_id="req_x",
        task_id="task_x",
        role=AgentRole.ARCHITECT,
        prompt="ok",
        system_instruction=None,
        context_artifacts=[],
        max_output_tokens=100,
        timeout_seconds=None,
        metadata="not-a-dict",  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="JSON object"):
        m.validate_provider_request_limits(bad_req)
