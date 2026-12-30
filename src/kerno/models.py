"""Strict Pydantic v2 domain models for KERNO tasks, events, and agent results."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

# Milestone 1-B payload-size limits (AUD-013), measured in UTF-8 bytes.
MAX_REQUEST_PROMPT_BYTES = 65_536
MAX_REQUEST_SYSTEM_INSTRUCTION_BYTES = 16_384
MAX_REQUEST_CONTEXT_ARTIFACTS_COUNT = 32
MAX_REQUEST_CONTEXT_ARTIFACT_BYTES = 4_096
MAX_REQUEST_CONTEXT_ARTIFACTS_TOTAL_BYTES = 32_768
MAX_REQUEST_METADATA_BYTES = 8_192

MAX_RESULT_SUMMARY_BYTES = 4_096
MAX_RESULT_ARTIFACTS_COUNT = 32
MAX_RESULT_ARTIFACT_BYTES = 2_048
MAX_RESULT_ARTIFACTS_TOTAL_BYTES = 16_384
MAX_RESULT_FINDINGS_COUNT = 50
MAX_FINDING_LOCATION_BYTES = 1_024
MAX_FINDING_MESSAGE_BYTES = 2_048
MAX_FINDING_EVIDENCE_BYTES = 4_096
MAX_RESULT_FINDINGS_TOTAL_BYTES = 32_768
MAX_RESULT_METADATA_BYTES = 8_192
# Milestone 2 Slice 7 bounded Developer patch limits (strictly <= workspace MAX_PATCH_BYTES).
MAX_RESULT_PATCH_BYTES = 65_536
MAX_PATCH_STATUS_LINES_COUNT = 256
MAX_PATCH_STATUS_LINE_BYTES = 1_024
MAX_PATCH_STATUS_LINES_TOTAL_BYTES = 8_192
MAX_PATCH_EVENT_SUMMARY_BYTES = 1_024
MAX_PATCH_EVENT_ACTOR_BYTES = 256
MAX_PATCH_EVENT_PAYLOAD_BYTES = 16_384
MAX_PATCH_REVERT_REASON_BYTES = 1_024
MAX_PATCH_REVERT_PAYLOAD_BYTES = 16_384
# Milestone 2 Slice 8 bounded worktree diff & retry feedback limits (UTF-8 bytes).
MAX_REVIEW_DIFF_BYTES = 16_384
MAX_REVIEW_DIFF_FILES_COUNT = 64
MAX_REVIEW_DIFF_FILE_PATH_BYTES = 512
MAX_REVIEW_DIFF_FILES_TOTAL_BYTES = 8_192
MAX_RETRY_REVIEW_FEEDBACK_BYTES = 8_192
MAX_RETRY_VERIFICATION_FEEDBACK_BYTES = 12_288

# Milestone 2 Slice 5 deterministic verification payload limits, in UTF-8 bytes.
MAX_VERIFICATION_CHECKS_COUNT = 16
MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES = 4_096
MAX_VERIFICATION_SUMMARY_BYTES = 2_048
MAX_VERIFICATION_MESSAGE_BYTES = 1_024
MAX_VERIFICATION_PAYLOAD_BYTES = 32_768
_SHA256_LOWER_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_DIFF_MODE_LINE_RE = re.compile(r"^(?:old mode|new mode|new file mode|deleted file mode) [0-7]{6}$")
_DIFF_INDEX_LINE_RE = re.compile(r"^index [0-9a-fA-F]+\.\.[0-9a-fA-F]+(?: [0-7]{6})?$")
_DIFF_SIMILARITY_RE = re.compile(r"^(?:similarity|dissimilarity) index \d{1,3}%$")


def _utf8_byte_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _json_scalar_bytes(value: Any, field_name: str, remaining: int) -> int:
    if value is None:
        return 4  # null
    if isinstance(value, bool):
        return 4 if value else 5  # true / false
    if isinstance(value, str):
        # Every code point occupies >= 1 UTF-8 byte, plus 2 surrounding quotes.
        if len(value) + 2 > remaining:
            return remaining + 1
        return _utf8_byte_len(json.dumps(value, ensure_ascii=False))
    if isinstance(value, (int, float)):
        try:
            return _utf8_byte_len(json.dumps(value, allow_nan=True))
        except ValueError:
            # Exceeds Python's integer-to-string digit ceiling (>4300 digits).
            return remaining + 1
    raise ValueError(f"{field_name} must be JSON-serializable.")


def _json_key_bytes(key: Any, field_name: str, remaining: int) -> int:
    if isinstance(key, str):
        return _json_scalar_bytes(key, field_name, remaining)
    if key is None:
        return 6  # "null"
    if isinstance(key, bool):
        return 6 if key else 7  # "true" / "false"
    if isinstance(key, (int, float)):
        try:
            return _utf8_byte_len(json.dumps(str(key), ensure_ascii=False))
        except ValueError:
            return remaining + 1
    raise ValueError(f"{field_name} must be JSON-serializable.")


def _check_json_bytes_bounded(
    value: Any,
    field_name: str,
    max_bytes: int,
    *,
    _seen: set[int] | None = None,
) -> int:
    """Measure compact UTF-8 JSON bytes and stop as soon as ``max_bytes`` is exceeded."""
    seen = _seen if _seen is not None else set()
    total = 0

    def _add(amount: int) -> None:
        nonlocal total
        total += amount
        if total > max_bytes:
            raise ValueError(f"{field_name} exceeds limit: >{max_bytes} UTF-8 bytes.")

    def _walk(node: Any) -> None:
        if node is None or isinstance(node, (bool, str, int, float)):
            _add(_json_scalar_bytes(node, field_name, max_bytes - total))
            return
        if isinstance(node, (list, tuple)):
            obj_id = id(node)
            if obj_id in seen:
                raise ValueError(f"{field_name} must be JSON-serializable.")
            if len(seen) >= 64:
                raise ValueError(f"{field_name} exceeds maximum nesting depth (64).")
            seen.add(obj_id)
            try:
                _add(2)  # []
                for idx, item in enumerate(node):
                    if idx > 0:
                        _add(1)  # ,
                    _walk(item)
            finally:
                seen.discard(obj_id)
            return
        if isinstance(node, dict):
            obj_id = id(node)
            if obj_id in seen:
                raise ValueError(f"{field_name} must be JSON-serializable.")
            if len(seen) >= 64:
                raise ValueError(f"{field_name} exceeds maximum nesting depth (64).")
            seen.add(obj_id)
            try:
                _add(2)  # {}
                for idx, (key, val) in enumerate(node.items()):
                    if idx > 0:
                        _add(1)  # ,
                    _add(_json_key_bytes(key, field_name, max_bytes - total))
                    _add(1)  # :
                    _walk(val)
            finally:
                seen.discard(obj_id)
            return
        raise ValueError(f"{field_name} must be JSON-serializable.")

    _walk(value)
    return total


def _check_json_bytes(value: Any, field_name: str, max_bytes: int) -> Any:
    _check_json_bytes_bounded(value, field_name, max_bytes)
    return value


def _check_findings_total_bytes(findings: list[ReviewFinding]) -> list[ReviewFinding]:
    if len(findings) > MAX_RESULT_FINDINGS_COUNT:
        raise ValueError(
            f"findings count exceeds limit: {len(findings)} > max {MAX_RESULT_FINDINGS_COUNT}."
        )
    total = 2  # []
    for idx, item in enumerate(findings):
        if idx > 0:
            total += 1  # ,
        if total > MAX_RESULT_FINDINGS_TOTAL_BYTES:
            raise ValueError(
                f"findings total exceeds limit: >{MAX_RESULT_FINDINGS_TOTAL_BYTES} UTF-8 bytes."
            )
        total += _check_json_bytes_bounded(
            item.model_dump(mode="json"),
            "findings total",
            MAX_RESULT_FINDINGS_TOTAL_BYTES - total,
        )
    return findings


def _check_text_bytes(value: str, field_name: str, max_bytes: int) -> str:
    size = _utf8_byte_len(value)
    if size > max_bytes:
        raise ValueError(f"{field_name} exceeds limit: {size} UTF-8 bytes > max {max_bytes} bytes.")
    return value


def _check_str_list_bytes(
    items: list[str],
    field_name: str,
    *,
    max_count: int,
    max_item_bytes: int,
    max_total_bytes: int,
) -> list[str]:
    if len(items) > max_count:
        raise ValueError(f"{field_name} count exceeds limit: {len(items)} > max {max_count}.")
    total = 0
    for idx, item in enumerate(items):
        size = _utf8_byte_len(item)
        if size > max_item_bytes:
            raise ValueError(
                f"{field_name}[{idx}] exceeds limit: "
                f"{size} UTF-8 bytes > max {max_item_bytes} bytes."
            )
        total += size
    if total > max_total_bytes:
        raise ValueError(
            f"{field_name} total exceeds limit: {total} UTF-8 bytes > max {max_total_bytes} bytes."
        )
    return items


def format_validation_error(exc: ValidationError) -> str:
    """Format Pydantic validation errors as concise ``loc: msg`` text without input values."""
    parts: list[str] = []
    for err in exc.errors(include_input=False, include_url=False):
        loc = ".".join(str(item) for item in err.get("loc", ())) or "<root>"
        parts.append(f"{loc}: {err.get('msg', 'invalid value')}")
    return "; ".join(parts)


def validate_provider_request_limits(request: ProviderRequest) -> None:
    """Enforce UTF-8 byte limits on a ``ProviderRequest`` (including ``model_construct``)."""
    _check_text_bytes(request.prompt, "prompt", MAX_REQUEST_PROMPT_BYTES)
    if request.system_instruction is not None:
        _check_text_bytes(
            request.system_instruction,
            "system_instruction",
            MAX_REQUEST_SYSTEM_INSTRUCTION_BYTES,
        )
    _check_str_list_bytes(
        request.context_artifacts,
        "context_artifacts",
        max_count=MAX_REQUEST_CONTEXT_ARTIFACTS_COUNT,
        max_item_bytes=MAX_REQUEST_CONTEXT_ARTIFACT_BYTES,
        max_total_bytes=MAX_REQUEST_CONTEXT_ARTIFACTS_TOTAL_BYTES,
    )
    if not isinstance(request.metadata, dict):
        raise ValueError("metadata must be a JSON object.")
    _check_json_bytes(request.metadata, "metadata", MAX_REQUEST_METADATA_BYTES)


def _compute_utf8_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_diff_rel_path(rel_path: str, *, line_no: int, label: str) -> None:
    if not rel_path:
        raise ValueError(f"Unified diff line {line_no}: empty {label} path.")
    if rel_path.startswith(('"', "'")):
        raise ValueError(f"Unified diff line {line_no}: quoted {label} path is not allowed.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in rel_path):
        raise ValueError(
            f"Unified diff line {line_no}: control character in {label} path is not allowed."
        )
    if rel_path.startswith(("/", "\\")) or _DRIVE_PREFIX_RE.match(rel_path) or "\\" in rel_path:
        raise ValueError(f"Unified diff line {line_no}: unsafe absolute/backslash {label} path.")
    segments = rel_path.split("/")
    for seg in segments:
        if seg in {"", ".", ".."} or seg.lower() == ".git":
            raise ValueError(f"Unified diff line {line_no}: forbidden segment in {label} path.")


def _validate_diff_header_path(
    raw_value: str,
    *,
    prefix: str,
    allow_dev_null: bool,
    line_no: int,
    label: str,
) -> str:
    path_part = raw_value.split("\t", 1)[0]
    if path_part == "/dev/null":
        if not allow_dev_null:
            raise ValueError(f"Unified diff line {line_no}: /dev/null not allowed for {label}.")
        return path_part
    if path_part.startswith(('"', "'")):
        raise ValueError(f"Unified diff line {line_no}: quoted {label} path is not allowed.")
    rel = path_part[len(prefix) :] if path_part.startswith(prefix) else path_part
    _validate_diff_rel_path(rel, line_no=line_no, label=label)
    return path_part


def _validate_diff_git_header(rest: str, *, line_no: int) -> None:
    if rest.count(" b/") == 1:
        left, right = rest.split(" b/", 1)
        if not left.startswith("a/"):
            raise ValueError(f"Unified diff line {line_no}: invalid diff --git source path.")
        _validate_diff_rel_path(left[2:], line_no=line_no, label="diff --git source")
        _validate_diff_rel_path(right, line_no=line_no, label="diff --git target")
        return
    parts = rest.split(" ")
    if len(parts) != 2 or not parts[0].startswith("a/") or not parts[1].startswith("b/"):
        raise ValueError(f"Unified diff line {line_no}: malformed diff --git header.")
    _validate_diff_rel_path(parts[0][2:], line_no=line_no, label="diff --git source")
    _validate_diff_rel_path(parts[1][2:], line_no=line_no, label="diff --git target")


def validate_unified_diff(diff: str) -> None:
    """Validate that ``diff`` is a bounded, safe, non-binary unified text diff.

    Pure Python structural validation (zero Git or subprocess dependencies).
    Preserves exact input bytes; callers should pass validated patches through
    ``GitWorktreeManager.apply_check()`` and SHA-256-verified ``apply()``.
    """
    if not isinstance(diff, str):
        raise ValueError("unified_diff must be a string.")
    if not diff.strip():
        raise ValueError("unified_diff must not be empty.")
    if "\x00" in diff:
        raise ValueError("unified_diff must not contain NUL bytes.")
    _check_text_bytes(diff, "unified_diff", MAX_RESULT_PATCH_BYTES)

    lines = diff.split("\n")
    if diff.endswith("\n") and lines and lines[-1] == "":
        lines.pop()

    idx = 0
    total = len(lines)
    hunk_count = 0

    def _strip_cr(line: str) -> str:
        return line[:-1] if line.endswith("\r") else line

    while idx < total:
        line_no = idx + 1
        line = _strip_cr(lines[idx])

        if line.startswith("GIT binary patch") or line.startswith("Binary files "):
            raise ValueError(f"Unified diff line {line_no}: binary patches are not supported.")

        if line.startswith("diff --git "):
            _validate_diff_git_header(line[len("diff --git ") :], line_no=line_no)
            idx += 1
            # Consume optional git extended metadata lines before '--- '.
            while idx < total:
                meta_no = idx + 1
                meta = _strip_cr(lines[idx])
                if meta.startswith("GIT binary patch") or meta.startswith("Binary files "):
                    raise ValueError(
                        f"Unified diff line {meta_no}: binary patches are not supported."
                    )
                if meta.startswith("--- "):
                    break
                if (
                    _DIFF_MODE_LINE_RE.match(meta)
                    or _DIFF_INDEX_LINE_RE.match(meta)
                    or _DIFF_SIMILARITY_RE.match(meta)
                ):
                    idx += 1
                    continue
                if meta.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
                    rel_part = meta.split(" ", 2)[2]
                    _validate_diff_rel_path(rel_part, line_no=meta_no, label="git metadata")
                    idx += 1
                    continue
                raise ValueError(
                    f"Unified diff line {meta_no}: expected '--- ' file header after diff --git."
                )
            if idx >= total:
                raise ValueError(
                    f"Unified diff line {line_no}: diff --git header is missing "
                    "'--- '/'+++ ' hunks."
                )
            line_no = idx + 1
            line = _strip_cr(lines[idx])

        if not line.startswith("--- "):
            raise ValueError(
                f"Unified diff line {line_no}: expected 'diff --git ' or '--- ' header."
            )
        old_path = _validate_diff_header_path(
            line[4:],
            prefix="a/",
            allow_dev_null=True,
            line_no=line_no,
            label="source",
        )
        idx += 1
        if idx >= total:
            raise ValueError(f"Unified diff line {line_no}: missing '+++ ' header after '--- '.")
        plus_line = _strip_cr(lines[idx])
        if not plus_line.startswith("+++ "):
            raise ValueError(f"Unified diff line {idx + 1}: expected '+++ ' header after '--- '.")
        new_path = _validate_diff_header_path(
            plus_line[4:],
            prefix="b/",
            allow_dev_null=True,
            line_no=idx + 1,
            label="target",
        )
        if old_path == "/dev/null" and new_path == "/dev/null":
            raise ValueError(
                f"Unified diff line {idx + 1}: both source and target paths cannot be /dev/null."
            )
        idx += 1

        file_hunks = 0
        while idx < total:
            hunk_line = _strip_cr(lines[idx])
            if hunk_line.startswith(("diff --git ", "--- ")):
                break
            match = _HUNK_HEADER_RE.match(hunk_line)
            if match is None:
                raise ValueError(
                    f"Unified diff line {idx + 1}: expected '@@ -old +new @@' hunk header."
                )
            old_remaining = int(match.group(2)) if match.group(2) is not None else 1
            new_remaining = int(match.group(4)) if match.group(4) is not None else 1
            idx += 1
            file_hunks += 1
            hunk_count += 1

            while old_remaining > 0 or new_remaining > 0:
                if idx >= total:
                    raise ValueError(
                        f"Unified diff ended unexpectedly inside hunk "
                        f"(remaining old={old_remaining}, new={new_remaining})."
                    )
                body_line = _strip_cr(lines[idx])
                if body_line.startswith(" "):
                    old_remaining -= 1
                    new_remaining -= 1
                elif body_line.startswith("-"):
                    old_remaining -= 1
                elif body_line.startswith("+"):
                    new_remaining -= 1
                elif body_line == "\\ No newline at end of file":
                    pass
                else:
                    raise ValueError(f"Unified diff line {idx + 1}: invalid hunk line prefix.")
                if old_remaining < 0 or new_remaining < 0:
                    raise ValueError(
                        f"Unified diff line {idx + 1}: hunk line count exceeds header declaration."
                    )
                idx += 1

            # Allow optional trailing '\ No newline at end of file' right after hunk completion.
            if idx < total and _strip_cr(lines[idx]) == "\\ No newline at end of file":
                idx += 1

        if file_hunks == 0:
            raise ValueError(f"Unified diff line {line_no}: file header has no hunks.")

    if hunk_count == 0:
        raise ValueError("unified_diff must contain at least one valid hunk.")


def extract_unified_diff_paths(diff: str) -> frozenset[str]:
    """Validate ``diff`` and return all normalized relative POSIX paths it references."""
    validate_unified_diff(diff)
    paths: set[str] = set()
    lines = diff.split("\n")
    if diff.endswith("\n") and lines and lines[-1] == "":
        lines.pop()

    def _strip_cr(line: str) -> str:
        return line[:-1] if line.endswith("\r") else line

    idx = 0
    total = len(lines)
    while idx < total:
        line = _strip_cr(lines[idx])
        if line.startswith("diff --git "):
            rest = line[len("diff --git ") :]
            if rest.count(" b/") == 1:
                left, right = rest.split(" b/", 1)
                paths.add(left[2:])
                paths.add(right)
            else:
                parts = rest.split(" ")
                paths.add(parts[0][2:])
                paths.add(parts[1][2:])
            idx += 1
            while idx < total:
                meta = _strip_cr(lines[idx])
                if meta.startswith("--- "):
                    break
                if meta.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
                    paths.add(meta.split(" ", 2)[2])
                idx += 1
            line = _strip_cr(lines[idx])

        old_part = line[4:].split("\t", 1)[0]
        if old_part != "/dev/null":
            paths.add(old_part[2:] if old_part.startswith("a/") else old_part)
        idx += 1
        new_part = _strip_cr(lines[idx])[4:].split("\t", 1)[0]
        if new_part != "/dev/null":
            paths.add(new_part[2:] if new_part.startswith("b/") else new_part)
        idx += 1

        while idx < total:
            hunk_line = _strip_cr(lines[idx])
            if hunk_line.startswith(("diff --git ", "--- ")):
                break
            match = _HUNK_HEADER_RE.match(hunk_line)
            if match is None:
                raise ValueError(
                    f"Unified diff line {idx + 1}: expected '@@ -old +new @@' hunk header."
                )
            old_rem = int(match.group(2)) if match.group(2) is not None else 1
            new_rem = int(match.group(4)) if match.group(4) is not None else 1
            idx += 1
            while old_rem > 0 or new_rem > 0:
                body = _strip_cr(lines[idx])
                if body.startswith(" "):
                    old_rem -= 1
                    new_rem -= 1
                elif body.startswith("-"):
                    old_rem -= 1
                elif body.startswith("+"):
                    new_rem -= 1
                idx += 1
            if idx < total and _strip_cr(lines[idx]) == "\\ No newline at end of file":
                idx += 1

    return frozenset(paths)


def validate_agent_result_limits(result: AgentResult) -> None:
    """Enforce UTF-8 byte limits on an ``AgentResult`` (including ``model_construct``)."""
    _check_text_bytes(result.summary, "summary", MAX_RESULT_SUMMARY_BYTES)
    _check_str_list_bytes(
        result.artifacts,
        "artifacts",
        max_count=MAX_RESULT_ARTIFACTS_COUNT,
        max_item_bytes=MAX_RESULT_ARTIFACT_BYTES,
        max_total_bytes=MAX_RESULT_ARTIFACTS_TOTAL_BYTES,
    )
    for idx, finding in enumerate(result.findings):
        _check_text_bytes(finding.location, f"findings[{idx}].location", MAX_FINDING_LOCATION_BYTES)
        _check_text_bytes(finding.message, f"findings[{idx}].message", MAX_FINDING_MESSAGE_BYTES)
        if finding.evidence is not None:
            _check_text_bytes(
                finding.evidence, f"findings[{idx}].evidence", MAX_FINDING_EVIDENCE_BYTES
            )
    _check_findings_total_bytes(result.findings)
    if result.proposed_patch is not None:
        if result.role != AgentRole.DEVELOPER:
            raise ValueError("proposed_patch is only allowed for role 'developer'.")
        if not isinstance(result.proposed_patch, ProposedPatch):
            raise ValueError("proposed_patch must be a ProposedPatch object.")
        if result.proposed_patch.format != "unified_diff":
            raise ValueError("proposed_patch.format must be 'unified_diff'.")
        validate_unified_diff(result.proposed_patch.unified_diff)
        if result.proposed_patch.sha256 is not None:
            if not isinstance(result.proposed_patch.sha256, str) or not _SHA256_LOWER_HEX_RE.match(
                result.proposed_patch.sha256
            ):
                raise ValueError(
                    "proposed_patch.sha256 must be a 64-character lowercase hex SHA-256."
                )
            expected_sha = _compute_utf8_sha256(result.proposed_patch.unified_diff)
            if not hmac.compare_digest(result.proposed_patch.sha256, expected_sha):
                raise ValueError(
                    "proposed_patch.sha256 does not match UTF-8 bytes of unified_diff."
                )
    if not isinstance(result.metadata, dict):
        raise ValueError("metadata must be a JSON object.")
    _check_json_bytes(result.metadata, "metadata", MAX_RESULT_METADATA_BYTES)


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class WorkflowState(StrEnum):
    """Finite workflow states managed by the deterministic orchestrator."""

    PENDING = "PENDING"
    PLANNING = "PLANNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    IMPLEMENTING = "IMPLEMENTING"
    REVIEWING = "REVIEWING"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class AgentRole(StrEnum):
    """Logical roles participating in an KERNO task lifecycle."""

    ORCHESTRATOR = "orchestrator"
    ARCHITECT = "architect"
    DEVELOPER = "developer"
    REVIEWER = "reviewer"
    VERIFIER = "verifier"
    HUMAN = "human"


class EventType(StrEnum):
    """Event types recorded in the append-only task event ledger."""

    TASK_CREATED = "task.created"
    STATE_TRANSITIONED = "task.state_transitioned"
    PROVIDER_REQUESTED = "provider.requested"
    PROVIDER_FAILED = "provider.failed"
    AGENT_RESULT_RECORDED = "agent.result_recorded"
    AGENT_RESULT_REJECTED = "agent.result_rejected"
    PATCH_APPLIED = "workspace.patch_applied"
    PATCH_REVERT_REQUESTED = "workspace.patch_revert_requested"
    PATCH_REVERTED = "workspace.patch_reverted"
    VERIFICATION_RECORDED = "verification.recorded"
    APPROVAL_GRANTED = "human.approval_granted"
    APPROVAL_REJECTED = "human.approval_rejected"
    TASK_FAILED = "task.failed"


class VerificationCheck(StrEnum):
    """Fixed allowlisted checks supported by the deterministic verification sandbox."""

    PYTEST = "pytest"
    RUFF_CHECK = "ruff_check"
    RUFF_FORMAT_CHECK = "ruff_format_check"


class VerificationCheckEvidence(BaseModel):
    """Bounded, immutable evidence record for one allowlisted verification check."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    check: VerificationCheck
    command: list[str] = Field(min_length=1)
    status: Literal["passed", "failed", "timed_out", "skipped"]
    exit_code: int | None
    passed: bool
    timed_out: bool
    duration_seconds: float = Field(ge=0.0)
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    message: str = Field(min_length=1)

    @field_validator("command")
    @classmethod
    def _validate_command_items(cls, value: list[str]) -> list[str]:
        for idx, item in enumerate(value):
            if not isinstance(item, str) or not item:
                raise ValueError(f"command[{idx}] must be a non-empty string.")
        return value

    @field_validator("stdout_excerpt")
    @classmethod
    def _validate_stdout_excerpt_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "stdout_excerpt", MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES)

    @field_validator("stderr_excerpt")
    @classmethod
    def _validate_stderr_excerpt_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "stderr_excerpt", MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES)

    @field_validator("message")
    @classmethod
    def _validate_message_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "message", MAX_VERIFICATION_MESSAGE_BYTES)

    @model_validator(mode="after")
    def _validate_status_consistency(self) -> VerificationCheckEvidence:
        if self.status == "passed":
            if not (self.passed is True and self.exit_code == 0 and self.timed_out is False):
                raise ValueError(
                    "status='passed' requires passed=True, exit_code=0, and timed_out=False."
                )
        elif self.status == "timed_out":
            if not (self.timed_out is True and self.exit_code is None and self.passed is False):
                raise ValueError(
                    "status='timed_out' requires timed_out=True, exit_code=None, and passed=False."
                )
        elif self.status == "skipped":
            if not (self.exit_code is None and self.passed is False and self.timed_out is False):
                raise ValueError(
                    "status='skipped' requires exit_code=None, passed=False, and timed_out=False."
                )
        elif self.status == "failed" and not (
            self.passed is False and self.timed_out is False and self.exit_code != 0
        ):
            raise ValueError(
                "status='failed' requires passed=False, timed_out=False, and exit_code!=0."
            )
        return self


