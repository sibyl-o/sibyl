"""Test the research-priority coercion in migrate_json_to_pg (ADR-011).

The JSON research registry uses int priorities 1-5 (5 = backlog) and "P1"-"P4"
strings; the PG column CHECK is 1-5 (migration 033). ``_priority`` reconciles
both into a valid int.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from migrate_json_to_pg import _priority  # noqa: E402  (scripts/ not a package)


@pytest.mark.parametrize(
    ("val", "expected"),
    [
        (1, 1),
        (2, 2),
        (3, 3),
        (4, 4),
        (5, 5),  # plain ints incl. the backlog tier
        ("P1", 1),
        ("P2", 2),
        ("P3", 3),
        ("P4", 4),  # "Pn" strings
        ("5", 5),
        (" P3 ", 3),  # numeric string / whitespace
        (None, 3),
        ("junk", 3),
        ("", 3),  # unparseable -> mid default
        (0, 1),
        (6, 5),
        (99, 5),  # clamp to 1-5
    ],
)
def test_priority_coercion(val, expected):
    assert _priority(val) == expected
