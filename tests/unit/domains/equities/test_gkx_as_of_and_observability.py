"""The gkx ``as_of`` contract on the shared ``compute_gkx_features`` path.

That path carries ~28% of v7's trained feature importance, and every caller
wraps it in a blanket ``except Exception``, so anything it raises is invisible.

**T1 — an empty ``as_of`` must not drop the whole block.** ``model.py`` passes
``str(as_of) if as_of is not None else ""`` on the live predict path, and
``pd.Timestamp("")`` is ``NaT``. ``NaT.tzinfo`` is ``None``, so a guard written
as ``_cut.tzinfo is None and _cut != _cut.normalize()`` evaluates its right
operand and ``NaT.normalize()`` raises ``AttributeError``. Swallowed, that
silently replaces "the 4 market-relative risk features are NaN" with "all 63 gkx
features are absent" — a strictly larger loss, in the silencing direction.

**T1b — a naive ``as_of`` carrying a time must be RESOLVED, not refused.** Same
economics, one input class over: a ``raise`` whose only audience is a blanket
``except`` is a silent full-block drop. And the input is reachable — the plugin
copies caller-supplied ``metadata.extra["as_of"]`` into the context verbatim and
``model.py`` passes ``str(as_of)``.

**T2 — the trainer's own call site must say something when gkx fails.**
``equity_feature_assembly`` swallowed the failure with a bare ``pass``. That is
the path that produced the original as_of-coarsening bug, and the one path whose
output becomes a training set rather than a single scored row. It must also not
say it 10^5 times: a flood is a different way of being invisible.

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
from sibyl.domains.equities.firm_characteristics import (
    FirmCharacteristicsCalculator,
    compute_gkx_features,
)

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
        ``None``. It must degrade to "no usable SPY history" — the 4
        market-relative risk features NaN — not to an exception that costs the
        block.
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


# ── T1b: a naive as_of WITH a time is resolved, not refused ──────────────────


def _differences(a: dict[str, float], b: dict[str, float]) -> list[str]:
    """Keys whose values differ, NaN-aware (``nan != nan``, so a plain ``a == b``
    can never hold for a dict this function returns)."""
    if set(a) != set(b):
        return sorted(set(a) ^ set(b))
    out = []
    for k, va in a.items():
        vb = b[k]
        both_nan = isinstance(va, float) and isinstance(vb, float) and math.isnan(va)
        both_nan = both_nan and math.isnan(vb)
        if not (both_nan or va == vb):
            out.append(f"{k}: {va} != {vb}")
    return out


class TestANaiveAsOfWithATimeIsResolvedNotRefused:
    """``str(datetime(2024, 3, 8, 13, 45))`` is a REACHABLE input, not a
    hypothetical one: ``EquitiesPlugin.get_prediction_context`` assigns
    ``ctx["as_of"] = metadata.extra["as_of"]`` verbatim from caller-supplied
    backtest metadata, and ``model._extract_features`` then passes
    ``str(as_of)``. A round of this PR refused that shape with ``ValueError``;
    all four production callers wrap the function in a blanket ``except
    Exception``, so the refusal was invisible and cost all 63 gkx features —
    the exact failure shape this PR exists to end, moved to a new input class.

    pandas already handled it, correctly: it localizes a naive comparison string
    to the column's tz and filters at that instant. These pin that behaviour at
    the FUNCTION boundary (``TestPandasAsOfComparisonSemantics`` pins it at the
    pandas boundary, which a broken guard would sail straight past).
    """

    @staticmethod
    def _cut() -> pd.Timestamp:
        """An instant inside the final session's gap: strictly after the
        second-to-last session stamp, strictly before the last one."""
        spy = _frame(start=400.0)
        return spy["date"].iloc[-1] - pd.Timedelta(hours=1)

    @pytest.mark.parametrize("as_str", [str, lambda ts: str(ts.to_pydatetime())])
    def test_a_naive_as_of_with_a_time_returns_a_populated_block(self, as_str):
        """Both shapes the live path can produce: a naive STRING, and a naive
        ``datetime`` put through ``str()`` (which is what ``model.py`` does)."""
        cut = self._cut()
        naive = as_str(cut.tz_convert(None))
        assert pd.Timestamp(naive).tzinfo is None  # premise: this IS the refused shape
        assert pd.Timestamp(naive) != pd.Timestamp(naive).normalize()

        out = compute_gkx_features(
            _frame(), {}, "AAA", naive, spy_prices=_frame(start=400.0, seed=7)
        )

        assert out, "the whole gkx block was dropped for a naive as_of with a time"
        # The market-relative family is COMPUTED, not degraded: a resolvable cut
        # is not the same as an unusable one.
        assert not math.isnan(out["gkx_beta"])
        assert not math.isnan(out["gkx_ret_12m"])

    def test_the_cut_is_the_exact_instant_not_the_whole_session(self):
        """ "Strictly at or before that instant" — pinned by construction: feeding
        the SPY frame pre-truncated to the cut must give a byte-identical result,
        which can only hold if the mask admitted nothing after it.

        Widening the cut to the end of its session (``.normalize()``) is the
        lookahead the first draft of this branch actually shipped, and it would
        redden here because the full frame carries a later bar.
        """
        cut = self._cut()
        naive = str(cut.tz_convert(None))
        prices, spy = _frame(), _frame(start=400.0, seed=7)
        spy_truncated = spy[spy["date"] <= cut]

        # Anti-vacuity: there IS a bar after the cut for a widened mask to leak.
        assert len(spy_truncated) < len(spy)

        full = compute_gkx_features(prices, {}, "AAA", naive, spy_prices=spy)
        pre_cut = compute_gkx_features(prices, {}, "AAA", naive, spy_prices=spy_truncated)
        assert _differences(full, pre_cut) == []

    def test_a_naive_cut_matches_the_same_instant_written_tz_aware(self):
        """The naive string is read in the price column's own tz. Same instant,
        same answer — the localization is explicit now, but it is not new."""
        cut = self._cut()
        prices, spy = _frame(), _frame(start=400.0, seed=7)
        naive = compute_gkx_features(prices, {}, "AAA", str(cut.tz_convert(None)), spy_prices=spy)
        aware = compute_gkx_features(prices, {}, "AAA", str(cut), spy_prices=spy)
        assert pd.Timestamp(str(cut)).tzinfo is not None  # premise: different branch
        assert _differences(naive, aware) == []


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


class TestASystemicGkxFailureIsBoundedNotFlooded:
    """``build_feature_row`` runs once per (ticker, as_of). A SYSTEMIC gkx break
    — a bad import, a format change — therefore fires the handler on every panel
    row: 10^3-10^6 WARNINGs, each formatting a full traceback, in the one run
    where the logs matter most. A bare ``pass`` was invisible; a flood is a
    different way of being invisible.
    """

    def test_n_failures_produce_one_traceback_and_one_summary(self, monkeypatch, caplog):
        def _boom(*_a: Any, **_k: Any) -> dict[str, float]:
            raise RuntimeError("gkx exploded")

        monkeypatch.setattr(fc, "compute_gkx_features", _boom)
        efa.flush_gkx_failure_summary()  # start from a clean tally
        store = _FakeStore()
        n = 25

        with caplog.at_level(logging.DEBUG, logger=efa.__name__):
            for i in range(n):
                ticker = f"T{i:03d}"
                row = efa.build_feature_row(
                    store,
                    _empty_ctx(),
                    efa.load_ticker_frames(store, ticker),
                    ticker,
                    AS_OF,
                    extractor=EquitiesFeatureExtractor(),
                    prices=_frame(),
                )
                assert row is not None  # still fail-soft, every row

            per_row = [
                r
                for r in caplog.records
                if r.levelno >= logging.WARNING and "gkx features unavailable" in r.getMessage()
            ]
            # Count the RECORDS, not "something was logged": the whole finding is
            # that N of these is the defect.
            assert len(per_row) == 1, f"{len(per_row)} warnings for {n} rows of one failure"
            assert per_row[0].exc_info, "the one surviving warning must carry the traceback"
            assert "T000" in per_row[0].getMessage()  # the FIRST, not the last

            # The suppressed rows are counted, and the count is stated — otherwise
            # bounding the flood would just be a quieter way of hiding the scale.
            efa.flush_gkx_failure_summary()
            summary = [
                r
                for r in caplog.records
                if r.levelno >= logging.WARNING and " rows (" in r.getMessage()
            ]

        assert len(summary) == 1, "the suppressed failures were never summarised"
        assert f"for {n} rows" in summary[0].getMessage()
        assert "RuntimeError" in summary[0].getMessage()

    def test_a_second_run_gets_its_own_traceback(self, monkeypatch, caplog):
        """The tally is per-run. A suppressed reason must not stay suppressed for
        the life of the process, or the next run's first break is invisible."""

        def _boom(*_a: Any, **_k: Any) -> dict[str, float]:
            raise RuntimeError("gkx exploded")

        monkeypatch.setattr(fc, "compute_gkx_features", _boom)
        efa.flush_gkx_failure_summary()
        store = _FakeStore()

        def _one_row() -> list[logging.LogRecord]:
            caplog.clear()
            with caplog.at_level(logging.DEBUG, logger=efa.__name__):
                efa.build_feature_row(
                    store,
                    _empty_ctx(),
                    efa.load_ticker_frames(store, "AAA"),
                    "AAA",
                    AS_OF,
                    extractor=EquitiesFeatureExtractor(),
                    prices=_frame(),
                )
            return [r for r in caplog.records if r.levelno >= logging.WARNING and r.exc_info]

        assert len(_one_row()) == 1
        assert len(_one_row()) == 0, "same run, same reason — the traceback repeated"
        efa.flush_gkx_failure_summary()
        assert len(_one_row()) == 1, "a new run must get its own traceback"
        efa.flush_gkx_failure_summary()


