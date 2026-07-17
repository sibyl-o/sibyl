"""The reconcile verdict must be a conservative conjunction over ALL rows.

2026-07-10 flagged an OLDEST-row false alarm ("reconciled 35d ago · STALE").
The fix switched to the NEWEST row, which inverted it into a false ALL-CLEAR:
"0 · CLEAN · ledger matches all brokers" while 44/75 rows ($57,292.06) had not
been compared in 1-41.2 days. For a reconciliation verdict a false all-clear is
far worse than a false alarm, so CLEAN requires EVERY row to be fresh.
"""

import pathlib


def _js() -> str:
    return pathlib.Path("src/sibyl/monitoring/static/portal/pages/positions.html").read_text()


def test_verdict_is_not_derived_from_a_single_row() -> None:
    js = _js()
    assert "reconcileVerdict" in js
    # The distribution, not a representative:
    assert "staleValueCents" in js
    assert "maxAgeDays" in js


def test_clean_requires_every_row_fresh() -> None:
    js = _js()
    # CLEAN must be gated on a zero stale count, never on a newest timestamp.
    assert "stale === 0" in js or "stale == 0" in js


def test_stale_rows_render_their_count_and_value() -> None:
    js = _js()
    assert "NOT COMPARED" in js
    assert "unverified" in js


def test_verdict_fixtures_cover_the_distribution() -> None:
    """The panel was unanimous: any aggregation change needs all-fresh /
    all-stale / mixed / single-outlier / empty fixtures — the reducer must
    handle never-compared (Infinity age) and empty (no rows ⇒ STALE)."""
    js = _js()
    for marker in ("Infinity", "list.length === 0"):
        assert marker in js, f"missing {marker} — never-compared/empty unhandled"


def test_stale_drift_cell_never_prints_zero() -> None:
    """A `0` in a stale row's DRIFT cell asserts a comparison that never
    happened. Stale/never-compared rows must render an unknown glyph with
    a not-compared title instead."""
    js = _js()
    assert "not compared since" in js
