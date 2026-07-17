"""ADR-025 §4 live-secondary comparison logic (pure)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from sibyl.autopilot.live_secondary import (
    DEFAULT_ANCHOR_EXCESS,
    FORWARD_CHECKPOINTS,
    LiveSecondaryVerdict,
    PregameEvent,
    brier,
    build_windows,
    evaluate_forward_gate,
    evaluate_live_secondary,
    make_nhl_game_start_resolver,
    mlb_game_start_utc,
    reduce_pregame_events,
    scaled_tolerance,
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


class TestNhlGameStartResolver:
    """The NHL forward-gate wiring (2026-07-17): resolve the scheduled start
    from nhl_games.game_start_utc keyed on the FULL contract_id (the bare
    event_ticker lacks the -TEAM suffix NHLContractParser needs)."""

    # KXNHLGAME-<yy><MON><dd><AWAY><HOME>-<TEAM>; here away=TOR home=MTL, 2026-10-07
    NHL_CID = "KXNHLGAME-26OCT07TORMTL-TOR"
    NHL_EVENT = "KXNHLGAME-26OCT07TORMTL"

    def _query(self, calls, *, start=None):
        def q(sql, params):
            calls.append((sql, params))
            home, away = params[0], params[1]
            if home == "MTL" and away == "TOR" and start is not None:
                return {"game_start_utc": start}
            return None

        return q

    def test_resolves_from_contract_id_via_nhl_games(self):
        calls: list = []
        gs = _utc(2026, 10, 7, 23, 10)  # tz-aware
        resolve = make_nhl_game_start_resolver(self._query(calls, start=gs))
        got = resolve(self.NHL_EVENT, self.NHL_CID)
        assert got == gs
        # queried on the parsed (home, away, date) with the ±1-day window params
        (_, params) = calls[0]
        assert params[0] == "MTL" and params[1] == "TOR"
        assert params[2] == "2026-10-07" and params[4] == "2026-10-07"

    def test_bare_event_ticker_without_contract_id_is_none(self):
        # the -TEAM-less event_ticker can't be parsed → no lookup, drops
        calls: list = []
        resolve = make_nhl_game_start_resolver(self._query(calls, start=_utc(2026, 10, 7, 23, 0)))
        assert resolve(self.NHL_EVENT, None) is None
        assert calls == []  # never queried

    def test_game_not_in_db_is_none(self):
        resolve = make_nhl_game_start_resolver(self._query([], start=None))
        assert resolve(self.NHL_EVENT, self.NHL_CID) is None

    def test_unparseable_contract_is_none(self):
        calls: list = []
        resolve = make_nhl_game_start_resolver(self._query(calls))
        assert resolve("GARBAGE", "NOT-AN-NHL-TICKER") is None
        assert calls == []

    def test_memoized_per_contract_id(self):
        calls: list = []
        resolve = make_nhl_game_start_resolver(self._query(calls, start=_utc(2026, 10, 7, 23, 0)))
        resolve(self.NHL_EVENT, self.NHL_CID)
        resolve(self.NHL_EVENT, self.NHL_CID)
        assert len(calls) == 1  # second call served from cache

    def test_naive_db_timestamp_assumed_utc(self):
        naive = datetime(2026, 10, 7, 23, 10)  # no tzinfo
        resolve = make_nhl_game_start_resolver(self._query([], start=naive))
        got = resolve(self.NHL_EVENT, self.NHL_CID)
        assert got is not None and got.tzinfo is not None
        assert got == _utc(2026, 10, 7, 23, 10)

    def test_query_exception_is_failsoft_none_and_logged(self, monkeypatch):
        # fail-soft (returns None, never raises) AND logs a warning so a
        # SYSTEMIC failure is grep-able instead of hiding as "no data yet"
        # (panel-flagged observability gap).
        import sibyl.autopilot.live_secondary as ls

        warnings: list = []
        monkeypatch.setattr(ls.logger, "warning", lambda *a, **k: warnings.append((a, k)))

        def boom(sql, params):
            raise RuntimeError("db down")

        resolve = make_nhl_game_start_resolver(boom)
        assert resolve(self.NHL_EVENT, self.NHL_CID) is None  # never raises
        assert len(warnings) == 1 and warnings[0][0][0] == "nhl_game_start_resolve_failed"


class TestReduceWithNhlResolver:
    """reduce_pregame_events threading a custom (event_ticker, contract_id)
    resolver: dedup stays on the event_ticker, game_start comes from the
    resolver (which reads contract_id for NHL)."""

    EVENT = "KXNHLGAME-26OCT07TORMTL"
    CID_A = "KXNHLGAME-26OCT07TORMTL-TOR"
    CID_B = "KXNHLGAME-26OCT07TORMTL-MTL"

    @staticmethod
    def _resolver(start):
        # resolves ONLY when a contract_id is present (NHL semantics)
        return lambda et, cid: start if cid else None

    def test_resolves_from_contract_id_and_dedups_by_event(self):
        gs = _utc(2026, 10, 7, 23, 10)
        rows = [
            (self.EVENT, 0.4, True, _utc(2026, 10, 7, 12, 0), 0.5, self.CID_A),
            # both sides of the SAME game share the event_ticker → one event
            (self.EVENT, 0.6, True, _utc(2026, 10, 7, 20, 0), 0.55, self.CID_B),
        ]
        events, n_nf, n_unp = reduce_pregame_events(rows, game_start_resolver=self._resolver(gs))
        assert len(events) == 1 and n_nf == 0 and n_unp == 0
        assert events[0].prob == 0.6  # last pre-game row wins
        assert events[0].game_start == gs

    def test_lookahead_dropped_under_custom_resolver(self):
        gs = _utc(2026, 10, 7, 23, 10)
        rows = [
            (self.EVENT, 0.6, True, _utc(2026, 10, 7, 20, 0), 0.5, self.CID_A),  # pre-game
            (self.EVENT, 0.9, True, _utc(2026, 10, 8, 1, 0), 0.5, self.CID_A),  # in-play
        ]
        events, n_nf, _ = reduce_pregame_events(rows, game_start_resolver=self._resolver(gs))
        assert len(events) == 1 and n_nf == 1
        assert events[0].prob == 0.6

    def test_unresolvable_rows_counted_unparseable(self):
        # resolver returns None (e.g. contract missing) → dropped as unparseable
        rows = [(self.EVENT, 0.6, True, _utc(2026, 10, 7, 20, 0), 0.5, None)]
        events, n_nf, n_unp = reduce_pregame_events(rows, game_start_resolver=self._resolver(None))
        assert events == [] and n_unp == 1

    def test_none_event_ticker_dropped_not_crashed(self):
        # game_start resolvable from contract but the dedup key is missing
        gs = _utc(2026, 10, 7, 23, 10)
        rows = [(None, 0.6, True, _utc(2026, 10, 7, 20, 0), 0.5, self.CID_A)]
        events, _, n_unp = reduce_pregame_events(rows, game_start_resolver=self._resolver(gs))
        assert events == [] and n_unp == 1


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


# ── ADR-025 look-1 amendment: market baseline (operator sign-off 2026-07-15) ──


def _mev(event, prob, outcome, market=None, ts_hour=10):
    from datetime import UTC, datetime

    from sibyl.autopilot.live_secondary import PregameEvent

    return PregameEvent(
        event=event,
        prob=prob,
        outcome=outcome,
        predicted_at=datetime(2026, 7, 20, ts_hour, tzinfo=UTC),
        game_start=datetime(2026, 7, 20, 23, tzinfo=UTC),
        market_prob=market,
    )


class TestMarketBaseline:
    def test_pass_when_model_beats_market_and_under_ceiling(self):
        from sibyl.autopilot.live_secondary import evaluate_market_baseline

        # model near-perfect, market mediocre → PASS
        events = [_mev(f"G{i}", 0.9, True, market=0.6) for i in range(10)]
        v = evaluate_market_baseline(events, n_target=10, tolerance=0.01, brier_ceiling=0.25)
        assert v.verdict == "PASS" and v.delta < 0 and v.n_used == 10

    def test_fail_on_regression_vs_market(self):
        from sibyl.autopilot.live_secondary import evaluate_market_baseline

        # model mediocre, market near-perfect → FAIL (regression)
        events = [_mev(f"G{i}", 0.6, True, market=0.95) for i in range(10)]
        v = evaluate_market_baseline(events, n_target=10, tolerance=0.01, brier_ceiling=0.25)
        assert v.verdict == "FAIL" and "regresses" in v.reason

    def test_fail_on_absolute_ceiling_even_if_not_regressing(self):
        from sibyl.autopilot.live_secondary import evaluate_market_baseline

        # both awful — model doesn't regress vs market but breaches the ceiling
        events = [_mev(f"G{i}", 0.5, True, market=0.5) for i in range(10)]
        v = evaluate_market_baseline(events, n_target=10, tolerance=0.01, brier_ceiling=0.20)
        assert v.verdict == "FAIL" and "ceiling" in v.reason

    def test_insufficient_n_is_provisional(self):
        from sibyl.autopilot.live_secondary import evaluate_market_baseline

        events = [_mev(f"G{i}", 0.9, True, market=0.6) for i in range(4)]
        v = evaluate_market_baseline(events, n_target=100, tolerance=0.01)
        assert v.verdict == "INSUFFICIENT_N" and v.provisional and v.n_used == 4

    def test_events_without_market_quote_are_counted_not_guessed(self):
        from sibyl.autopilot.live_secondary import evaluate_market_baseline

        events = [_mev("G1", 0.9, True, market=0.6), _mev("G2", 0.9, True, market=None)]
        v = evaluate_market_baseline(events, n_target=1, tolerance=0.01)
        assert v.n_used == 1 and v.n_no_market == 1

    def test_window_selects_first_n_with_quote_skipping_unquoted(self):
        from sibyl.autopilot.live_secondary import evaluate_market_baseline

        # early games lack quotes; the window must be the chronologically
        # first n_target PAIRABLE games, not the first n_target overall
        events = [
            _mev("G1", 0.9, True, market=None),
            _mev("G2", 0.9, True, market=0.6),
            _mev("G3", 0.9, True, market=None),
            _mev("G4", 0.9, True, market=0.6),
            _mev("G5", 0.9, True, market=0.6),
        ]
        v = evaluate_market_baseline(events, n_target=2, tolerance=0.01)
        assert v.verdict == "PASS" and v.n_used == 2 and v.n_no_market == 2

    def test_all_events_without_market_quote(self):
        from sibyl.autopilot.live_secondary import evaluate_market_baseline

        events = [_mev(f"G{i}", 0.9, True, market=None) for i in range(10)]
        v = evaluate_market_baseline(events, n_target=5)
        assert v.verdict == "INSUFFICIENT_N" and v.provisional
        assert v.n_used == 0 and v.n_no_market == 10 and v.delta is None

    def test_fail_reason_combines_regression_and_ceiling(self):
        from sibyl.autopilot.live_secondary import evaluate_market_baseline

        # model awful AND worse than a good market → both clauses in the reason
        events = [_mev(f"G{i}", 0.3, True, market=0.9) for i in range(10)]
        v = evaluate_market_baseline(events, n_target=10, tolerance=0.01, brier_ceiling=0.25)
        assert v.verdict == "FAIL" and "regresses" in v.reason and "ceiling" in v.reason

    def test_nonpositive_n_target_raises(self):
        from sibyl.autopilot.live_secondary import evaluate_market_baseline

        with pytest.raises(ValueError, match="positive"):
            evaluate_market_baseline([_mev("G1", 0.9, True, market=0.6)], n_target=0)

    def test_reduce_passes_market_through_five_tuples(self):
        from datetime import UTC, datetime

        from sibyl.autopilot.live_secondary import reduce_pregame_events

        # a real MLB ticker (18:10 UTC start); predicted pre-game at 12:00
        rows = [
            (
                "KXMLBGAME-26JUL201410LAAMIN",
                0.7,
                True,
                datetime(2026, 7, 20, 12, 0, tzinfo=UTC),
                0.55,
            )
        ]
        events, n_nf, n_unp = reduce_pregame_events(rows)
        assert len(events) == 1 and events[0].market_prob == 0.55
        # legacy 4-tuples still work (market_prob defaults None)
        rows4 = [
            ("KXMLBGAME-26JUL201410LAAMIN", 0.7, True, datetime(2026, 7, 20, 12, 0, tzinfo=UTC))
        ]
        events4, _, _ = reduce_pregame_events(rows4)
        assert events4[0].market_prob is None

    def test_reduce_last_pregame_row_wins_including_its_missing_quote(self):
        from datetime import UTC, datetime

        from sibyl.autopilot.live_secondary import reduce_pregame_events

        # Pairing is on the DECISION-TIME row: the LAST pre-game forecast per
        # game wins, and if that row lacks a quote the game is unpairable —
        # even when an earlier pre-game row had one.
        t = "KXMLBGAME-26JUL201410LAAMIN"
        rows = [
            (t, 0.6, True, datetime(2026, 7, 20, 10, 0, tzinfo=UTC), 0.55),
            (t, 0.7, True, datetime(2026, 7, 20, 12, 0, tzinfo=UTC), None),
        ]
        events, _, _ = reduce_pregame_events(rows)
        assert len(events) == 1
        assert events[0].prob == 0.7 and events[0].market_prob is None


# ── ADR-025 §4 codification: forward gate (2026-07-16, panel 6/6) ─────────────


def _fev(n: int, model: float, market: float | None, outcome: bool = True):
    """n paired events with constant model/market probs (excess is then
    exactly brier(model) - brier(market) at every prefix window)."""
    return [_mev(f"G{i}", model, outcome, market=market) for i in range(n)]


class TestScaledTolerance:
    def test_final_checkpoint_is_base(self):
        assert scaled_tolerance(100, base=0.01, n_full=100) == pytest.approx(0.01)

    def test_sqrt_scaling(self):
        assert scaled_tolerance(25, base=0.01, n_full=100) == pytest.approx(0.02)
        assert scaled_tolerance(19, base=0.01, n_full=100) == pytest.approx(0.0229415, abs=1e-6)

    def test_nonpositive_raises(self):
        with pytest.raises(ValueError, match="positive"):
            scaled_tolerance(0)
        with pytest.raises(ValueError, match="positive"):
            scaled_tolerance(10, n_full=0)


class TestForwardGate:
    def test_accumulating_below_first_checkpoint(self):
        v = evaluate_forward_gate(_fev(10, 0.9, 0.9))
        assert v.verdict == "ACCUMULATING"
        assert v.results == () and v.failed_at is None
        assert "10/19" in v.reason and "default-stick" in v.reason

    def test_fail_at_first_checkpoint_renders_auto_revoke(self):
        # model brier 0.16 vs market 0.01 → excess +0.15 >> bound(19)
        v = evaluate_forward_gate(_fev(19, 0.6, 0.9))
        assert v.verdict == "FAIL" and v.failed_at == 19
        assert len(v.results) == 1 and v.results[0].breach
        assert "auto-revoke" in v.reason

    def test_held_checkpoint_then_accumulating(self):
        # excess 0 holds at n=19; 30 < 50 → still accumulating
        v = evaluate_forward_gate(_fev(30, 0.9, 0.9))
        assert v.verdict == "ACCUMULATING"
        assert len(v.results) == 1 and not v.results[0].breach
        assert "30/50" in v.reason

    def test_pass_renders_only_at_final_checkpoint(self):
        # all-held below the final checkpoint is NOT a PASS
        v60 = evaluate_forward_gate(_fev(60, 0.9, 0.9))
        assert v60.verdict == "ACCUMULATING" and len(v60.results) == 2
        v100 = evaluate_forward_gate(_fev(100, 0.9, 0.9))
        assert v100.verdict == "PASS" and len(v100.results) == 3
        assert v100.failed_at is None

    def test_tau_scaling_wide_early_strict_late(self):
        # excess +0.008: inside bound(19)=+0.0133 but outside bound(50)=+0.0045
        model = 1.0 - 0.018**0.5  # brier_model = 0.018; market 0.9 → 0.01
        v = evaluate_forward_gate(_fev(50, model, 0.9))
        assert v.verdict == "FAIL" and v.failed_at == 50
        assert not v.results[0].breach and v.results[1].breach

    def test_anchor_binds_at_final(self):
        # excess +0.001: held at 19/50, breaches bound(100) = -0.0096+0.01 = +0.0004
        model = 1.0 - 0.011**0.5  # brier_model = 0.011; market 0.9 → 0.01
        v = evaluate_forward_gate(_fev(100, model, 0.9))
        assert v.verdict == "FAIL" and v.failed_at == 100
        assert [r.breach for r in v.results] == [False, False, True]

    def test_ceiling_applies_at_final_checkpoint_only(self):
        # excess 0 everywhere, but absolute Brier 0.36 > ceiling 0.25
        v50 = evaluate_forward_gate(_fev(50, 0.4, 0.4))
        assert v50.verdict == "ACCUMULATING"  # early checkpoints: no ceiling
        assert not any(r.ceiling_breach for r in v50.results)
        v100 = evaluate_forward_gate(_fev(100, 0.4, 0.4))
        assert v100.verdict == "FAIL" and v100.failed_at == 100
        assert v100.results[-1].ceiling_breach and "ceiling" in v100.reason

    def test_ceiling_none_disables_guardrail(self):
        v = evaluate_forward_gate(_fev(100, 0.4, 0.4), brier_ceiling=None)
        assert v.verdict == "PASS"

    def test_unquoted_events_skipped_and_counted(self):
        events = _fev(19, 0.9, 0.9) + _fev(5, 0.9, None)
        v = evaluate_forward_gate(events)
        assert v.n_paired == 19 and v.n_no_market == 5
        assert len(v.results) == 1  # checkpoint 19 reached on PAIRED count

    def test_defaults_match_adr(self):
        v = evaluate_forward_gate(_fev(1, 0.9, 0.9))
        assert v.anchor_excess == DEFAULT_ANCHOR_EXCESS == pytest.approx(-0.0096)
        assert v.checkpoints == FORWARD_CHECKPOINTS == (19, 50, 100)
        assert v.brier_ceiling == 0.25 and v.base_tolerance == 0.01

    def test_bad_checkpoints_raise(self):
        with pytest.raises(ValueError, match="non-empty"):
            evaluate_forward_gate([], checkpoints=())
        with pytest.raises(ValueError, match="increasing"):
            evaluate_forward_gate([], checkpoints=(50, 19))
        with pytest.raises(ValueError, match="increasing"):
            evaluate_forward_gate([], checkpoints=(19, 19, 50))
        with pytest.raises(ValueError, match="increasing"):
            evaluate_forward_gate([], checkpoints=(0, 19))

    def test_to_dict_json_serializable(self):
        v = evaluate_forward_gate(_fev(19, 0.9, 0.9))
        payload = json.dumps(v.to_dict())
        assert '"verdict"' in payload and '"results"' in payload

    def test_nonfinite_probability_raises_never_evades(self):
        # NaN > bound is False — a NaN would silently evade every breach test
        # (the #1331/#1352/#1363 sentinel class). Must fail LOUD instead.
        events = _fev(19, 0.9, 0.9)
        nan_model = events[:18] + [_mev("GNAN", float("nan"), True, market=0.9)]
        with pytest.raises(ValueError, match="non-finite"):
            evaluate_forward_gate(nan_model)
        nan_market = events[:18] + [_mev("GNAN", 0.9, True, market=float("nan"))]
        with pytest.raises(ValueError, match="non-finite"):
            evaluate_forward_gate(nan_market)