class TestTheTwoNoneSentinelsAreUnreachableHere:
    """``model.py`` coerces a ``None`` as_of to ``""``; this path coerces it to
    ``str(None) == "None"``. Two sentinels for one absence, with opposite
    failure economics — ``""`` parses to ``NaT`` and degrades to the 4-feature
    family, ``"None"`` is refused by ``pd.Timestamp`` and costs the block.

    They are left as they are because the divergence is UNREACHABLE: the PIT
    slice at the top of ``build_feature_row`` compares the tz-aware price column
    against ``None`` and raises long before the gkx block. Pinned here so that
    making that slice ``None``-tolerant reddens exactly where the sentinel would
    then start to matter.
    """

    def test_the_assembly_sentinel_would_be_refused_by_pandas(self):
        assert pd.Timestamp("") is pd.NaT  # model.py's sentinel: degrades
        with pytest.raises(ValueError, match="unable to parse"):
            pd.Timestamp(str(None))  # this path's sentinel: refused

    def test_but_a_none_as_of_never_reaches_the_gkx_block(self):
        store = _FakeStore()
        frames = efa.load_ticker_frames(store, "AAA")
        with pytest.raises(TypeError, match="Invalid comparison"):
            efa.build_feature_row(
                store,
                _empty_ctx(),
                frames,
                "AAA",
                None,
                extractor=EquitiesFeatureExtractor(),
                prices=_frame(),
            )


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


