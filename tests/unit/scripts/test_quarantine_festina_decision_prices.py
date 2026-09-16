"""Unit cover for the pure parts of the festina decision-price quarantine.

The flagging semantics themselves are SQL and are tested against a real server in
``tests/integration/test_quarantine_festina_prices_pg.py`` — a double taught the
shape of a query can only confirm the shape you taught it. What IS pure here is
the cutover parse (the one place an operator hand-types a timestamp into a basis-
sensitive comparison) and the wiring that keeps the report, the write and the
restore talking about the same rows.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_SPEC_PATH = (
    Path(__file__).resolve().parents[3] / "scripts" / "quarantine_festina_decision_prices.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("_q_festina_prices", _SPEC_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load()


class TestParseCutover:
    def test_explicit_utc_offset(self):
        assert mod.parse_cutover("2026-09-11T12:41:56+00:00") == datetime(
            2026, 9, 11, 12, 41, 56, tzinfo=UTC
        )

    def test_trailing_z_is_accepted(self):
        # The docstring advertises the `...Z` form; `fromisoformat` rejected it
        # before 3.11, so the normalisation has to be real, not documentation.
        assert mod.parse_cutover("2026-09-11T12:41:56Z") == datetime(
            2026, 9, 11, 12, 41, 56, tzinfo=UTC
        )

    def test_non_utc_offset_is_preserved_not_coerced(self):
        # 08:41:56-04:00 is the SAME instant as the default 12:41:56Z. An
        # implementation that dropped the offset would silently move the cutover
        # four hours and leave four hours of contaminated rows in measurement.
        eastern = mod.parse_cutover("2026-09-11T08:41:56-04:00")
        assert eastern == datetime(2026, 9, 11, 12, 41, 56, tzinfo=UTC)
        assert eastern.utcoffset() == timedelta(hours=-4)

    @pytest.mark.parametrize(
        "naive",
        ["2026-09-11T12:41:56", "2026-09-11 12:41:56", "2026-09-11"],
    )
    def test_naive_cutover_is_refused(self, naive):
        # The whole point of this quarantine is a timestamp read on an unstated
        # basis. Accepting one here would resolve it against the SERVER's TimeZone
        # GUC — a third clock nobody in the chain has named.
        with pytest.raises(ValueError, match="no timezone offset"):
            mod.parse_cutover(naive)

    def test_default_constant_parses_and_is_aware(self):
        parsed = mod.parse_cutover(mod.FIX_MERGED_AT)
        assert parsed.utcoffset() is not None
        assert parsed == datetime(2026, 9, 11, 12, 41, 56, tzinfo=UTC)


class TestPredicateWiring:
    def test_domain_and_strategy_come_from_the_writer(self):
        # Re-spelling these as literals is how a predicate silently selects zero
        # rows after a rename and reports a clean "nothing to do".
        from sibyl.execution.equities_slate_ledger import (
            EQUITIES_SLATE_DOMAIN,
            EQUITIES_SLATE_STRATEGY,
        )

        assert mod.DOMAIN == EQUITIES_SLATE_DOMAIN
        assert mod.STRATEGY == EQUITIES_SLATE_STRATEGY

    def test_the_report_and_the_write_share_one_predicate(self):
        # The operator approves a COUNT and then runs the WRITE. If the two ever
        # carried different predicates, the approved number would describe a
        # different set of rows than the one that gets flagged — fail-open, and
        # invisible in any output.
        assert mod._POPULATION in mod._COUNT_TO_FLAG
        assert mod._POPULATION in mod._FLAG

    def test_flag_and_restore_use_the_same_reason(self):
        # A divergent reason string between flag and restore is an UNREVERSIBLE
        # quarantine that still reports success.
        params = mod._params(datetime(2026, 9, 11, tzinfo=UTC))
        assert params["reason"] == mod.REASON
        assert "%(reason)s" in mod._FLAG
        assert "%(reason)s" in mod._RESTORE
        assert "%(reason)s" in mod._COUNT_RESTORABLE
