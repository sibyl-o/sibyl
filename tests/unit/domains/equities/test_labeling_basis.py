"""The two indexes residualization joins must be on ONE basis — issue #2108.

The defect these pin is not a precision failure, it is a basis mismatch. The
Kenneth French daily factor file publishes a tz-naive civil day at ``00:00``;
a price bar out of the equities store is a tz-aware UTC instant at ``04:00Z``
(EDT) / ``05:00Z`` (EST), which is ET midnight. Stripping the zone off both —
what ``labeling.py`` did between 2026-04-13 and this change — leaves
``2024-07-18 00:00:00`` beside ``2024-07-18 04:00:00``. Same session, two
labels, and ``DatetimeIndex.intersection`` compares labels.

The consequence was silent, which is why it survived five months: an empty
intersection falls through the same ``len(common_idx) < 63`` guard a genuinely
short history does, so ``residualize_with_betas`` returned the RAW forward
returns while the trainer stamped ``residualize_target=True`` into the
artifact. Measured on the live store on 2026-09-12, that was **0 of 105,139
rows residualized across 457 of 457 tickers**.

Two things therefore have to hold, and both are tested here:

1. the production pair of indexes must actually meet, and
2. an empty intersection must stop being indistinguishable from a short one —
   overlapping ranges with no shared label raises, a genuinely short overlap
   still skips quietly.

The fixtures deliberately model the SOURCE. The pre-existing fixtures in
``test_factor_fetcher.py`` build both sides with a naive ``bdate_range``, which
is why they stayed green through the entire outage: a fixture that does not
model the source cannot catch a convention bug.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.labeling import TargetGenerator

FACTOR_COLS = ["Mkt-RF", "SMB", "HML", "RMW", "CMA", "Mom"]


def _factor_frame(start: str = "2022-01-03", n: int = 700) -> pd.DataFrame:
    """A tz-NAIVE daily factor frame at midnight — the French file's shape."""
    rng = np.random.default_rng(7)
    idx = pd.bdate_range(start, periods=n)
    data = {c: rng.normal(0.0002, 0.006, n) for c in FACTOR_COLS}
    data["RF"] = np.full(n, 0.0002)
    return pd.DataFrame(data, index=idx)


def _price_frame(ticker: str, dates: pd.DatetimeIndex) -> pd.DataFrame:
    rng = np.random.default_rng(abs(hash(ticker)) % 2**31)
    close = 100 + np.cumsum(rng.normal(0.0005, 0.015, len(dates)))
    return pd.DataFrame({"date": dates, "close": close.clip(1)})