# ── T4: the date-only branch, END TO END through the public function ─────────


class TestADateOnlyAsOfKeepsTheNamedSession:
    """The branch this PR exists for, pinned through ``compute_gkx_features``.

    Three of the four production call sites hand this function a DATE-ONLY
    string — ``equity_feature_assembly`` (``str(as_of.date())``),
    ``serving_features`` and ``scripts/paper_equities``. That string parses to
    00:00:00+00:00 while session stamps sit at 04:00:00+00:00, so a naive
    ``<=`` drops the as_of session from the MARKET frame while the ticker frame,
    filtered upstream with the tz-aware value, keeps it.

    ``TestPandasAsOfComparisonSemantics`` pins that as a fact about *pandas* on a
    hand-built frame. It never calls ``compute_gkx_features``, so it cannot fail
    when this function regresses — reverting the date-only branch to
    ``_mask = _d <= _cut`` left the whole file green. These do fail: measured by
    applying exactly that revert.
    """

    @staticmethod
    def _spy() -> pd.DataFrame:
        return _frame(start=400.0, seed=7)

    def test_the_named_session_is_included_not_dropped(self):
        """Pinned by construction rather than by a golden number: the date-only
        result must equal the one computed from a SPY frame pre-truncated to
        INCLUDE the as_of session, and must differ from one truncated to exclude
        it. The second half is the anti-vacuity clause — without it the test
        passes for a mask that drops the session, which is the bug.
        """
        prices, spy = _frame(), self._spy()
        date_only = str(AS_OF.date())

        through_session = spy[spy["date"] <= AS_OF]
        before_session = spy[spy["date"] < AS_OF]
        # Anti-vacuity: the as_of session must actually BE in the frame, or
        # "includes it" is unfalsifiable.
        assert len(through_session) == len(before_session) + 1

        got = compute_gkx_features(prices, {}, "AAA", date_only, spy_prices=spy)
        keeps = compute_gkx_features(prices, {}, "AAA", date_only, spy_prices=through_session)
        drops = compute_gkx_features(prices, {}, "AAA", date_only, spy_prices=before_session)

        assert _differences(got, keeps) == [], (
            "a date-only as_of did not reach through the END of its session — the "
            "market frame lost the as_of bar that the ticker frame kept"
        )
        assert _differences(got, drops) != [], (
            "dropping the as_of session changed nothing, so this test cannot tell "
            "the fix from the bug"
        )

    def test_the_trainer_and_live_as_of_shapes_agree(self):
        """The train/serve skew this PR closes, at unit scale.

        The trainer coarsens to ``str(as_of.date())``; ``model.py`` passes
        ``str(as_of)`` tz-aware. Before this PR those two disagreed on the four
        market-relative features for 456 of 457 real tickers. They must now be
        byte-identical for an as_of that is a session stamp — which is the only
        shape the trainer ever passes, since its as_of comes from the price
        frame's own index.
        """
        prices, spy = _frame(), self._spy()

        trainer_shape = compute_gkx_features(prices, {}, "AAA", str(AS_OF.date()), spy_prices=spy)
        live_shape = compute_gkx_features(prices, {}, "AAA", str(AS_OF), spy_prices=spy)

        # Anti-vacuity: the market-relative family must be COMPUTED on both
        # sides, or two NaNs would agree and prove nothing.
        for shape_name, out in (("trainer", trainer_shape), ("live", live_shape)):
            assert not math.isnan(out["gkx_beta"]), f"{shape_name} shape produced no beta"

        assert _differences(trainer_shape, live_shape) == [], (
            "the trainer's date-only as_of and the live tz-aware as_of disagree — "
            "that is the train/serve skew this PR removes"
        )


