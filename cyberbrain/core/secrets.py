# SPDX-License-Identifier: MPL-2.0

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from cyberbrain.core.errors import SensitiveDataError

# A placeholder exempts a match only when the credential *value* is a
# placeholder as a whole. A marker appearing inside a longer high-entropy
# value ("my-example-token-123456") is a real credential that happened to use
# a documentation-flavoured word, so it must still be detected and redacted.
_PLACEHOLDER_NORMALIZED = frozenset(
    {
        "redacted",
        "example",
        "placeholder",
        "yourapikey",
        "yourtoken",
        "changeme",
        "dummy",
        "fake",
        "none",
        "null",
    }
)
_PLACEHOLDER_PREFIXES = ("your", "replacewith", "changeme", "insertyour", "putyour")

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----", re.IGNORECASE),
    ),
    (
        "openai_api_key",
        re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    ),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    (
        "aws_access_key",
        re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    ),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b"),
    ),
    (
        "bearer_token",
        re.compile(r"\bAuthorization\s*:\s*Bearer\s+([A-Za-z0-9._~+/=-]{12,})", re.IGNORECASE),
    ),
    (
        "credential_assignment",
        re.compile(
            r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd)\s*[:=]\s*"
            r"['\"]?([^\s'\";,]{10,})",
            re.IGNORECASE,
        ),
    ),
    (
        "credential_url",
        re.compile(r"https?://[^\s/:@]+:([^\s/@]{6,})@[^\s]+", re.IGNORECASE),
    ),
)


def _match_value(match: re.Match[str]) -> str:
    """The credential value of a match: the capture group when one exists."""
    if match.lastindex:
        return match.group(1)
    return match.group(0)


@dataclass(frozen=True)
class SecretFinding:
    kind: str
    # Schema field the secret was found in (``topic``, ``entity_name`` ...);
    # a schema name, never a value, so findings stay safe to log.
    field: str | None = None


class SecretScanner:
    def scan(self, text: str) -> list[SecretFinding]:
        findings: list[SecretFinding] = []
        for kind, pattern in _PATTERNS:
            for match in pattern.finditer(text):
                if self._looks_like_placeholder(_match_value(match)):
                    continue
                findings.append(SecretFinding(kind=kind))
                break
        return findings

    def assert_safe(self, *texts: str | None) -> None:
        kinds: set[str] = set()
        for text in texts:
            if not text:
                continue
            kinds.update(finding.kind for finding in self.scan(str(text)))
        if kinds:
            joined = ", ".join(sorted(kinds))
            raise SensitiveDataError(f"sensitive data rejected before ingestion: {joined}")

    def scan_dict(
        self, mapping: Mapping[str, Any], fields: Iterable[str]
    ) -> list[SecretFinding]:
        """Scan only the named fields of a record mapping.

        Field names are schema names (``topic``, ``entity_name`` ...), never
        values, so findings stay safe to log. Non-string values are scanned
        via ``repr`` so containers (``keywords``, ``context``) are covered.
        """
        findings: list[SecretFinding] = []
        for field in fields:
            value = mapping.get(field) if isinstance(mapping, Mapping) else None
            if value is None:
                continue
            text = value if isinstance(value, str) else repr(value)
            for finding in self.scan(text):
                findings.append(SecretFinding(kind=finding.kind, field=field))
        return findings

    def assert_safe_dict(self, mapping: Mapping[str, Any], fields: Iterable[str]) -> None:
        """Reject a record when any of the named fields contains a secret."""
        findings = self.scan_dict(mapping, fields)
        if findings:
            kinds = ", ".join(sorted({finding.kind for finding in findings}))
            locations = ", ".join(sorted({finding.field for finding in findings if finding.field}))
            raise SensitiveDataError(
                f"sensitive data rejected before ingestion: {kinds} (fields: {locations})"
            )

    def redact(self, text: str) -> str:
        """Replace detected secret values with ``[REDACTED]``.

        Only the secret value is replaced: patterns with a capture group
        redact the group (the credential value); patterns without one redact
        the whole match. Placeholders are left untouched, and values are
        never echoed back.
        """
        if not text:
            return text
        redacted = text
        for _kind, pattern in _PATTERNS:
            def _replace(match: re.Match[str]) -> str:
                if self._looks_like_placeholder(_match_value(match)):
                    return match.group(0)
                if match.lastindex:
                    whole = match.group(0)
                    start, end = match.span(1)
                    base = match.start()
                    return whole[: start - base] + "[REDACTED]" + whole[end - base :]
                return "[REDACTED]"

            redacted = pattern.sub(_replace, redacted)
        return redacted

    @staticmethod
    def _looks_like_placeholder(candidate: str) -> bool:
        """True only when the credential value is entirely a placeholder.

        Templates (``${TOKEN}``, ``<API_KEY>``) and documentation values
        (``REDACTED``, ``your_api_key``, ``replace-with-a-token``) are
        exempt. A marker embedded in a longer value is not: substring
        matching let real credentials with words like ``example`` in them
        pass both the ingest gate and read-path redaction.
        """
        lowered = candidate.strip()
        if not lowered:
            return False
        if "${" in lowered or "{{" in lowered or "<" in lowered or ">" in lowered:
            return True
        value = lowered.strip("'\"").casefold()
        normalized = re.sub(r"[^a-z0-9]+", "", value)
        if not normalized:
            return False
        if normalized in _PLACEHOLDER_NORMALIZED:
            return True
        return normalized.startswith(_PLACEHOLDER_PREFIXES)