def _session_stamps(naive_days: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """The equities store's real key: ET midnight carried as a UTC instant.

    Verified against the live store on 2026-09-12 — all 458 price frames are
    ``datetime64[ns, UTC]``, 408,920 bars stamped ``04:00:00`` (EDT) and
    229,745 stamped ``05:00:00`` (EST).
    """
    return naive_days.tz_localize("America/New_York").tz_convert("UTC")


class TestTheProductionPairMustMeet:
    """A UTC session stamp and a naive factor day describe the same session."""

    def _run(self, aware: bool) -> tuple[pd.DataFrame, pd.DataFrame]:
        factors = _factor_frame()
        days = factors.index
        stamps = _session_stamps(days) if aware else days
        prices = {"AAPL": _price_frame("AAPL", stamps), "MSFT": _price_frame("MSFT", stamps)}
        fwd = pd.DataFrame(
            {
                "date": [stamps[400], stamps[400], stamps[450]],
                "ticker": ["AAPL", "MSFT", "AAPL"],
                "fwd_return": [0.15, 0.10, -0.05],
            }
        )
        out = TargetGenerator().residualize_with_betas(
            fwd, prices, factors, horizon=126, window=252
        )
        return fwd, out

    def test_an_aware_session_stamp_against_a_naive_factor_day_residualizes(self) -> None:
        """The exact production pair. This is the row that measured 0/105,139."""
        fwd, out = self._run(aware=True)
        moved = int((out["fwd_return"].to_numpy() != fwd["fwd_return"].to_numpy()).sum())
        assert moved == 3, (
            f"{moved} of 3 rows residualized. A tz-aware UTC session stamp and a "
            "tz-naive factor day name the same NYSE session; if they do not meet, "
            "the two indexes are on different bases again (#2108)."
        )

    def test_the_naive_pair_the_old_fixtures_used_still_works(self) -> None:
        """The pre-existing fixture's shape must not regress while fixing the real one."""
        fwd, out = self._run(aware=False)
        moved = int((out["fwd_return"].to_numpy() != fwd["fwd_return"].to_numpy()).sum())
        assert moved == 3

    def test_both_spellings_of_the_same_session_give_the_same_answer(self) -> None:
        """The basis is the point: the label's clock must not change the number.

        This is the assertion a mere "did anything move?" test cannot make. A
        fix that merely coerced both sides to *some* common label — UTC
        midnight, say — would move rows and still be answering a different
        question for any bar stamped outside 00:00-19:00 ET.
        """
        _, naive_out = self._run(aware=False)
        _, aware_out = self._run(aware=True)
        np.testing.assert_allclose(
            aware_out["fwd_return"].to_numpy(),
            naive_out["fwd_return"].to_numpy(),
            rtol=0,
            atol=0,
        )

    def test_an_est_stamp_lands_on_the_same_session_as_an_edt_one(self) -> None:
        """05:00Z in winter and 04:00Z in summer are both ET midnight.

        A fixed ``+4h`` offset — the shape the pre-fix code effectively had —
        is right for 8 months a year and an hour wrong for the other 4.
        """
        from sibyl.civil import Basis, civil_day_index

        winter = pd.DatetimeIndex(["2024-01-16 05:00:00"]).tz_localize("UTC")
        summer = pd.DatetimeIndex(["2024-07-18 04:00:00"]).tz_localize("UTC")
        assert (
            civil_day_index(winter, Basis.NYSE_SESSION)[0].date()
            == pd.Timestamp("2024-01-16").date()
        )
        assert (
            civil_day_index(summer, Basis.NYSE_SESSION)[0].date()
            == pd.Timestamp("2024-07-18").date()
        )


class TestEmptyIsNotShort:
    """An empty intersection and a short one had the same consequence: silence."""

    def test_overlapping_ranges_with_no_shared_label_raise(self) -> None:
        """Two grids that interleave. No amount of history would fix this."""
        factors = _factor_frame(start="2022-01-03", n=700)
        mondays = pd.DatetimeIndex([d for d in factors.index if d.weekday() == 0])
        tuesdays = pd.DatetimeIndex([d for d in factors.index if d.weekday() == 1])
        factors = factors.loc[mondays]
        prices = {"AAPL": _price_frame("AAPL", tuesdays)}
        fwd = pd.DataFrame({"date": [tuesdays[80]], "ticker": ["AAPL"], "fwd_return": [0.15]})
        with pytest.raises(ValueError, match="overlapping date ranges") as exc:
            TargetGenerator().residualize_with_betas(fwd, prices, factors)
        msg = str(exc.value)
        assert "2108" in msg
        # The two dtypes are the diagnosis; a message without them sends the
        # reader back to a REPL to find out what it already knew.
        assert msg.count("dtype=") == 2, msg

    def test_a_genuinely_short_overlap_still_skips_quietly(self) -> None:
        """A young listing has nothing wrong with it. No raise, no warning."""
        factors = _factor_frame(start="2022-01-03", n=700)
        # 40 shared sessions: non-empty, and below the max(60, 252//4)=63 floor.
        short = factors.index[:40]
        prices = {"AAPL": _price_frame("AAPL", _session_stamps(short))}
        fwd = pd.DataFrame(
            {
                "date": [_session_stamps(short)[-1]],
                "ticker": ["AAPL"],
                "fwd_return": [0.15],
            }
        )
        tg = TargetGenerator()
        logger = logging.getLogger("sibyl.domains.equities.labeling")
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append  # type: ignore[method-assign]
        handler.setLevel(logging.WARNING)
        logger.addHandler(handler)
        try:
            out = tg.residualize_with_betas(fwd, prices, factors)
        finally:
            logger.removeHandler(handler)

        assert out["fwd_return"].iloc[0] == pytest.approx(0.15)
        # One WARNING is expected and only one: the end-of-run "changed NOTHING"
        # tally. A short overlap must not produce a per-ticker or per-row alarm.
        warnings = [r for r in records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
        assert "changed NOTHING" in warnings[0].getMessage()

    def test_the_no_op_tally_names_the_reason(self) -> None:
        """0 of N rows moved must say WHY, not just that the mean shift was 0.0000."""
        factors = _factor_frame(start="2022-01-03", n=700)
        short = factors.index[:40]
        prices = {"AAPL": _price_frame("AAPL", _session_stamps(short))}
        fwd = pd.DataFrame(
            {"date": [_session_stamps(short)[-1]], "ticker": ["AAPL"], "fwd_return": [0.15]}
        )
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append  # type: ignore[method-assign]
        logger = logging.getLogger("sibyl.domains.equities.labeling")
        logger.addHandler(handler)
        try:
            TargetGenerator().residualize_with_betas(fwd, prices, factors)
        finally:
            logger.removeHandler(handler)
        msg = next(r.getMessage() for r in records if "changed NOTHING" in r.getMessage())
        assert "1 short overlap" in msg, msg
        assert "RAW forward returns" in msg

    def test_histories_that_never_meet_warn_instead_of_raising(self) -> None:
        """A delisted name against a truncated factor file is data, not a defect."""
        factors = _factor_frame(start="2024-01-02", n=400)
        old = pd.bdate_range("2015-01-02", periods=400)
        prices = {"AAPL": _price_frame("AAPL", _session_stamps(old))}
        fwd = pd.DataFrame(
            {"date": [_session_stamps(old)[-1]], "ticker": ["AAPL"], "fwd_return": [0.15]}
        )
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append  # type: ignore[method-assign]
        logger = logging.getLogger("sibyl.domains.equities.labeling")
        logger.addHandler(handler)
        try:
            out = TargetGenerator().residualize_with_betas(fwd, prices, factors)
        finally:
            logger.removeHandler(handler)
        assert out["fwd_return"].iloc[0] == pytest.approx(0.15)
        assert any("no overlapping dates at all" in r.getMessage() for r in records), [
            r.getMessage() for r in records
        ]


class TestTheAdjustmentIsPinnedToArithmetic:
    """ "Did anything move?" is a weak assertion — it survived a window shift.

    Every test above checks that residualization changed the target. None of
    them checks it changed it by the RIGHT amount, so a mutation moving the
    forward window from ``iloc[1 : h+1]`` (the session AFTER the decision, the
    point-in-time convention) to ``iloc[0 : h]`` passed the whole file. Both
    windows this function joins are reconstructed here from the fixture and the
    answer is pinned to the number.
    """

    def test_the_residual_is_raw_minus_beta_times_the_forward_factor_return(self) -> None:
        horizon, window, at = 126, 252, 500
        factors = _factor_frame(start="2022-01-03", n=700)
        stamps = _session_stamps(factors.index)
        prices = {"AAPL": _price_frame("AAPL", stamps)}
        raw = 0.15
        fwd = pd.DataFrame({"date": [stamps[at]], "ticker": ["AAPL"], "fwd_return": [raw]})

        out = TargetGenerator().residualize_with_betas(
            fwd, prices, factors, horizon=horizon, window=window
        )

        # Rebuild both windows independently, in naive session labels.
        rets = prices["AAPL"].set_index("date")["close"].pct_change().dropna()
        rets.index = factors.index[1:]  # same sessions, one dropped by pct_change
        trail = rets.loc[: factors.index[at]].tail(window)
        ftrail = factors[FACTOR_COLS].loc[: factors.index[at]].tail(window)
        common = trail.index.intersection(ftrail.index)
        assert len(common) == window, "fixture must supply a full trailing window"
        X = ftrail.loc[common].to_numpy()
        betas = np.linalg.solve(X.T @ X, X.T @ trail.loc[common].to_numpy())
        # The forward window opens the session AFTER the decision date.
        cum = ((1 + factors[FACTOR_COLS].iloc[at + 1 : at + 1 + horizon]).prod() - 1).to_numpy()

        assert out["fwd_return"].iloc[0] == pytest.approx(raw - float(betas @ cum))


class TestTheForwardSliceStartsOnTheRightSession:
    """The same mismatch shifted the forward window, where `.loc` hid it.

    `.loc[dt:]` on a naive factor index with a naive `2024-07-18 04:00:00` key
    starts at 2024-07-19, because 04:00 sorts AFTER that day's 00:00 row. The
    intersection bug was fatal and loud once you looked; this one silently
    dropped a session off the front of every forward window and would have
    survived the intersection fix on its own.
    """

    def test_the_forward_window_includes_the_row_s_own_session(self) -> None:
        factors = _factor_frame(start="2022-01-03", n=400)
        stamps = _session_stamps(factors.index)
        at = 300
        fwd = pd.DataFrame({"date": [stamps[at]], "ticker": ["AAPL"], "fwd_return": [0.0]})
        out = TargetGenerator().compute_multi_factor_residual(fwd, factors, window=252)
        # compute_multi_factor_residual subtracts the cumulative Mkt-RF over
        # `factors.loc[dt:].head(h)`, which must START at the row's own session.
        h = min(252, max(21, len(factors.index[at:]) - 1))
        expected = (1 + factors["Mkt-RF"].iloc[at : at + h]).prod() - 1
        assert out["fwd_return"].iloc[0] == pytest.approx(-expected)
        # and NOT the off-by-one window the tz-stripped key produced
        off_by_one = (1 + factors["Mkt-RF"].iloc[at + 1 : at + 1 + h]).prod() - 1
        assert out["fwd_return"].iloc[0] != pytest.approx(-off_by_one)