# ── T5: value assertions for the two moved fields nothing else pins ──────────


class TestTheMovedFieldsHaveTheirOwnValueAssertions:
    """``gkx_beta`` and ``gkx_beta_squared`` are pinned by
    ``test_beta_known`` / ``test_beta_squared``. The other two fields this PR
    moves — ``coskewness`` and ``downside_beta`` — were asserted only for
    NaN-ness, so a sign flip or a swapped exponent survived the suite. Measured:
    ``down_mask = m_a < 0`` -> ``m_a > 0`` and squaring the ticker instead of the
    market both left all 83 tests green.
    """

    @staticmethod
    def _down_heavy(n: int = 400) -> tuple[pd.Series, pd.Series]:
        """A name with a deliberately DIFFERENT beta on down sessions (2.0) than
        on up sessions (0.5), so conditioning on the wrong sign is visible."""
        rng = np.random.default_rng(11)
        idx = pd.bdate_range("2023-01-02", periods=n, tz="UTC")
        mkt = pd.Series(rng.normal(0, 0.012, n), index=idx)
        slope = np.where(mkt.values < 0, 2.0, 0.5)
        tkr = pd.Series(slope * mkt.values + rng.normal(0, 0.001, n), index=idx)
        return tkr, mkt

    def test_downside_beta_conditions_on_DOWN_sessions(self):
        calc = FirmCharacteristicsCalculator()
        tkr, mkt = self._down_heavy()
        out = calc.risk_features(tkr, mkt)

        # The fixture's down-beta is 2.0 and its up-beta is 0.5; they must not be
        # confusable, or the assertion cannot detect the flip.
        assert out["downside_beta"] == pytest.approx(2.0, abs=0.2), (
            f"downside_beta={out['downside_beta']:.4f} — conditioned on the wrong "
            "side of the market, this reads the UP sessions (~0.5)"
        )

    def test_coskewness_squares_the_MARKET_not_the_ticker(self):
        """Coskewness is ``E[r_dm * m_dm**2] / (std_i * std_m**2)``. Swapping
        which series carries the square gives a different third moment with the
        same name, so pin the value against the formula computed independently.
        """
        calc = FirmCharacteristicsCalculator()
        tkr, mkt = self._down_heavy()
        out = calc.risk_features(tkr, mkt)

        r_a, m_a = tkr.values, mkt.values
        r_dm, m_dm = r_a - r_a.mean(), m_a - m_a.mean()
        expected = float(np.mean(r_dm * m_dm**2) / (np.std(r_a) * np.std(m_a) ** 2))
        swapped = float(np.mean(r_dm**2 * m_dm) / (np.std(r_a) * np.std(m_a) ** 2))

        # Anti-vacuity: the two formulas must actually differ on this fixture.
        assert abs(expected - swapped) > 0.05, "fixture cannot distinguish the two moments"
        assert out["coskewness"] == pytest.approx(expected, rel=1e-9)
