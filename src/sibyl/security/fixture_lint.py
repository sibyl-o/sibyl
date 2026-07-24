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

# Prefixes that mark a value as an intentional placeholder (case-insensitive).
# Matched ONLY at the START of the value, never as a substring: a real key can
# contain "0000"/"abcdef" mid-string (hex keys routinely do), so substring
# markers were a bypass (panel H2). A genuine placeholder announces itself up
# front (``TESTONLY_…``, ``your_…``, ``${VAR}``).
_PLACEHOLDER_PREFIXES: tuple[str, ...] = (
    "testonly",
    "test_",
    "test-",
    "your_",
    "your-",
    "dummy",
    "fake",
    "example",
    "placeholder",
    "changeme",
    "changethis",
    "sample",
    "redacted",
    "notreal",
    "<",
    "${",
    "{{",
    "%(",
)

# Characters that make up "all-filler" placeholders (xxxx…, 0000…, <…>, ----).
_FILLER_CHARS = set("x0<>-_.* ")


@dataclass(frozen=True)
class HardcodedSecret:
    """A secret-named field assigned a credential-shaped, non-placeholder value."""

    line: int
    field: str


def _is_placeholder(value: str) -> bool:
    lowered = value.lower()
    if lowered.startswith(_PLACEHOLDER_PREFIXES):
        return True
    # All-filler values (xxxx…, 0000…, <…>) are obvious placeholders.
    return set(lowered) <= _FILLER_CHARS


def scan_for_hardcoded_secrets(text: str) -> list[HardcodedSecret]:
    """Return every line assigning a credential-shaped value to a secret-named field."""
    findings: list[HardcodedSecret] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for match in _ASSIGNMENT_RE.finditer(line):
            if _is_placeholder(match.group("value")):
                continue
            findings.append(HardcodedSecret(line=lineno, field=match.group("field")))
    return findings