class VerificationResultPayload(BaseModel):
    """Immutable event payload recording one deterministic verification suite run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    verification_id: str = Field(min_length=1)
    image: str = Field(min_length=1)
    user: str = Field(min_length=3)
    worktree_branch: str = Field(min_length=1)
    head_commit: str | None = None
    worktree_fingerprint: str | None = None
    worktree_ignored_policy: Literal["included"] | None = None
    passed: bool
    timed_out: bool
    total_duration_seconds: float = Field(ge=0.0)
    checks: list[VerificationCheckEvidence] = Field(
        min_length=1,
        max_length=MAX_VERIFICATION_CHECKS_COUNT,
    )
    summary: str = Field(min_length=1)

    @field_validator("summary")
    @classmethod
    def _validate_summary_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "summary", MAX_VERIFICATION_SUMMARY_BYTES)

    @field_validator("worktree_fingerprint")
    @classmethod
    def _validate_worktree_fingerprint(cls, value: str | None) -> str | None:
        if value is not None and not _SHA256_LOWER_HEX_RE.match(value):
            raise ValueError("worktree_fingerprint must be a 64-character lowercase hex SHA-256.")
        return value

    @model_validator(mode="after")
    def _validate_aggregate_flags(self) -> VerificationResultPayload:
        if (self.worktree_fingerprint is None) != (self.worktree_ignored_policy is None):
            raise ValueError(
                "worktree_fingerprint and worktree_ignored_policy must either both be set or "
                "both be None."
            )
        expected_passed = all(c.status == "passed" for c in self.checks)
        if self.passed != expected_passed:
            raise ValueError(
                f"passed ({self.passed}) must match all checks having status='passed' "
                f"({expected_passed})."
            )
        expected_timed_out = any(c.timed_out for c in self.checks)
        if self.timed_out != expected_timed_out:
            raise ValueError(
                f"timed_out ({self.timed_out}) must match any check having timed_out=True "
                f"({expected_timed_out})."
            )
        return self


def validate_verification_payload_limits(payload: VerificationResultPayload) -> None:
    """Enforce UTF-8 byte limits on a ``VerificationResultPayload``."""
    _check_text_bytes(payload.summary, "summary", MAX_VERIFICATION_SUMMARY_BYTES)
    if len(payload.checks) == 0:
        raise ValueError("checks must contain at least one verification check.")
    if len(payload.checks) > MAX_VERIFICATION_CHECKS_COUNT:
        raise ValueError(
            f"checks count exceeds limit: {len(payload.checks)} > max "
            f"{MAX_VERIFICATION_CHECKS_COUNT}."
        )
    for idx, check in enumerate(payload.checks):
        _check_text_bytes(
            check.stdout_excerpt,
            f"checks[{idx}].stdout_excerpt",
            MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES,
        )
        _check_text_bytes(
            check.stderr_excerpt,
            f"checks[{idx}].stderr_excerpt",
            MAX_VERIFICATION_OUTPUT_EXCERPT_BYTES,
        )
        _check_text_bytes(
            check.message,
            f"checks[{idx}].message",
            MAX_VERIFICATION_MESSAGE_BYTES,
        )
    _check_json_bytes_bounded(
        payload.model_dump(mode="json"),
        "verification payload",
        MAX_VERIFICATION_PAYLOAD_BYTES,
    )


class ResultStatus(StrEnum):
    """Normalized outcomes returned by an agent step."""

    SUCCESS = "success"
    CHANGES_REQUESTED = "changes_requested"
    BLOCKED = "blocked"
    FAILED = "failed"


class ReviewFinding(BaseModel):
    """Structured review or verification finding produced by an inspector."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    severity: Literal["low", "medium", "high", "critical"]
    location: str = Field(min_length=1)
    message: str = Field(min_length=1)
    evidence: str | None = None

    @field_validator("location")
    @classmethod
    def _validate_location_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "location", MAX_FINDING_LOCATION_BYTES)

    @field_validator("message")
    @classmethod
    def _validate_message_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "message", MAX_FINDING_MESSAGE_BYTES)

    @field_validator("evidence")
    @classmethod
    def _validate_evidence_bytes(cls, value: str | None) -> str | None:
        if value is not None:
            return _check_text_bytes(value, "evidence", MAX_FINDING_EVIDENCE_BYTES)
        return value


