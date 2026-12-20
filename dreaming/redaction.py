"""High-confidence secret detection and redaction for exported/LLM-bound transcripts.

Only high-confidence patterns are matched (API key prefixes, private key blocks,
Authorization headers and secret-named assignments). Matched secret *values* are
replaced with ``[REDACTED]`` while keeping key names/context where possible. Counts
are returned so callers can report hits without ever printing the secret value.
"""

from __future__ import annotations

import re
import threading
from typing import Any

REPLACEMENT = "[REDACTED]"

PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)

TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    # OpenAI / Anthropic style API keys (including sk-ant-..., sk-proj-...).
    re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{12,}"),
    # GitHub tokens.
    re.compile(
        r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,})"
    ),
    # Slack tokens.
    re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{8,}"),
    # AWS access key ids.
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{12,}"),
)

AUTH_HEADER_RE = re.compile(
    r"(?i)(\bAuthorization\s*:\s*(?:Bearer|Basic|Token)\s+)([^\s'\"<>]+)"
)

_KEY_SUFFIX = r"(?:SECRET_ACCESS_KEY|API_KEY|AUTH_TOKEN|SECRET_KEY|TOKEN|SECRET|PASSWORD)"

QUOTED_ASSIGN_RE = re.compile(
    r"""(?i)(["'][A-Za-z0-9_]*?""" + _KEY_SUFFIX + r"""["']\s*:\s*)(?:"([^"\n]*)"|'([^'\n]*)')"""
)

ASSIGN_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_])((?:[A-Za-z0-9_]*_)?"""
    + _KEY_SUFFIX
    + r"""\b[ \t]*[:=][ \t]*)(?:"([^"\n]*)"|'([^'\n]*)'|([^\s,;'"#<>]+))"""
)


def _already_redacted(value: str) -> bool:
    stripped = value.strip()
    return stripped == "" or stripped == REPLACEMENT


def _sub_count(pattern: re.Pattern[str], text: str, repl) -> tuple[str, int]:
    hits = 0

    def wrapper(match: re.Match[str]) -> str:
        nonlocal hits
        replacement = repl(match)
        if replacement != match.group(0):
            hits += 1
        return replacement

    return pattern.sub(wrapper, text), hits


def _auth_header_repl(match: re.Match[str]) -> str:
    value = match.group(2)
    if _already_redacted(value):
        return match.group(0)
    return f"{match.group(1)}{REPLACEMENT}"


def _quoted_assign_repl(match: re.Match[str]) -> str:
    if match.group(2) is not None:
        value, quote = match.group(2), '"'
    else:
        value, quote = match.group(3), "'"
    if _already_redacted(value):
        return match.group(0)
    return f"{match.group(1)}{quote}{REPLACEMENT}{quote}"


def _assign_repl(match: re.Match[str]) -> str:
    if match.group(2) is not None:
        value, quote = match.group(2), '"'
    elif match.group(3) is not None:
        value, quote = match.group(3), "'"
    else:
        value, quote = match.group(4), ""
    if _already_redacted(value):
        return match.group(0)
    return f"{match.group(1)}{quote}{REPLACEMENT}{quote}"


def redact_text(text: str) -> tuple[str, int]:
    """Replace high-confidence secret values in ``text`` with ``[REDACTED]``.

    Returns ``(new_text, count)`` where ``count`` is the number of secret occurrences
    replaced. Never returns or logs the matched secret values.
    """
    if not text:
        return text, 0
    total = 0
    text, hits = _sub_count(PEM_PRIVATE_KEY_RE, text, lambda _m: REPLACEMENT)
    total += hits
    for pattern in TOKEN_PATTERNS:
        text, hits = _sub_count(pattern, text, lambda _m: REPLACEMENT)
        total += hits
    text, hits = _sub_count(AUTH_HEADER_RE, text, _auth_header_repl)
    total += hits
    text, hits = _sub_count(QUOTED_ASSIGN_RE, text, _quoted_assign_repl)
    total += hits
    text, hits = _sub_count(ASSIGN_RE, text, _assign_repl)
    total += hits
    return text, total


class RedactionTracker:
    """Thread-safe accumulator for in-memory redaction counts (never secret values)."""

    def __init__(self, enabled: bool = True):
        self.enabled = bool(enabled)
        self._lock = threading.Lock()
        self.occurrences = 0
        self.files: set[str] = set()

    def redact(self, text: str, *, source: str | None = None) -> tuple[str, int]:
        if not self.enabled or not text:
            return text, 0
        cleaned, hits = redact_text(text)
        if hits:
            with self._lock:
                self.occurrences += hits
                if source:
                    self.files.add(source)
        return cleaned, hits

    def as_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "occurrences": self.occurrences,
                "files": sorted(self.files),
            }
