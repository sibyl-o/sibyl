"""The gkx ``as_of`` contract on the shared ``compute_gkx_features`` path.

That path carries ~28% of v7's trained feature importance, and every caller
wraps it in a blanket ``except Exception``, so anything it raises is invisible.

**T1 — an empty ``as_of`` must not drop the whole block.** ``model.py`` passes
``str(as_of) if as_of is not None else ""`` on the live predict path, and
``pd.Timestamp("")`` is ``NaT``. ``NaT.tzinfo`` is ``None``, so a guard written
as ``_cut.tzinfo is None and _cut != _cut.normalize()`` evaluates its right
operand and ``NaT.normalize()`` raises ``AttributeError``. Swallowed, that
silently replaces "the 6 market-relative features are NaN" with "all 63 gkx
features are absent" — a strictly larger loss, in the silencing direction.

**T2 — the trainer's own call site must say something when gkx fails.**
``equity_feature_assembly`` swallowed the failure with a bare ``pass``. That is
the path that produced the original as_of-coarsening bug, and the one path whose
output becomes a training set rather than a single scored row.

**T3 — pins the measured pandas semantics** the as_of guard reasons about, so a
future comment cannot restate the (false) claim that comparing a
``datetime64[ns, UTC]`` column against a naive date-time STRING raises.
"""

from __future__ import annotations

import logging
import math
from typing import Any

import numpy as np
import pandas as pd
import pytest

import sibyl.domains.equities.equity_feature_assembly as efa
import sibyl.domains.equities.firm_characteristics as fc
from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
from sibyl.domains.equities.firm_characteristics import compute_gkx_features

AS_OF = pd.Timestamp("2025-06-17 04:00:00+00:00")