class TokenUsage(BaseModel):
    """Token accounting metadata reported by a provider adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)

    @property
    def total_tokens(self) -> int:
        """Return total input + output tokens."""
        return self.input_tokens + self.output_tokens


class ProviderFailureMetadata(BaseModel):
    """Structured failure details recorded when a provider invocation fails."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    error_type: str = Field(min_length=1)
    message: str = Field(min_length=1)
    retryable: bool = False
    error_code: str = Field(default="provider_error", min_length=1)
    status_code: int | None = None
    attempts: int = Field(default=1, ge=0)


class ProviderConnectivityReport(BaseModel):
    """Diagnostic report separating config validation from live API connectivity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_name: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    config_valid: bool
    live_checked: bool
    live_connected: bool | None = None
    status: Literal[
        "ok",
        "config_only",
        "config_invalid",
        "auth_failed",
        "connection_failed",
        "timeout",
        "cancelled",
    ]
    message: str = Field(min_length=1)
    latency_ms: float | None = Field(default=None, ge=0.0)


class ProposedPatch(BaseModel):
    """Bounded, validated unified text diff carried by a Developer AgentResult."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    format: Literal["unified_diff"] = "unified_diff"
    unified_diff: str = Field(min_length=1)
    sha256: str | None = None

    @field_validator("unified_diff")
    @classmethod
    def _validate_diff(cls, value: str) -> str:
        validate_unified_diff(value)
        return value

    @field_validator("sha256")
    @classmethod
    def _validate_sha256(cls, value: str | None) -> str | None:
        if value is not None and not _SHA256_LOWER_HEX_RE.match(value):
            raise ValueError("sha256 must be a 64-character lowercase hex SHA-256.")
        return value

    @model_validator(mode="after")
    def _validate_digest_matches(self) -> ProposedPatch:
        if self.sha256 is not None:
            actual = self.compute_sha256()
            if not hmac.compare_digest(self.sha256, actual):
                raise ValueError("sha256 does not match UTF-8 bytes of unified_diff.")
        return self

    def compute_sha256(self) -> str:
        """Return lowercase hex SHA-256 over the exact UTF-8 bytes of ``unified_diff``."""
        return _compute_utf8_sha256(self.unified_diff)


