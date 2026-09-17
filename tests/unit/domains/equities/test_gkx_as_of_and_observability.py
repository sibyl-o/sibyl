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
    ``serving_features`` and ``scripts/paper_equities``. ``pd.Timestamp`` parses
    that string to a tz-NAIVE midnight (which is why it reaches the third branch
    and not the first), and compared against a column stamped 04:00:00+00:00 a
    plain ``<=`` drops the as_of session from the MARKET frame while the ticker
    frame, filtered upstream with the tz-aware value, keeps it.

    ``TestPandasAsOfComparisonSemantics`` pins that as a fact about *pandas* on a
    hand-built frame. It never calls ``compute_gkx_features``, so it cannot fail
    when this function regresses — reverting the date-only branch to
    ``_mask = _d <= _cut`` left the whole file green. These do fail: measured by
    applying exactly that revert.

    The SPY fixture here deliberately runs PAST the as_of. ``_frame()`` ends
    exactly at ``AS_OF``, so ``spy[spy["date"] <= AS_OF]`` built from it is the
    whole frame — a positive control cut that way compares ``f(x)`` with ``f(x)``
    and is green under any mask, including the bug. Later sessions give the
    "and nothing after it" half of the branch's contract something to fail on.
    """

    #: Business sessions appended AFTER ``AS_OF`` so over-inclusion is visible.
    N_AFTER = 3

    @staticmethod
    def _spy_running_past_as_of() -> pd.DataFrame:
        base = _frame(start=400.0, seed=7)
        rng = np.random.default_rng(99)
        later_dates = pd.bdate_range(
            start=AS_OF.normalize() + pd.Timedelta(days=1),
            periods=TestADateOnlyAsOfKeepsTheNamedSession.N_AFTER,
            tz="UTC",
        ) + pd.Timedelta(hours=4)
        n = len(later_dates)
        close = float(base["close"].iloc[-1]) * np.cumprod(1 + rng.normal(0.0003, 0.015, n))
        later = pd.DataFrame(
            {
                "date": later_dates,
                "open": close,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": rng.integers(100_000, 10_000_000, size=n).astype(float),
                "vwap": close,
            }
        )
        return pd.concat([base, later], ignore_index=True)

    @staticmethod
    def _beta_over(prices: pd.DataFrame, market: pd.DataFrame) -> float:
        """Beta computed straight from two frames, WITHOUT the as_of chain.

        An independent oracle, deliberately not a second call to the function
        under test: a positive control built by calling ``compute_gkx_features``
        again with a pre-truncated SPY frame is a tautology, because the same
        mask applied to the smaller frame selects the same rows. It is green
        under the bug. This recomputes the quantity instead.
        """
        r = prices.set_index("date")["close"].pct_change().dropna()
        m = market.set_index("date")["close"].pct_change().dropna()
        common = r.index.intersection(m.index)
        cov = np.cov(r.loc[common].to_numpy(), m.loc[common].to_numpy())
        return float(cov[0, 1] / cov[1, 1])

    def test_the_named_session_is_included_not_dropped(self):
        """The date-only cut must reach through the END of the as_of session.

        Pinned against a beta recomputed from the raw frames over exactly the
        sessions at or before ``as_of`` — an oracle that does not go through the
        ``as_of`` chain at all, so it cannot agree with a broken chain by
        construction. The second assertion establishes that the fixture can tell
        the two apart; without it a fixture where the session did not matter
        would pass.
        """
        prices, spy = _frame(), self._spy_running_past_as_of()
        date_only = str(AS_OF.date())

        through_session = spy[spy["date"] <= AS_OF]
        before_session = spy[spy["date"] < AS_OF]
        assert len(through_session) == len(before_session) + 1

        expected = self._beta_over(prices, through_session)
        if_dropped = self._beta_over(prices, before_session)
        # Anti-vacuity: including vs dropping the as_of session must actually
        # move beta on this fixture, or the assertion below proves nothing.
        assert abs(expected - if_dropped) > 1e-6, (
            "the as_of session does not move beta here, so this fixture cannot "
            "tell the fix from the bug"
        )

        got = compute_gkx_features(prices, {}, "AAA", date_only, spy_prices=spy)

        assert got["gkx_beta"] == pytest.approx(expected, rel=1e-9), (
            f"a date-only as_of produced beta {got['gkx_beta']:.6f}; the sessions "
            f"through the end of {date_only} give {expected:.6f} and dropping the "
            f"as_of session gives {if_dropped:.6f} — the market frame lost the bar "
            "the ticker frame kept"
        )

    def test_a_spy_frame_running_past_the_as_of_changes_nothing(self):
        """SPY rows AFTER the as_of must not reach the estimate.

        They cannot, and the reason is worth pinning: ``risk_features`` joins on
        the index, so the window is bounded by the TICKER's sessions, and every
        call site PIT-cuts the ticker frame. That makes a too-wide cut on the
        market side inert rather than lookahead — defence in depth behind the
        as_of branch, not a second copy of it.

        Stated as a test because the property is what makes a wide mask benign;
        if the ticker frame ever stopped being cut, this is where that shows up.
        """
        prices = _frame()
        spy_long = self._spy_running_past_as_of()
        spy_cut = spy_long[spy_long["date"] <= AS_OF]
        # Anti-vacuity: there ARE later sessions available to leak.
        assert len(spy_long) == len(spy_cut) + self.N_AFTER

        date_only = str(AS_OF.date())
        with_later = compute_gkx_features(prices, {}, "AAA", date_only, spy_prices=spy_long)
        without = compute_gkx_features(prices, {}, "AAA", date_only, spy_prices=spy_cut)
        assert _differences(with_later, without) == [], (
            "SPY sessions after the as_of reached the estimate — the index join no "
            "longer bounds the window by the ticker's own sessions"
        )

    def test_a_date_only_as_of_equals_the_same_day_s_session_stamp(self):
        """``str(as_of.date())`` and ``str(as_of)`` must select the same sessions
        when ``as_of`` IS a session stamp.

        That is the only shape the trainer ever passes — its ``as_of`` comes from
        the price frame's own index (``trainer.py`` walks ``fwd_return.index``),
        so it is always a 04:00:00+00:00 stamp. Before this PR the two disagreed
        on the four market-relative features for 456 of 457 real tickers.

        This pins PARITY, not correctness: two branches that both dropped the
        session would agree here too. Correctness is anchored by
        ``test_the_named_session_is_included_and_nothing_after_it`` above; these
        two are a pair and neither is sufficient alone.
        """
        prices, spy = _frame(), self._spy_running_past_as_of()

        trainer_shape = compute_gkx_features(prices, {}, "AAA", str(AS_OF.date()), spy_prices=spy)
        live_shape = compute_gkx_features(prices, {}, "AAA", str(AS_OF), spy_prices=spy)

        # Anti-vacuity: beta must be COMPUTED on both sides, or two NaNs would
        # agree and prove nothing. (Checks beta specifically — the rest of the
        # market-relative family derives from the same `spy_rets`.)
        for shape_name, out in (("trainer", trainer_shape), ("live", live_shape)):
            assert not math.isnan(out["gkx_beta"]), f"{shape_name} shape produced no beta"

        assert _differences(trainer_shape, live_shape) == [], (
            "a date-only as_of and the same day's session stamp selected different "
            "sessions — that is the train/serve skew this PR removes"
        )

    def test_a_cut_BEFORE_the_session_stamp_is_a_known_divergence(self):
        """The boundary this parity does NOT extend across, pinned so it is a
        recorded limit rather than a surprise.

        For a tz-aware ``as_of`` between 00:00 and 04:00 UTC the first branch cuts
        at that instant and excludes the day's 04:00 bar, while a caller that has
        already coarsened to ``str(as_of.date())`` reaches the third branch and
        includes it. The two then disagree — measured here, not asserted from the
        source.

        This is not something this function can fix: by the time it sees
        ``"2025-06-17"`` the caller has discarded the time, so "the end of that
        session" is the only reading available. The divergence is created by the
        CALLER's coarsening. It is unreachable for the trainer (session-stamp
        as_of only) and for live predict (``datetime.now(UTC)`` against a store
        that does not yet hold a bar stamped later than now); it is reachable for
        a backtest that sets an intraday as_of against a full-history store.
        """
        prices, spy = _frame(), self._spy_running_past_as_of()
        pre_stamp = AS_OF.normalize() + pd.Timedelta(hours=2)  # 02:00Z, before the 04:00 bar

        # Premise: the two shapes really do reach different branches here.
        assert pd.Timestamp(str(pre_stamp)).tzinfo is not None
        assert pd.Timestamp(str(pre_stamp.date())).tzinfo is None

        coarsened = compute_gkx_features(prices, {}, "AAA", str(pre_stamp.date()), spy_prices=spy)
        exact = compute_gkx_features(prices, {}, "AAA", str(pre_stamp), spy_prices=spy)

        assert _differences(coarsened, exact) != [], (
            "an intraday cut before the session stamp no longer diverges from the "
            "coarsened one — the recorded boundary moved, so re-derive it"
        )
        # And name WHICH fields: only the market-relative family can move, since
        # the ticker frame is identical on both calls.
        moved = {d.split(":")[0] for d in _differences(coarsened, exact)}
        assert moved <= {
            "gkx_beta",
            "gkx_beta_squared",
            "gkx_coskewness",
            "gkx_downside_beta",
        }, f"the as_of cut moved a feature that does not depend on SPY: {sorted(moved)}"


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
