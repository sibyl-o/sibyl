"""Fixture fake-key lint: catch a real credential hardcoded on a secret-named field.

Keys off *secret-named assignment* (``api_key = "..."``, ``"token": "..."``), NOT
raw entropy — so entropy-heavy fixtures (SEC XML, package hashes, base64 blobs)
never false-positive, and an unattended bot can't self-DoS on legitimate fixture
data. A flagged line must switch to a recognizable placeholder (``TESTONLY_…``,
``your_…``, ``${VAR}``, ``example-…``) to pass.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# A quoted value of at least 16 non-space chars on a secret-named field is
# credential-shaped (shorter values are ports/booleans/usernames — too noisy).
_ASSIGNMENT_RE = re.compile(
    r"""(?ix)
    (?P<field>[A-Za-z0-9_]*
      (?:secret|token|password|passphrase|api[_-]?key|private[_-]?key|access[_-]?token)
    )
    ['"]? \s* [:=] \s*
    (?P<quote>['"])
    (?P<value>[^'"\s]{16,})
    (?P=quote)
    """
)

# Substrings that mark a value as an intentional placeholder (case-insensitive).
# A real, freshly-issued credential contains none of these; being generous on the
# ALLOW side keeps the lint from blocking legitimate dev fixtures.
_PLACEHOLDER_MARKERS: tuple[str, ...] = (
    "testonly",
    "test",
    "dummy",
    "fake",
    "example",
    "placeholder",
    "changeme",
    "changethis",
    "your",
    "redacted",
    "sample",
    "notreal",
    "here",
    "xxxx",
    "0000",
    "abcdef",
    "foobar",
    "<",
    ">",
    "${",
    "{{",
    "%(",
    "...",
)


@dataclass(frozen=True)
class HardcodedSecret:
    """A secret-named field assigned a credential-shaped, non-placeholder value."""

    line: int
    field: str


def _is_placeholder(value: str) -> bool:
    lowered = value.lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def scan_for_hardcoded_secrets(text: str) -> list[HardcodedSecret]:
    """Return every line assigning a credential-shaped value to a secret-named field."""
    findings: list[HardcodedSecret] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in _ASSIGNMENT_RE.finditer(line):
            if _is_placeholder(match.group("value")):
                continue
            findings.append(HardcodedSecret(line=lineno, field=match.group("field")))
    return findings