class PatchAppliedPayload(BaseModel):
    """Immutable event payload recording explicit patch application to a task worktree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_event_id: str = Field(min_length=1)
    source_request_id: str | None = None
    patch_sha256: str
    patch_bytes: int = Field(gt=0, le=MAX_RESULT_PATCH_BYTES)
    worktree_branch: str = Field(min_length=1)
    base_commit: str = Field(min_length=1)
    worktree_fingerprint: str
    worktree_ignored_policy: Literal["included"] = "included"
    status_lines: list[str] = Field(default_factory=list)
    checked: Literal[True] = True
    applied: Literal[True] = True
    requested_by: str = Field(default="human", min_length=1)
    summary: str = Field(min_length=1)

    @field_validator("patch_sha256", "worktree_fingerprint")
    @classmethod
    def _validate_hex_digest(cls, value: str) -> str:
        if not _SHA256_LOWER_HEX_RE.match(value):
            raise ValueError("Expected a 64-character lowercase hex SHA-256 digest.")
        return value

    @field_validator("status_lines")
    @classmethod
    def _validate_status_lines_bytes(cls, value: list[str]) -> list[str]:
        return _check_str_list_bytes(
            value,
            "status_lines",
            max_count=MAX_PATCH_STATUS_LINES_COUNT,
            max_item_bytes=MAX_PATCH_STATUS_LINE_BYTES,
            max_total_bytes=MAX_PATCH_STATUS_LINES_TOTAL_BYTES,
        )

    @field_validator("requested_by")
    @classmethod
    def _validate_requested_by_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "requested_by", MAX_PATCH_EVENT_ACTOR_BYTES)

    @field_validator("summary")
    @classmethod
    def _validate_summary_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "summary", MAX_PATCH_EVENT_SUMMARY_BYTES)


def validate_patch_applied_payload_limits(payload: PatchAppliedPayload) -> None:
    """Enforce UTF-8 byte limits on a ``PatchAppliedPayload``."""
    _check_str_list_bytes(
        payload.status_lines,
        "status_lines",
        max_count=MAX_PATCH_STATUS_LINES_COUNT,
        max_item_bytes=MAX_PATCH_STATUS_LINE_BYTES,
        max_total_bytes=MAX_PATCH_STATUS_LINES_TOTAL_BYTES,
    )
    _check_text_bytes(payload.requested_by, "requested_by", MAX_PATCH_EVENT_ACTOR_BYTES)
    _check_text_bytes(payload.summary, "summary", MAX_PATCH_EVENT_SUMMARY_BYTES)
    _check_json_bytes_bounded(
        payload.model_dump(mode="json"),
        "patch applied payload",
        MAX_PATCH_EVENT_PAYLOAD_BYTES,
    )


class PatchRevertRequestedPayload(BaseModel):
    """Immutable intent event recorded before reversing an applied patch on retry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    patch_applied_event_id: str = Field(min_length=1)
    source_event_id: str = Field(min_length=1)
    source_request_id: str | None = None
    verification_event_id: str = Field(min_length=1)
    patch_sha256: str
    patch_bytes: int = Field(gt=0, le=MAX_RESULT_PATCH_BYTES)
    worktree_branch: str = Field(min_length=1)
    base_commit: str = Field(min_length=1)
    expected_worktree_fingerprint: str
    expected_preserved_ignored_fingerprint: str
    worktree_ignored_policy: Literal["included"] = "included"
    requested_by: str = Field(default="human", min_length=1)
    reason: str = ""
    summary: str = Field(min_length=1)

    @field_validator(
        "patch_sha256",
        "expected_worktree_fingerprint",
        "expected_preserved_ignored_fingerprint",
    )
    @classmethod
    def _validate_hex_digest(cls, value: str) -> str:
        if not _SHA256_LOWER_HEX_RE.match(value):
            raise ValueError("Expected a 64-character lowercase hex SHA-256 digest.")
        return value

    @field_validator("requested_by")
    @classmethod
    def _validate_requested_by_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "requested_by", MAX_PATCH_EVENT_ACTOR_BYTES)

    @field_validator("reason")
    @classmethod
    def _validate_reason_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "reason", MAX_PATCH_REVERT_REASON_BYTES)

    @field_validator("summary")
    @classmethod
    def _validate_summary_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "summary", MAX_PATCH_EVENT_SUMMARY_BYTES)


