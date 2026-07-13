"""ADR-025 §4 live-secondary comparison logic (pure)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.autopilot.live_secondary import (
    LiveSecondaryVerdict,
    PregameEvent,
    brier,
    build_windows,
    evaluate_live_secondary,
    mlb_game_start_utc,
    reduce_pregame_events,
)


def _utc(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


def _pairs(probs_outcomes: list[tuple[float, bool]]) -> list[tuple[float, bool]]:
    return probs_outcomes


def _perfect(n: int) -> list[tuple[float, bool]]:
    # alternating certain-correct predictions -> Brier 0
    return [(1.0, True) if i % 2 == 0 else (0.0, False) for i in range(n)]


def _coinflip(n: int) -> list[tuple[float, bool]]:
    # 0.5 on everything -> Brier 0.25 regardless of outcomes
    return [(0.5, i % 2 == 0) for i in range(n)]


class TestBrier:
    def test_empty_is_none(self):
        assert brier([]) is None

    def test_perfect_is_zero(self):
        assert brier(_perfect(10)) == 0.0

    def test_coinflip_is_quarter(self):
        assert brier(_coinflip(10)) == 0.25


class TestEvaluateLiveSecondary:
    def test_pass_when_candidate_better(self):
        v = evaluate_live_secondary(_perfect(100), _coinflip(100), n_target=100)
        assert v.verdict == "PASS"
        assert v.delta is not None and v.delta < 0
        assert v.n_compared == 100
        assert not v.provisional

    def test_pass_within_tolerance_boundary(self):
        # candidate exactly +tolerance worse -> still PASS (<=)
        cand = [(0.9, True)] * 100  # brier 0.01
        inc = _perfect(100)  # brier 0.00
        v = evaluate_live_secondary(cand, inc, n_target=100, tolerance=0.01)
        assert v.delta is not None and abs(v.delta - 0.01) < 1e-12
        assert v.verdict == "PASS"

    def test_regression_beyond_tolerance(self):
        cand = _coinflip(100)  # 0.25
        inc = _perfect(100)  # 0.00
        v = evaluate_live_secondary(cand, inc, n_target=100, tolerance=0.01)
        assert v.verdict == "REGRESSION"
        assert v.delta is not None and v.delta > 0.01

    def test_insufficient_n_below_target_is_provisional(self):
        v = evaluate_live_secondary(_perfect(40), _coinflip(200), n_target=100)
        assert v.verdict == "INSUFFICIENT_N"
        assert v.provisional
        # provisional metrics still reported
        assert v.candidate_brier == 0.0
        assert v.n_compared == 40
        assert "provisional" in v.reason

    def test_windows_trimmed_to_same_length(self):
        # candidate keeps its EARLIEST rows; incumbent keeps its LATEST rows
        cand = _perfect(50) + [(0.5, True)] * 50  # later rows worse
        inc = [(0.5, True)] * 50 + _perfect(50)  # earlier rows worse
        v = evaluate_live_secondary(cand, inc[:50], n_target=100)
        # incumbent has 50 rows -> window 50; candidate window = its FIRST 50 (perfect)
        assert v.n_compared == 50
        assert v.candidate_brier == 0.0
        # incumbent window = its LAST 50 of the passed 50 (all 0.5s) -> 0.25
        assert v.incumbent_brier == 0.25

    def test_empty_candidate(self):
        v = evaluate_live_secondary([], _coinflip(100), n_target=100)
        assert v.verdict == "INSUFFICIENT_N"
        assert v.n_compared == 0
        assert v.delta is None
        assert "candidate" in v.reason

    def test_empty_incumbent(self):
        v = evaluate_live_secondary(_perfect(100), [], n_target=100)
        assert v.verdict == "INSUFFICIENT_N"
        assert "incumbent" in v.reason

    def test_to_dict_round_trip(self):
        v = evaluate_live_secondary(_perfect(100), _coinflip(100), n_target=100)
        d = v.to_dict()
        assert d["verdict"] == "PASS"
        assert isinstance(d["delta"], float)
        assert LiveSecondaryVerdict(**d) == v


class TestMlbGameStartUtc:
    def test_parses_et_to_utc_edt(self):
        # 2026-07-12 14:10 ET (EDT = UTC-4) -> 18:10 UTC
        gs = mlb_game_start_utc("KXMLBGAME-26JUL121410LAAMIN")
        assert gs == _utc(2026, 7, 12, 18, 10)

    def test_none_on_missing(self):
        assert mlb_game_start_utc(None) is None
        assert mlb_game_start_utc("") is None

    def test_none_on_non_mlb_or_malformed(self):
        assert mlb_game_start_utc("KXNHLGAME-26JUL121410XYZ") is None
        assert mlb_game_start_utc("KXMLBGAME-26XXX121410AB") is None  # bad month
        assert mlb_game_start_utc("KXMLBGAME-shortish") is None


class TestReducePregameEvents:
    def test_drops_nonforecast_and_dedups_to_last_pregame(self):
        # game starts 2026-07-12 18:10 UTC
        t = "KXMLBGAME-26JUL121410LAAMIN"
        rows = [
            (t, 0.4, True, _utc(2026, 7, 12, 12, 0)),  # pre-game, early
            (t, 0.6, True, _utc(2026, 7, 12, 17, 0)),  # pre-game, LAST -> kept
            (t, 0.9, True, _utc(2026, 7, 12, 19, 0)),  # in-play -> dropped
        ]
        events, n_nf, n_unp = reduce_pregame_events(rows)
        assert n_nf == 1 and n_unp == 0
        assert len(events) == 1
        assert events[0].prob == 0.6  # the last PRE-game prediction

    def test_post_settlement_backfill_is_dropped(self):
        # a June-30 game "predicted" on July-12 (game_start far in the past)
        t = "KXMLBGAME-26JUN302140SFAZ"  # 2026-06-30 21:40 ET
        rows = [(t, 0.5, False, _utc(2026, 7, 12, 12, 44))]
        events, n_nf, n_unp = reduce_pregame_events(rows)
        assert events == [] and n_nf == 1 and n_unp == 0

    def test_unparseable_counted(self):
        rows = [("GARBAGE-TICKER", 0.5, True, _utc(2026, 7, 12, 12, 0))]
        events, n_nf, n_unp = reduce_pregame_events(rows)
        assert events == [] and n_nf == 0 and n_unp == 1

    def test_predicted_exactly_at_start_is_dropped(self):
        # game starts 2026-07-12 18:10 UTC; predicting AT the start second is not pre-game
        t = "KXMLBGAME-26JUL121410LAAMIN"
        rows = [(t, 0.5, True, _utc(2026, 7, 12, 18, 10))]
        events, n_nf, n_unp = reduce_pregame_events(rows)
        assert events == [] and n_nf == 1

    def test_naive_predicted_at_raises(self):
        t = "KXMLBGAME-26JUL121410LAAMIN"
        naive = datetime(2026, 7, 12, 12, 0)  # no tzinfo
        with pytest.raises(ValueError, match="tz-aware"):
            reduce_pregame_events([(t, 0.5, True, naive)])

    def test_non_utc_aware_normalized(self):
        # a pre-game ET-aware predicted_at is normalized, not rejected
        from zoneinfo import ZoneInfo

        t = "KXMLBGAME-26JUL121410LAAMIN"  # 18:10 UTC start
        et = datetime(2026, 7, 12, 12, 0, tzinfo=ZoneInfo("America/New_York"))  # 16:00 UTC
        events, n_nf, _ = reduce_pregame_events([(t, 0.5, True, et)])
        assert len(events) == 1 and n_nf == 0

    def test_sorted_by_game_start(self):
        early = "KXMLBGAME-26JUL121200AABB"  # 12:00 ET
        late = "KXMLBGAME-26JUL121600CCDD"  # 16:00 ET
        rows = [
            (late, 0.5, True, _utc(2026, 7, 12, 15, 0)),
            (early, 0.5, True, _utc(2026, 7, 12, 11, 0)),
        ]
        events, _, _ = reduce_pregame_events(rows)
        assert [e.event for e in events] == [early, late]


def _ev(ticker, prob, outcome, gs_hour):
    gs = _utc(2026, 7, 12, gs_hour, 0)
    return PregameEvent(ticker, prob, outcome, gs, gs)


class TestBuildWindows:
    def test_candidate_first_incumbent_preceding_nonoverlapping(self):
        # candidate games start at hours 10, 11; incumbent at 8, 9 (before), 12 (after)
        cand = [_ev("c10", 1.0, True, 10), _ev("c11", 0.0, False, 11)]
        inc = [_ev("i8", 0.5, True, 8), _ev("i9", 0.5, False, 9), _ev("i12", 0.5, True, 12)]
        cw, iw = build_windows(cand, inc, n_target=100)
        assert cw == [(1.0, True), (0.0, False)]
        # only incumbent games BEFORE the candidate's first (hour 10) qualify
        assert iw == [(0.5, True), (0.5, False)]

    def test_incumbent_keeps_latest_n_before_boundary(self):
        cand = [_ev("c10", 1.0, True, 10)]
        inc = [_ev("i6", 0.1, True, 6), _ev("i7", 0.2, True, 7), _ev("i8", 0.3, True, 8)]
        cw, iw = build_windows(cand, inc, n_target=2)
        # latest 2 before hour 10, chronological
        assert iw == [(0.2, True), (0.3, True)]

    def test_empty_candidate_yields_empty_windows(self):
        # no candidate → nothing to compare; incumbent window is NOT returned
        cw, iw = build_windows([], [_ev("i8", 0.5, True, 8)], n_target=100)
        assert cw == []
        assert iw == []

    def test_nonpositive_n_target_raises(self):
        with pytest.raises(ValueError, match="positive"):
            build_windows([_ev("c10", 1.0, True, 10)], [], n_target=0)
