"""Secret redaction utilities for logs, events, errors, and configuration.

Note on pattern-based redaction limitations:
Regex and key-name heuristics scrub recognized vendor key prefixes, HTTP bearer/
basic credentials, URL userinfo passwords, and common credential fields. They
cannot detect arbitrary high-entropy secrets lacking known structure, split or
encoded payloads, or novel key names. True secret safety therefore relies on
architectural secret isolation (never exposing credentials to untrusted prompts
or sandboxes) with pattern redaction serving as defense-in-depth.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

from pydantic import SecretStr

REDACTED = "[REDACTED]"

_TOKEN_PREFIX_PATTERN = re.compile(
    r"(?:"
    r"sk-ant-[A-Za-z0-9_-]{12,}|"
    r"sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{16,}|"
    r"AIza[0-9A-Za-z_-]{20,}|"
    r"AQ\.[0-9A-Za-z_-]{16,}|"
    r"AQ-[0-9A-Za-z_-]{16,}|"
    r"gh[pousr]_[A-Za-z0-9]{16,}"
    r")"
)

_BEARER_OR_BASIC_PATTERN = re.compile(r"(?i)(\b(?:Bearer|Basic)\s+)([A-Za-z0-9._\-+/=]{8,})")
_URL_USERINFO_PATTERN = re.compile(r"(?i)(https?://[^:\s/@]+:)([^@\s/]+)(@)")
_QUOTED_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b((?:[a-z0-9_-]*[-_])?(?:api[-_]?key|secret|access[-_]?token|refresh[-_]?token|"
    r"oauth[-_]?token|id[-_]?token|auth[-_]?token|bearer[-_]?token|session[-_]?token|"
    r"password|passwd|credential|private[-_]?key|x[-_]goog[-_]api[-_]key|x[-_]api[-_]key))\b"
    r"(['\"]?\s*[:=]\s*)"
    r"(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|([^\s'\",;}{]+))"
)

_SENSITIVE_KEY_PATTERN = re.compile(
    r"(?i)(?:^|[_-])"
    r"(?:api_?key|secret|client_secret|signing_key|encryption_key|master_key|"
    r"access_token|refresh_token|oauth_token|id_token|bearer_token|session_token|"
    r"auth_token|token|password|passwd|credential|credentials|private_key|"
    r"authorization|x_goog_api_key|x_api_key|cookie|set_cookie)"
    r"(?:$|[_-])"
)
_SAFE_TOKEN_COUNTER_KEYS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "max_output_tokens",
        "max_total_tokens",
        "cached_tokens",
    }
)


_UNTRUSTED_TAG_NAME = "untrusted_input"
_UNTRUSTED_TAG_PATTERN = re.compile(
    r"(?is)(?P<open><|&#0*60;?|&#[xX]0*3[cC];?)"
    r"\s*(?:/|&#0*47;?|&#[xX]0*2[fF];?)?\s*"
    r"untrusted_input\b"
)


def escape_untrusted_input(text: str) -> str:
    """Escape embedded ``<untrusted_input>`` / ``</untrusted_input>`` tag variants.

    Neutralizes mixed-case, whitespace, and numeric HTML-entity variants (e.g.
    ``</UNTRUSTED_INPUT>``, ``< / untrusted_input >``, ``</\\tuntrusted_input\\n>``,
    ``&#60;/untrusted_input&#62;``, ``&#x3c;&#x2f;untrusted_input>``) by replacing
    the leading opener with ``&lt;`` so untrusted content cannot terminate or
    imitate the outer wrapper while remaining readable and valid inside JSON.
    """
    return _UNTRUSTED_TAG_PATTERN.sub(
        lambda match: f"&lt;{match.group(0)[len(match.group('open')) :]}",
        text,
    )


def wrap_untrusted_input(content: str) -> str:
    """Escape embedded wrapper tags and enclose ``content`` in ``<untrusted_input>``."""
    safe_content = escape_untrusted_input(content)
    return f"<{_UNTRUSTED_TAG_NAME}>\n{safe_content}\n</{_UNTRUSTED_TAG_NAME}>"


def is_sensitive_key(key: str) -> bool:
    """Return True when a mapping key name denotes a secret or credential."""
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _SAFE_TOKEN_COUNTER_KEYS:
        return False
    return bool(_SENSITIVE_KEY_PATTERN.search(normalized))


def contains_secret_token(text: str) -> bool:
    """Return True if ``text`` matches a known provider/auth secret token prefix."""
    return bool(_TOKEN_PREFIX_PATTERN.search(text) or _URL_USERINFO_PATTERN.search(text))


def _replace_assignment(match: re.Match[str]) -> str:
    key_part = match.group(1)
    sep_part = match.group(2)
    if match.group(3) is not None:
        return f'{key_part}{sep_part}"{REDACTED}"'
    if match.group(4) is not None:
        return f"{key_part}{sep_part}'{REDACTED}'"
    return f"{key_part}{sep_part}{REDACTED}"


def redact_text(text: str) -> str:
    """Scrub credential patterns, bearer/basic headers, URL userinfo, and assignments."""
    scrubbed = _TOKEN_PREFIX_PATTERN.sub(REDACTED, text)
    scrubbed = _URL_USERINFO_PATTERN.sub(rf"\1{REDACTED}\3", scrubbed)
    scrubbed = _BEARER_OR_BASIC_PATTERN.sub(rf"\1{REDACTED}", scrubbed)
    scrubbed = _QUOTED_ASSIGNMENT_PATTERN.sub(_replace_assignment, scrubbed)
    return scrubbed


def redact_value(
    value: Any,
    *,
    text_redactor: Callable[[str], str] | None = None,
    _key_hint: str | None = None,
) -> Any:
    """Recursively redact secrets inside mappings, sequences, SecretStr, and strings."""
    if isinstance(value, SecretStr):
        return REDACTED
    if _key_hint is not None and is_sensitive_key(_key_hint):
        return REDACTED if value is not None else None
    if isinstance(value, str):
        if text_redactor is not None:
            return redact_text(text_redactor(value))
        return redact_text(value)
    if isinstance(value, dict):
        return {
            (redact_text(text_redactor(str(k))) if text_redactor is not None else str(k)): (
                redact_value(v, text_redactor=text_redactor, _key_hint=str(k))
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_value(item, text_redactor=text_redactor) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, text_redactor=text_redactor) for item in value)
    if isinstance(value, set):
        return {redact_value(item, text_redactor=text_redactor) for item in value}
    return value


class RedactingLogFilter(logging.Filter):
    """Logging filter scrubbing secret tokens from log messages and args."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact sensitive strings in ``record`` before formatting."""
        if isinstance(record.msg, str):
            formatted = record.getMessage()
            record.msg = redact_text(formatted)
            record.args = ()
        return True


def configure_logging(level: str = "INFO") -> logging.Logger:
    """Configure the ``kerno`` logger with secret redaction attached."""
    logger = logging.getLogger("kerno")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not any(isinstance(flt, RedactingLogFilter) for flt in logger.filters):
        logger.addFilter(RedactingLogFilter())
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.addFilter(RedactingLogFilter())
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
    return logger