def validate_patch_revert_requested_payload_limits(payload: PatchRevertRequestedPayload) -> None:
    """Enforce UTF-8 byte limits on a ``PatchRevertRequestedPayload``."""
    _check_text_bytes(payload.requested_by, "requested_by", MAX_PATCH_EVENT_ACTOR_BYTES)
    _check_text_bytes(payload.reason, "reason", MAX_PATCH_REVERT_REASON_BYTES)
    _check_text_bytes(payload.summary, "summary", MAX_PATCH_EVENT_SUMMARY_BYTES)
    _check_json_bytes_bounded(
        payload.model_dump(mode="json"),
        "patch revert requested payload",
        MAX_PATCH_REVERT_PAYLOAD_BYTES,
    )


class PatchRevertedPayload(BaseModel):
    """Immutable completion event confirming an applied patch was reversed cleanly."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revert_requested_event_id: str = Field(min_length=1)
    patch_applied_event_id: str = Field(min_length=1)
    source_event_id: str = Field(min_length=1)
    source_request_id: str | None = None
    verification_event_id: str = Field(min_length=1)
    patch_sha256: str
    patch_bytes: int = Field(gt=0, le=MAX_RESULT_PATCH_BYTES)
    worktree_branch: str = Field(min_length=1)
    base_commit: str = Field(min_length=1)
    reverted_worktree_fingerprint: str
    preserved_ignored_fingerprint: str
    worktree_ignored_policy: Literal["included"] = "included"
    clean: Literal[True] = True
    requested_by: str = Field(default="human", min_length=1)
    reason: str = ""
    summary: str = Field(min_length=1)

    @field_validator(
        "patch_sha256",
        "reverted_worktree_fingerprint",
        "preserved_ignored_fingerprint",
    )
    @classmethod
    def _validate_hex_digest(cls, value: str) -> str:
        if not _SHA256_LOWER_HEX_RE.match(value):
            raise ValueError("Expected a 64-character lowercase hex SHA-256 digest.")
        return value

    @field_validator("requested_by")
    @classmethod
    def _validate_requested_by_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "requested_by", MAX_PATCH_EVENT_ACTOR_BYTES)

    @field_validator("reason")
    @classmethod
    def _validate_reason_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "reason", MAX_PATCH_REVERT_REASON_BYTES)

    @field_validator("summary")
    @classmethod
    def _validate_summary_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "summary", MAX_PATCH_EVENT_SUMMARY_BYTES)


def validate_patch_reverted_payload_limits(payload: PatchRevertedPayload) -> None:
    """Enforce UTF-8 byte limits on a ``PatchRevertedPayload``."""
    _check_text_bytes(payload.requested_by, "requested_by", MAX_PATCH_EVENT_ACTOR_BYTES)
    _check_text_bytes(payload.reason, "reason", MAX_PATCH_REVERT_REASON_BYTES)
    _check_text_bytes(payload.summary, "summary", MAX_PATCH_EVENT_SUMMARY_BYTES)
    _check_json_bytes_bounded(
        payload.model_dump(mode="json"),
        "patch reverted payload",
        MAX_PATCH_REVERT_PAYLOAD_BYTES,
    )


class WorktreeDiffContext(BaseModel):
    """Plain validated worktree diff data passed from CLI/workspace into Orchestrator."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    branch: str = Field(min_length=1, max_length=256)
    head_commit: str = Field(min_length=1, max_length=64)
    worktree_fingerprint: str
    worktree_ignored_policy: Literal["included"] = "included"
    diff_text: str = ""
    truncated: bool = False
    untracked_files: list[str] = Field(default_factory=list)
    untracked_truncated: bool = False

    @field_validator("worktree_fingerprint")
    @classmethod
    def _validate_worktree_fingerprint(cls, value: str) -> str:
        if not _SHA256_LOWER_HEX_RE.match(value):
            raise ValueError("worktree_fingerprint must be a 64-character lowercase hex SHA-256.")
        return value

    @field_validator("diff_text")
    @classmethod
    def _validate_diff_text_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "diff_text", MAX_REVIEW_DIFF_BYTES)

    @field_validator("untracked_files")
    @classmethod
    def _validate_untracked_files_bytes(cls, value: list[str]) -> list[str]:
        return _check_str_list_bytes(
            value,
            "untracked_files",
            max_count=MAX_REVIEW_DIFF_FILES_COUNT,
            max_item_bytes=MAX_REVIEW_DIFF_FILE_PATH_BYTES,
            max_total_bytes=MAX_REVIEW_DIFF_FILES_TOTAL_BYTES,
        )