def _frame(n: int = 300, seed: int = 42, start: float = 100.0) -> pd.DataFrame:
    """OHLCV in the shape the price store hands the assembly: a ``date`` column
    of tz-aware UTC session stamps, which sit at 04:00:00+00:00 (ET midnight)."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end=AS_OF, periods=n, tz="UTC") + pd.Timedelta(hours=4)
    close = start * np.cumprod(1 + rng.normal(0.0003, 0.015, n))
    return pd.DataFrame(
        {
            "date": dates,
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": rng.integers(100_000, 10_000_000, size=n).astype(float),
            "vwap": close,
        }
    )


# ── T1: the empty-as_of regression ───────────────────────────────────────────


class TestEmptyAsOfKeepsTheGkxBlock:
    def test_empty_as_of_returns_the_block_with_market_features_nan(self):
        """``as_of=""`` is what ``model.py`` sends when ``context["as_of"]`` is
        ``None``. It must degrade to "no usable SPY history" — the 6
        market-relative features NaN — not to an exception that costs the block.
        """
        out = compute_gkx_features(_frame(), {}, "AAPL", "", spy_prices=_frame(start=400.0))

        assert out, "the entire gkx block was dropped for as_of='' "

        # The market-relative features have no SPY history to lean on.
        assert math.isnan(out["gkx_beta"])

        # ...but everything that needs only the ticker's own prices survives.
        # NOTE: assert on a key the function ACTUALLY emits. `gkx_mom_12m` is
        # never produced, so asserting it would redden for the wrong reason.
        assert "gkx_ret_12m" in out
        assert not math.isnan(out["gkx_ret_12m"])

    def test_empty_as_of_matches_a_genuinely_absent_spy_frame(self):
        """The fallback is not merely "does not raise" — it must be the SAME
        degradation as passing no SPY at all, which is the behaviour the model
        was trained against."""
        prices = _frame()
        with_empty_as_of = compute_gkx_features(
            prices, {}, "AAPL", "", spy_prices=_frame(start=400.0)
        )
        without_spy = compute_gkx_features(prices, {}, "AAPL", "", spy_prices=None)
        assert set(with_empty_as_of) == set(without_spy)

    @pytest.mark.parametrize("as_of", ["", None, float("nan")])
    def test_every_nat_producing_as_of_is_guarded(self, as_of):
        """``pd.Timestamp`` maps all of these to ``NaT``. Guarding only the empty
        string would leave the same crash one call site away."""
        assert pd.Timestamp(as_of) is pd.NaT  # premise of the guard
        out = compute_gkx_features(_frame(), {}, "AAPL", as_of, spy_prices=_frame(start=400.0))
        assert out


# ── T2: the trainer's call site must be observable ───────────────────────────


class _FakeStore:
    """Store stub: every ``load_*`` returns an empty frame."""

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("load_"):
            raise AttributeError(name)

        def _loader(*_a: Any, **_k: Any) -> pd.DataFrame:
            return pd.DataFrame()

        return _loader


def _empty_ctx() -> dict[str, Any]:
    return {
        "fred_macro": None,
        "regime_provider": None,
        "spy_prices": pd.DataFrame(),
        "sector_etf_dict": {},
        "altdata_bundle": None,
        "finnhub_earnings_by_ticker": {},
        "fmp_dividends_by_ticker": {},
        "fmp_splits_by_ticker": {},
        "uw_etf_passive_by_ticker": {},
        "uw_market_tide_df": pd.DataFrame(),
        "ticker_peers": {},
        "ticker_rets_1m": {},
        "ticker_rets_3m": {},
        "ticker_pe": {},
    }


class TestGkxFailureIsObservableInTheTrainerPath:
    def _build_row(self, monkeypatch, caplog, boom):
        monkeypatch.setattr(fc, "compute_gkx_features", boom)
        store = _FakeStore()
        frames = efa.load_ticker_frames(store, "AAA")
        with caplog.at_level(logging.WARNING, logger=efa.__name__):
            row = efa.build_feature_row(
                store,
                _empty_ctx(),
                frames,
                "AAA",
                AS_OF,
                extractor=EquitiesFeatureExtractor(),
                prices=_frame(),
            )
        return row, [r for r in caplog.records if r.levelno >= logging.WARNING]

    def test_a_gkx_failure_is_logged_at_warning(self, monkeypatch, caplog):
        """``equity_feature_assembly`` is the site whose output becomes a
        TRAINING SET, and it swallowed gkx failures with a bare ``pass``. The
        other three sites log at DEBUG; this one logged nothing at all.

        The import inside ``build_feature_row`` is function-local, so the patch
        has to land on the SOURCE module — patching an attribute of the assembly
        module would be a no-op that passes for the wrong reason.
        """

        def _boom(*_a: Any, **_k: Any) -> dict[str, float]:
            raise RuntimeError("gkx exploded")

        row, warnings = self._build_row(monkeypatch, caplog, _boom)

        # Still fail-soft: a gkx failure must not cost the whole row.
        assert row is not None

        assert warnings, "a gkx failure in the TRAINER path emitted nothing at all"
        assert any("gkx" in r.getMessage().lower() for r in warnings)
        assert any("AAA" in r.getMessage() for r in warnings)
        # The traceback is the whole point — a message without it names the
        # symptom and hides the cause.
        assert any(r.exc_info for r in warnings)

    def test_the_handler_survives_a_failure_before_as_of_is_coarsened(self, monkeypatch, caplog):
        """The handler interpolates ``_as_of``, which is assigned INSIDE the try,
        AFTER the function-local import. If it were not seeded before the try, an
        import failure would make the handler itself raise ``NameError`` — a
        fail-soft path turning hard at the exact moment it tries to report a
        problem, and a NameError masking the real cause.

        Removing the name from the source module makes the function-local
        ``from ... import compute_gkx_features`` raise ImportError, which is
        precisely a failure reaching the handler with ``_as_of`` unassigned.
        """
        monkeypatch.delattr(fc, "compute_gkx_features")

        store = _FakeStore()
        frames = efa.load_ticker_frames(store, "AAA")
        with caplog.at_level(logging.WARNING, logger=efa.__name__):
            row = efa.build_feature_row(
                store,
                _empty_ctx(),
                frames,
                "AAA",
                AS_OF,
                extractor=EquitiesFeatureExtractor(),
                prices=_frame(),
            )

        assert row is not None, "the handler raised instead of logging"
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings, "an import failure in the gkx block emitted nothing"
        assert any("AAA" in r.getMessage() for r in warnings)


# ── T3: pin the pandas semantics the as_of guard reasons about ───────────────


class TestPandasAsOfComparisonSemantics:
    """Measured on pandas 2.3.3 against a ``datetime64[ns, UTC]`` column whose
    session stamps sit at 04:00:00+00:00.

    pandas LOCALIZES a naive comparison STRING to the column's tz, so a naive
    date-time string is an exact-instant comparison — it does not raise, and it
    does not admit bars after the stamp. Only a naive ``Timestamp`` OBJECT
    raises. No call site passes one: the parameter is typed ``as_of: str`` and
    all four sites pass ``str(...)``.
    """

    @staticmethod
    def _sessions() -> pd.DataFrame:
        dates = pd.to_datetime([f"2024-03-{d:02d} 04:00:00+00:00" for d in range(1, 9)], utc=True)
        return pd.DataFrame({"date": dates, "close": np.arange(len(dates), dtype=float)})

    def test_a_date_only_string_excludes_the_named_session(self):
        """This is the real bug the branch fixes: 'YYYY-MM-DD' parses to
        00:00:00+00:00, four hours BEFORE the 04:00 session stamp."""
        df = self._sessions()
        kept = df[df["date"] <= "2024-03-08"]
        assert len(kept) == 7
        assert kept["date"].max() == pd.Timestamp("2024-03-07 04:00:00+00:00")

    def test_a_naive_datetime_string_does_not_raise_and_does_not_look_ahead(self):
        """The comment claiming "the previous code raised on this input" is
        false. It compares at the exact instant, in the column's tz."""
        df = self._sessions()
        kept = df[df["date"] <= "2024-03-08 13:45"]
        assert len(kept) == 8  # 04:00 <= 13:45, so the session is admitted
        assert kept["date"].max() == pd.Timestamp("2024-03-08 04:00:00+00:00")

    def test_a_naive_time_before_the_session_stamp_excludes_it(self):
        df = self._sessions()
        assert len(df[df["date"] <= "2024-03-08 02:00"]) == 7

    def test_only_a_naive_timestamp_object_raises(self):
        df = self._sessions()
        with pytest.raises(TypeError, match="Invalid comparison"):
            _ = df["date"] <= pd.Timestamp("2024-03-08 13:45")

    def test_an_empty_string_is_nat_and_yields_an_all_false_mask(self):
        """The pre-fix behaviour the NaT guard restores: no rows, no raise."""
        df = self._sessions()
        assert pd.Timestamp("") is pd.NaT
        assert (df["date"] <= "").sum() == 0

    def test_nat_has_no_normalize(self):
        """The mechanism of the T1 regression, pinned so it cannot be re-derived
        by accident: ``NaT.tzinfo`` is falsy-looking but ``NaT.normalize()``
        raises, so a guard that tests tzinfo first still evaluates it."""
        assert pd.NaT.tzinfo is None
        with pytest.raises(AttributeError):
            pd.NaT.normalize()
