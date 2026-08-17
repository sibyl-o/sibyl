"""A NAV row must carry the provenance that makes it trustworthy.

The 40 days of phantom evidence were not corrupt or malformed — they were
well-formed rows that no producer had produced. `{"date": ..., "nav_cents":
1000000}` is indistinguishable from a real observation, and that is the whole
problem: **there was no provenance field to be absent.** Nine arms wrote 29 of
them each while `sibyl-strat@` sat disabled with zero instances ever started.

So attestation is a REQUIRED argument, not an optional annotation. A caller
cannot write a row without stating what makes it real, and an empty claim is
refused as loudly as a missing one — "attested by nothing" is the phantom case
wearing the field.

Old rows written before this change have no `attested_by`. They are readable
(history is never rewritten) but countable, so "how much of this series was
ever attested?" has an answer.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.trading.sleeves.returns_writer import (
    NavAttestationError,
    append_nav_point,
    unattested_row_count,
)


def _rows(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def test_an_attested_row_carries_its_provenance(tmp_path: Path) -> None:
    h = tmp_path / "history_alpha.jsonl"
    append_nav_point(h, "2026-08-17", 1_000_500, attested_by="smoke:filled:oid-123")
    assert _rows(h) == [
        {"date": "2026-08-17", "nav_cents": 1_000_500, "attested_by": "smoke:filled:oid-123"}
    ]


def test_a_row_CANNOT_be_written_without_attestation(tmp_path: Path) -> None:
    """The signature itself is the guard. There is no default, so a caller that
    has nothing to attest cannot silently write a phantom."""
    h = tmp_path / "history_alpha.jsonl"
    with pytest.raises(TypeError):
        append_nav_point(h, "2026-08-17", 1_000_000)  # type: ignore[call-arg]
    assert not h.exists()


@pytest.mark.parametrize("empty", ["", "   ", None])
def test_an_EMPTY_attestation_is_refused_as_loudly_as_a_missing_one(tmp_path: Path, empty) -> None:
    """ "Attested by nothing" is the phantom case wearing the field. Passing an
    empty string must not satisfy the requirement."""
    h = tmp_path / "history_alpha.jsonl"
    with pytest.raises(NavAttestationError, match="attest"):
        append_nav_point(h, "2026-08-17", 1_000_000, attested_by=empty)
    assert not h.exists(), "a refused row must leave no file behind"


def test_a_refusal_does_not_corrupt_an_existing_history(tmp_path: Path) -> None:
    """Fail-closed must also be fail-safe: refusing today's row cannot damage
    yesterday's."""
    h = tmp_path / "history_alpha.jsonl"
    append_nav_point(h, "2026-08-16", 1_000_000, attested_by="smoke:filled:a")
    with pytest.raises(NavAttestationError):
        append_nav_point(h, "2026-08-17", 1_002_000, attested_by="")
    assert _rows(h) == [
        {"date": "2026-08-16", "nav_cents": 1_000_000, "attested_by": "smoke:filled:a"}
    ]


def test_upsert_still_replaces_a_same_date_row_and_updates_its_provenance(
    tmp_path: Path,
) -> None:
    h = tmp_path / "history_alpha.jsonl"
    append_nav_point(h, "2026-08-17", 1_000_000, attested_by="smoke:filled:a")
    append_nav_point(h, "2026-08-17", 1_009_900, attested_by="smoke:filled:b")
    assert _rows(h) == [
        {"date": "2026-08-17", "nav_cents": 1_009_900, "attested_by": "smoke:filled:b"}
    ]


def test_legacy_rows_are_readable_and_COUNTABLE(tmp_path: Path) -> None:
    """History is never rewritten — the 29 phantom rows per arm stay exactly as
    written. But "how much of this series was ever attested?" must have an
    answer, so an un-attested row is countable rather than invisible.
    """
    h = tmp_path / "history_legacy.jsonl"
    h.write_text(
        json.dumps({"date": "2026-07-10", "nav_cents": 1_000_000})
        + "\n"
        + json.dumps({"date": "2026-07-11", "nav_cents": 1_000_000})
        + "\n"
    )
    assert unattested_row_count(h) == 2

    append_nav_point(h, "2026-08-17", 1_000_400, attested_by="smoke:filled:z")
    assert unattested_row_count(h) == 2, "appending must not retro-attest old rows"
    assert len(_rows(h)) == 3


def test_the_phantom_fleet_is_now_visible(tmp_path: Path) -> None:
    """The measured 2026-07 shape: 29 rows, all identical, none attested.

    Before this field there was no way to distinguish that series from 29 real
    observations of a genuinely flat producer.
    """
    h = tmp_path / "history_iron_condor.jsonl"
    h.write_text(
        "".join(
            json.dumps({"date": f"2026-07-{d:02d}", "nav_cents": 1_000_000}) + "\n"
            for d in range(1, 30)
        )
    )
    assert unattested_row_count(h) == 29


def test_a_missing_history_counts_zero_not_an_error(tmp_path: Path) -> None:
    assert unattested_row_count(tmp_path / "nope.jsonl") == 0