def validate_worktree_diff_context_limits(context: WorktreeDiffContext) -> None:
    """Enforce UTF-8 byte limits on a ``WorktreeDiffContext`` (including ``model_construct``)."""
    _check_text_bytes(context.diff_text, "diff_text", MAX_REVIEW_DIFF_BYTES)
    _check_str_list_bytes(
        context.untracked_files,
        "untracked_files",
        max_count=MAX_REVIEW_DIFF_FILES_COUNT,
        max_item_bytes=MAX_REVIEW_DIFF_FILE_PATH_BYTES,
        max_total_bytes=MAX_REVIEW_DIFF_FILES_TOTAL_BYTES,
    )
    if not _SHA256_LOWER_HEX_RE.match(context.worktree_fingerprint):
        raise ValueError("worktree_fingerprint must be a 64-character lowercase hex SHA-256.")


class AgentResult(BaseModel):
    """Untrusted structured output from an agent step, validated at the boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: AgentRole
    status: ResultStatus
    summary: str = Field(min_length=1)
    artifacts: list[str] = Field(default_factory=list)
    findings: list[ReviewFinding] = Field(default_factory=list)
    proposed_patch: ProposedPatch | None = None
    recommended_next_state: WorkflowState | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("summary")
    @classmethod
    def _validate_summary_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "summary", MAX_RESULT_SUMMARY_BYTES)

    @field_validator("artifacts")
    @classmethod
    def _validate_artifacts_bytes(cls, value: list[str]) -> list[str]:
        return _check_str_list_bytes(
            value,
            "artifacts",
            max_count=MAX_RESULT_ARTIFACTS_COUNT,
            max_item_bytes=MAX_RESULT_ARTIFACT_BYTES,
            max_total_bytes=MAX_RESULT_ARTIFACTS_TOTAL_BYTES,
        )

    @field_validator("findings")
    @classmethod
    def _validate_findings_bytes(cls, value: list[ReviewFinding]) -> list[ReviewFinding]:
        return _check_findings_total_bytes(value)

    @field_validator("metadata")
    @classmethod
    def _validate_result_metadata_bytes(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _check_json_bytes(value, "metadata", MAX_RESULT_METADATA_BYTES)

    @model_validator(mode="after")
    def _validate_patch_role(self) -> AgentResult:
        if self.proposed_patch is not None and self.role != AgentRole.DEVELOPER:
            raise ValueError("proposed_patch is only allowed for role 'developer'.")
        return self


class ProviderRequest(BaseModel):
    """Normalized vendor-neutral request sent to a ProviderAdapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    role: AgentRole
    prompt: str = Field(min_length=1)
    system_instruction: str | None = None
    context_artifacts: list[str] = Field(default_factory=list)
    max_output_tokens: int = Field(default=2048, ge=1)
    timeout_seconds: float | None = Field(default=None, gt=0.0, le=3600.0)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("prompt")
    @classmethod
    def _validate_prompt_bytes(cls, value: str) -> str:
        return _check_text_bytes(value, "prompt", MAX_REQUEST_PROMPT_BYTES)

    @field_validator("system_instruction")
    @classmethod
    def _validate_system_instruction_bytes(cls, value: str | None) -> str | None:
        if value is not None:
            return _check_text_bytes(
                value, "system_instruction", MAX_REQUEST_SYSTEM_INSTRUCTION_BYTES
            )
        return value

    @field_validator("context_artifacts")
    @classmethod
    def _validate_context_artifacts_bytes(cls, value: list[str]) -> list[str]:
        return _check_str_list_bytes(
            value,
            "context_artifacts",
            max_count=MAX_REQUEST_CONTEXT_ARTIFACTS_COUNT,
            max_item_bytes=MAX_REQUEST_CONTEXT_ARTIFACT_BYTES,
            max_total_bytes=MAX_REQUEST_CONTEXT_ARTIFACTS_TOTAL_BYTES,
        )

    @field_validator("metadata")
    @classmethod
    def _validate_request_metadata_bytes(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _check_json_bytes(value, "metadata", MAX_REQUEST_METADATA_BYTES)


class ProviderResponse(BaseModel):
    """Normalized vendor-neutral response emitted by a ProviderAdapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str = Field(min_length=1)
    provider_name: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    agent_result: AgentResult
    usage: TokenUsage | None = None
    raw_response_id: str | None = None
    latency_ms: float = Field(default=0.0, ge=0.0)
    failure: ProviderFailureMetadata | None = None


class TaskRecord(BaseModel):
    """Current materialized state projection of an KERNO task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1)
    state: WorkflowState = WorkflowState.PENDING
    retry_count: int = Field(default=0, ge=0)
    max_retries: int = Field(default=3, ge=0, le=20)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TaskEvent(BaseModel):
    """Immutable append-only event record in the task audit log."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sequence_id: int | None = Field(default=None, ge=1)
    event_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    event_type: EventType
    from_state: WorkflowState | None = None
    to_state: WorkflowState | None = None
    actor: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class IntegrityIssue(BaseModel):
    """Structured mismatch detected during read-only projection reconciliation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=1)
    field: str = Field(min_length=1)
    message: str = Field(min_length=1)
    expected: str | None = None
    actual: str | None = None
    event_id: str | None = None
    sequence_id: int | None = None


class TaskIntegrityReport(BaseModel):
    """Read-only comparison of a task projection against its append-only event log."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str = Field(min_length=1)
    healthy: bool
    event_count: int = Field(ge=0)
    stored_state: WorkflowState
    derived_state: WorkflowState | None = None
    stored_retry_count: int = Field(ge=0)
    derived_retry_count: int | None = None
    issues: list[IntegrityIssue] = Field(default_factory=list)


class StoreIntegrityReport(BaseModel):
    """Aggregate read-only integrity report across all tasks in a store."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    healthy: bool
    checked_tasks: int = Field(ge=0)
    healthy_tasks: int = Field(ge=0)
    corrupted_tasks: int = Field(ge=0)
    reports: list[TaskIntegrityReport] = Field(default_factory=list)
