"""Per-domain settler factories — happy / skip / error paths.

Covers the 5 settlers added 2026-05-24 to close the flywheel gap
where 5/8 domains held paper positions that never emitted
``SettlementEvent``: mlb, nfl, weather, equities, futures.

The existing crypto / nhl / economics settlers are covered elsewhere
(``tests/unit/monitoring/test_pnl_settlement.py`` for crypto, the
``TestEconomicsSettlerRateCuts`` class in ``test_factory.py`` for
economics, and the NHL pattern is mirrored by MLB below).
"""

from __future__ import annotations

import itertools
import logging
import string
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from sibyl.cli import factory as factory_mod

# ---------------------------------------------------------------------
# MLB settler — mirror of NHL pattern, queries mlb_games
# ---------------------------------------------------------------------


class _StubDB:
    """Stand-in for ``SibylDatabase``. Mirrors the REAL interface (both
    fetch_one and fetch_all exist on SibylDatabase) — a stub exposing a
    method the real class lacks is how the routing_health phantom-method
    bug shipped (ADR-025)."""

    def __init__(self, rows=None, row=None, *, raise_exc: Exception | None = None) -> None:
        self._rows = rows if rows is not None else ([] if row is None else [row])
        self._raise = raise_exc
        self.calls: list[tuple[str, tuple]] = []

    def fetch_all(self, sql, params):
        self.calls.append((sql, params))
        if self._raise is not None:
            raise self._raise
        return self._rows

    def fetch_one(self, sql, params):
        self.calls.append((sql, params))
        if self._raise is not None:
            raise self._raise
        return self._rows[0] if self._rows else None


class TestMLBSettler:
    # Rows are (home_score, away_score, status) via fetch_all, EXACT ticker
    # date only: KXMLBGAME tickers encode the UTC start, mlb_games stores
    # the UTC date — identical by construction (panel round + empirical
    # verification 2026-07-12; a date window would import wrong-game
    # vectors from consecutive-day series).

    @pytest.fixture(autouse=True)
    def _kalshi_unreachable(self, monkeypatch):
        """Default: the Kalshi-fallback batch resolves NOTHING (as when creds
        are absent) — every hold-path test keeps its pre-fallback semantics.
        Fallback tests override with an explicit stub."""
        monkeypatch.setattr(
            factory_mod,
            "_kalshi_results_sync",
            lambda cids: dict.fromkeys(cids, None),
        )

    def test_settles_completed_game_home_winner(self):
        # KXMLBGAME-26MAY112210SFLAD-LAD → LAD home, SF away, betting on LAD.
        db = _StubDB(rows=[(5, 2, "Final")])
        settle = factory_mod._make_mlb_settler(db=db)
        cid = "KXMLBGAME-26MAY112210SFLAD-LAD"
        assert settle({cid}) == [(cid, True)]

    def test_settles_completed_game_away_winner_picked_home(self):
        db = _StubDB(rows=[(2, 5, "Final")])
        settle = factory_mod._make_mlb_settler(db=db)
        cid = "KXMLBGAME-26MAY112210SFLAD-LAD"
        assert settle({cid}) == [(cid, False)]

    def test_divergent_kalshi_codes_map_to_db_codes(self):
        # THE zombie class behind the 2026-07-06..12 freeze: Kalshi AZ/SF/
        # SD/KC/TB/WSH vs BR-style ARI/SFG/SDP/KCR/TBR/WSN — the query must
        # carry the DB codes or the position NEVER settles.
        db = _StubDB(rows=[(3, 5, "Final")])
        settle = factory_mod._make_mlb_settler(db=db)
        cid = "KXMLBGAME-26JUN231945AZSTL-AZ"  # AZ away @ STL home, bet AZ
        assert settle({cid}) == [(cid, True)]  # away won 5-3
        sql, params = db.calls[0]
        assert "STL" in params and "ARI" in params  # AZ → ARI mapped
        assert "AZ" not in params
        assert "game_date = %s" in sql  # exact date, no window

    def test_query_uses_exact_ticker_date(self):
        db = _StubDB(rows=[(5, 2, "Final")])
        settle = factory_mod._make_mlb_settler(db=db)
        settle({"KXMLBGAME-26MAY112210SFLAD-LAD"})
        sql, params = db.calls[0]
        assert "game_date = %s" in sql
        assert "2026-05-11" in [str(x) for x in params]

    def test_doubleheader_split_never_guesses(self):
        db = _StubDB(rows=[(5, 2, "Final"), (1, 3, "Final")])
        settle = factory_mod._make_mlb_settler(db=db)
        assert settle({"KXMLBGAME-26MAY112210SFLAD-LAD"}) == []

    def test_doubleheader_agreeing_outcomes_settle(self):
        # Same winner in both games — a WIN contract pays identically.
        db = _StubDB(rows=[(5, 2, "Final"), (4, 1, "Final")])
        settle = factory_mod._make_mlb_settler(db=db)
        cid = "KXMLBGAME-26MAY112210SFLAD-LAD"
        assert settle({cid}) == [(cid, True)]

    def test_doubleheader_with_nonfinal_sibling_waits(self):
        # The non-Final sibling could be the contract's game — never settle
        # against only the finished one (panel round).
        db = _StubDB(rows=[(5, 2, "Final"), (None, None, "In Progress")])
        settle = factory_mod._make_mlb_settler(db=db)
        assert settle({"KXMLBGAME-26MAY112210SFLAD-LAD"}) == []

    def test_unknown_contract_team_guard_exists(self):
        # A parse/mapping defect must hold, never settle False (panel round).
        import inspect

        src = inspect.getsource(factory_mod._make_mlb_settler)
        assert "team_db not in (home_db, away_db)" in src

    def test_string_scores_cast_to_int(self):
        # '10' > '2' is False for strings — scores compare numerically.
        db = _StubDB(rows=[("10", "2", "Final")])
        settle = factory_mod._make_mlb_settler(db=db)
        cid = "KXMLBGAME-26MAY112210SFLAD-LAD"
        assert settle({cid}) == [(cid, True)]

    def test_skips_unfinished_game(self):
        db = _StubDB(rows=[(3, 3, "In Progress")])
        settle = factory_mod._make_mlb_settler(db=db)
        assert settle({"KXMLBGAME-26MAY112210SFLAD-LAD"}) == []

    def test_skips_tied_game(self):
        db = _StubDB(rows=[(4, 4, "Final")])
        settle = factory_mod._make_mlb_settler(db=db)
        assert settle({"KXMLBGAME-26MAY112210SFLAD-LAD"}) == []

    def test_skips_legacy_win_contract_without_date(self):
        db = _StubDB(rows=[])
        settle = factory_mod._make_mlb_settler(db=db)
        assert settle({"KXMLB-26-WIN-NYY"}) == []

    def test_db_exception_is_logged_and_skipped(self, caplog):
        db = _StubDB(raise_exc=RuntimeError("connection lost"))
        settle = factory_mod._make_mlb_settler(db=db)
        with caplog.at_level("WARNING"):
            result = settle({"KXMLBGAME-26MAY112210SFLAD-LAD"})
        assert result == []
        assert any("mlb_settler query failed" in r.message for r in caplog.records)

    def test_sweep_emits_aggregate_observability_line(self, caplog):
        # The freeze was invisible because every miss was a bare continue.
        db = _StubDB(rows=[])
        settle = factory_mod._make_mlb_settler(db=db)
        with caplog.at_level("INFO"):
            settle({"KXMLBGAME-26MAY112210SFLAD-LAD"})
        assert any("mlb settler: attempted=1" in r.message for r in caplog.records)

    # ── Kalshi-authoritative fallback for stale unresolvable holds ──────

    def test_kalshi_fallback_resolves_stale_split_doubleheader(self, monkeypatch, caplog):
        """The SF@COL Jul-5 shape: a real twin bill with DISAGREEING outcomes
        is structurally unresolvable from date+teams — the exchange's own
        result settles it once the game is safely in the past."""
        db = _StubDB(rows=[(5, 2, "Final"), (1, 3, "Final")])
        called: list[list[str]] = []

        def _stub(cids):
            called.append(list(cids))
            return dict.fromkeys(cids, "yes")

        monkeypatch.setattr(factory_mod, "_kalshi_results_sync", _stub)
        settle = factory_mod._make_mlb_settler(db=db)
        cid = "KXMLBGAME-26MAY112210SFLAD-LAD"
        with caplog.at_level("INFO"):
            assert settle({cid}) == [(cid, True)]
        assert called == [[cid]]
        assert any("kalshi fallback resolved 1/1" in r.message for r in caplog.records)

    def test_kalshi_fallback_resolves_stale_unmatched_game(self, monkeypatch):
        """A game missing from mlb_games (ingest gap) must not hold forever."""
        db = _StubDB(rows=[])
        monkeypatch.setattr(
            factory_mod, "_kalshi_results_sync", lambda cids: dict.fromkeys(cids, "no")
        )
        settle = factory_mod._make_mlb_settler(db=db)
        cid = "KXMLBGAME-26MAY112210SFLAD-LAD"
        assert settle({cid}) == [(cid, False)]

    def test_kalshi_fallback_never_queries_recent_games(self, monkeypatch):
        """The grace window: an in-flight/last-night game must never hit the
        Kalshi fallback — its DB row simply isn't Final yet."""
        called: list[list[str]] = []
        monkeypatch.setattr(
            factory_mod,
            "_kalshi_results_sync",
            lambda cids: called.append(list(cids)) or dict.fromkeys(cids, "yes"),
        )
        today = datetime.now(UTC).strftime("%y%b%d").upper()
        cid = f"KXMLBGAME-{today}1945SFLAD-LAD"
        db = _StubDB(rows=[(5, 2, "Final"), (1, 3, "Final")])  # split DH, but TODAY
        settle = factory_mod._make_mlb_settler(db=db)
        assert settle({cid}) == []
        assert called == []

    def test_kalshi_unreachable_keeps_holding(self):
        """No creds / network / aged-out market → the hold stays a hold
        (the autouse stub returns None for every contract)."""
        db = _StubDB(rows=[(5, 2, "Final"), (1, 3, "Final")])
        settle = factory_mod._make_mlb_settler(db=db)
        assert settle({"KXMLBGAME-26MAY112210SFLAD-LAD"}) == []


# ---------------------------------------------------------------------
# NFL settler — queries `games` (unprefixed, R-ingest-maintained) for
# KXNFLGAME moneyline contracts; keys by ET kickoff date
# ---------------------------------------------------------------------


class _NFLStubDB:
    """Routes the TWO queries the NFL settler makes.

    ``games``-final-score lookup (keyed on the ET kickoff date) and the
    Super-Bowl season-resolution probe (``game_type = 'SB'``) hit the same
    ``fetch_one`` seam, so a single-row stub cannot express "the season is
    over but this game is missing" — the exact state the season-futures
    fallback turns on.
    """

    def __init__(self, *, game_row=None, sb_row=None, raise_exc=None, sb_raise=None) -> None:
        self._game_row = game_row
        self._sb_row = sb_row
        self._raise = raise_exc
        self._sb_raise = sb_raise
        self.calls: list[tuple[str, tuple]] = []

    @property
    def sb_calls(self) -> list[tuple[str, tuple]]:
        return [c for c in self.calls if "game_type" in c[0]]

    @property
    def game_calls(self) -> list[tuple[str, tuple]]:
        return [c for c in self.calls if "game_type" not in c[0]]

    def fetch_one(self, sql, params):
        self.calls.append((sql, params))
        if "game_type" in sql:  # season-resolution probe
            if self._sb_raise is not None:
                raise self._sb_raise
            return self._sb_row
        if self._raise is not None:
            raise self._raise
        return self._game_row


class TestNFLSettler:
    @pytest.fixture(autouse=True)
    def _kalshi_unreachable(self, monkeypatch):
        """Default: the Kalshi fallback resolves NOTHING and reports nothing
        gone (as when creds are absent). Tests that exercise the fallback
        override it explicitly. Without this the pre-existing cases become
        wall-clock-dependent once their ticker dates go stale."""
        monkeypatch.setattr(
            factory_mod, "_kalshi_results_detailed", lambda cids: (dict.fromkeys(cids, None), set())
        )

    def test_settles_completed_game_away_winner(self):
        # KXNFLGAME-26SEP08KCBAL-KC → KC away, BAL home, betting on KC.
        # Score BAL 17 - KC 24 → away won → favorable=True.
        db = _StubDB(row=(17, 24))
        settle = factory_mod._make_nfl_settler(db=db)
        cid = "KXNFLGAME-26SEP08KCBAL-KC"
        assert settle({cid}) == [(cid, True)]

    def test_settles_completed_game_home_winner_picked_away(self):
        # Same game, still betting on KC (away). Score 27-10 → home won,
        # favorable=False.
        db = _StubDB(row=(27, 10))
        settle = factory_mod._make_nfl_settler(db=db)
        cid = "KXNFLGAME-26SEP08KCBAL-KC"
        assert settle({cid}) == [(cid, False)]

    def test_skips_null_scores(self):
        # No status column in `games` — NULL scores mean not final yet.
        db = _StubDB(row=(None, None))
        settle = factory_mod._make_nfl_settler(db=db)
        assert settle({"KXNFLGAME-26SEP08KCBAL-KC"}) == []

    def test_tie_settles_no_for_the_parsed_side(self):
        # NFL regular-season ties are real (post-OT). Kalshi settles BOTH team
        # moneyline contracts NO on a tie ("<team> wins" is false either way),
        # so the parsed side settles (cid, False) — skipping forever orphaned
        # the contract on the book AND in the alpha ledger (2026-07-02 fix).
        db = _StubDB(row=(20, 20))
        settle = factory_mod._make_nfl_settler(db=db)
        cid = "KXNFLGAME-26SEP08KCBAL-KC"
        assert settle({cid}) == [(cid, False)]

    def test_skips_legacy_win_contract_without_date(self):
        # KXNFL-26-WIN-KC parses (contract_type="win") but has no kickoff date,
        # so the `games` final-score path is never queried for it. Its season is
        # not over (no SB row) → season_pending, nothing settles.
        db = _NFLStubDB(raise_exc=RuntimeError("games must not be queried"), sb_row=None)
        settle = factory_mod._make_nfl_settler(db=db)
        assert settle({"KXNFL-26-WIN-KC"}) == []
        assert db.game_calls == []

    def test_skips_futures_contract(self):
        db = _NFLStubDB(raise_exc=RuntimeError("games must not be queried"), sb_row=None)
        settle = factory_mod._make_nfl_settler(db=db)
        assert settle({"KXSB-26-KC"}) == []
        assert db.game_calls == []

    # ---- zero-settlement visibility (the 2026-07-08 → 2026-08-01 freeze) ----

    def test_zero_settlement_pass_is_visible(self, caplog):
        # THE bug: 6,265 open NFL rows, every miss a bare `continue`, nothing
        # logged. A pass that attempts contracts and settles NOTHING must say so.
        db = _NFLStubDB(sb_row=None)
        settle = factory_mod._make_nfl_settler(db=db)
        with caplog.at_level("WARNING"):
            assert settle({"KXNFL-26-WIN-KC", "KXNFL-26-WIN-BUF"}) == []
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert warnings, "a settle-nothing pass must not be silent"
        text = " ".join(r.getMessage() for r in warnings)
        assert "0 settled" in text
        assert "attempted=2" in text

    def test_pass_emits_per_counter_breakdown(self, caplog):
        db = _NFLStubDB(game_row=(17, 24), sb_row=None)
        settle = factory_mod._make_nfl_settler(db=db)
        with caplog.at_level("INFO"):
            settle({"KXNFLGAME-26SEP08KCBAL-KC", "KXNFL-26-WIN-KC", "NOT-AN-NFL-TICKER"})
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "nfl settler:" in text
        for counter in ("attempted=", "parsed=", "final=", "unparsed=", "season_pending="):
            assert counter in text, counter

    def test_settling_pass_does_not_warn(self, caplog):
        db = _NFLStubDB(game_row=(17, 24))
        settle = factory_mod._make_nfl_settler(db=db)
        with caplog.at_level("WARNING"):
            assert settle({"KXNFLGAME-26SEP08KCBAL-KC"}) == [("KXNFLGAME-26SEP08KCBAL-KC", True)]
        assert [r for r in caplog.records if r.levelname == "WARNING"] == []

    # ---- Kalshi-authoritative fallback for season futures ----

    def test_season_future_settles_from_kalshi_once_season_is_over(self, monkeypatch):
        # A FINAL Super Bowl row for season 2026 proves every 2026 season-scoped
        # market has resolved — only THEN is Kalshi's authoritative result asked.
        db = _NFLStubDB(sb_row=(31, 24))
        monkeypatch.setattr(
            factory_mod, "_kalshi_results_detailed", lambda cids: ({c: "yes" for c in cids}, set())
        )
        settle = factory_mod._make_nfl_settler(db=db)
        assert settle({"KXNFL-26-WIN-KC"}) == [("KXNFL-26-WIN-KC", True)]

    def test_season_future_not_queried_before_the_super_bowl_is_final(self, monkeypatch):
        # SB row exists but is NOT final (scores NULL) → season still in flight.
        called: list = []

        def _spy(cids):
            called.append(list(cids))
            return ({c: "yes" for c in cids}, set())

        db = _NFLStubDB(sb_row=(None, None))
        monkeypatch.setattr(factory_mod, "_kalshi_results_detailed", _spy)
        settle = factory_mod._make_nfl_settler(db=db)
        assert settle({"KXNFL-26-WIN-KC"}) == []
        assert called == [], "an in-flight season future must never be sent to Kalshi"

    def test_season_probe_is_cached_per_season(self, monkeypatch):
        db = _NFLStubDB(sb_row=(31, 24))
        monkeypatch.setattr(
            factory_mod, "_kalshi_results_detailed", lambda cids: ({c: "no" for c in cids}, set())
        )
        settle = factory_mod._make_nfl_settler(db=db)
        settle({"KXNFL-26-WIN-KC", "KXNFL-26-WIN-BUF", "KXSB-26-KC"})
        assert len(db.sb_calls) == 1, "one probe per distinct season, not per contract"

    def test_season_probe_failure_is_fail_closed(self, monkeypatch):
        # A DB error on the probe must NOT be read as "season over" — that would
        # fire thousands of Kalshi GETs against live markets.
        called: list = []
        db = _NFLStubDB(sb_raise=RuntimeError("connection lost"))
        monkeypatch.setattr(
            factory_mod,
            "_kalshi_results_detailed",
            lambda cids: (called.append(list(cids)), ({}, set()))[1],
        )
        settle = factory_mod._make_nfl_settler(db=db)
        assert settle({"KXNFL-26-WIN-KC"}) == []
        assert called == []

    def test_kalshi_fallback_batch_is_bounded(self, monkeypatch):
        sizes: list[int] = []

        def _spy(cids):
            sizes.append(len(cids))
            return ({}, set())

        db = _NFLStubDB(sb_row=(31, 24))
        monkeypatch.setattr(factory_mod, "_kalshi_results_detailed", _spy)
        settle = factory_mod._make_nfl_settler(db=db)
        letters = string.ascii_uppercase
        cids = {
            f"KXNFL-26-WIN-{a}{b}{c}"
            for a, b, c in itertools.islice(itertools.product(letters, letters, letters), 200)
        }
        settle(cids)
        assert sizes and sizes[0] <= factory_mod._NFL_KALSHI_FALLBACK_MAX

    # ---- provably-unresolvable classification ----

    def test_kalshi_gone_is_reported_with_a_stable_reason(self, monkeypatch, caplog):
        # Season over + Kalshi authoritatively 404s = the ONLY class this settler
        # can PROVE will never resolve. It is reported (machine-groupable reason),
        # never settled — a fabricated outcome would poison the scoreboard.
        db = _NFLStubDB(sb_row=(31, 24))
        monkeypatch.setattr(
            factory_mod,
            "_kalshi_results_detailed",
            lambda cids: (dict.fromkeys(cids, None), set(cids)),
        )
        settle = factory_mod._make_nfl_settler(db=db)
        with caplog.at_level("WARNING"):
            assert settle({"KXNFL-26-WIN-KC"}) == []
        text = " ".join(r.getMessage() for r in caplog.records)
        assert factory_mod._NFL_UNRESOLVABLE_REASON in text
        assert "KXNFL-26-WIN-KC" in text

    def test_unresolved_but_present_market_is_not_reported_gone(self, monkeypatch, caplog):
        # Kalshi returned the market without a terminal result → still live.
        # Reporting it unresolvable would delete a real prediction from the sample.
        db = _NFLStubDB(sb_row=(31, 24))
        monkeypatch.setattr(
            factory_mod,
            "_kalshi_results_detailed",
            lambda cids: (dict.fromkeys(cids, None), set()),
        )
        settle = factory_mod._make_nfl_settler(db=db)
        with caplog.at_level("WARNING"):
            assert settle({"KXNFL-26-WIN-KC"}) == []
        text = " ".join(r.getMessage() for r in caplog.records)
        assert factory_mod._NFL_UNRESOLVABLE_REASON not in text

    # ---- moneyline fallback + mapping-defect safety ----

    def test_stale_unmatched_moneyline_falls_back_to_kalshi(self, monkeypatch):
        # A long-past game absent from `games` (ingest gap) is unresolvable from
        # the DB forever; Kalshi's own result settles it.
        db = _NFLStubDB(game_row=None)
        monkeypatch.setattr(
            factory_mod, "_kalshi_results_detailed", lambda cids: ({c: "no" for c in cids}, set())
        )
        settle = factory_mod._make_nfl_settler(db=db)
        cid = "KXNFLGAME-20SEP13KCBAL-KC"  # season 2020 — provably stale
        assert settle({cid}) == [(cid, False)]

    def test_fresh_unmatched_moneyline_is_not_sent_to_kalshi(self, monkeypatch):
        called: list = []

        def _spy(cids):
            called.append(list(cids))
            return ({}, set())

        db = _NFLStubDB(game_row=None)
        monkeypatch.setattr(factory_mod, "_kalshi_results_detailed", _spy)
        settle = factory_mod._make_nfl_settler(db=db)
        today = datetime.now(UTC).date()
        cid = f"KXNFLGAME-{today:%y%b%d}".upper() + "KCBAL-KC"
        assert settle({cid}) == []
        assert called == [], "an in-flight game must not be sent to Kalshi"

    def test_team_outside_matchup_never_settles_as_a_loss(self, monkeypatch, caplog):
        # Defense-in-depth (the MLB 2026-07-12 lesson): if a parse/mapping defect
        # ever left team_db in NEITHER slot, `team_won` evaluates False and the
        # contract books a fabricated LOSS. It must hold instead. `_split_teams`
        # makes that unreachable today, so the defect is INJECTED at the parser.
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.nfl.parser import NFLContractParser

        def _defective(self, contract_id):  # noqa: ARG001
            return ContractMetadata(
                domain="nfl",
                contract_type="moneyline",
                raw_id=contract_id,
                extra={
                    "team": "SF",  # plays in NEITHER slot of the KC@BAL matchup
                    "home_team": "BAL",
                    "away_team": "KC",
                    "season": 2026,
                    "game_date": "2026-09-08",
                },
            )

        monkeypatch.setattr(NFLContractParser, "parse", _defective)
        db = _NFLStubDB(game_row=(31, 24))
        monkeypatch.setattr(
            factory_mod, "_kalshi_results_detailed", lambda cids: (dict.fromkeys(cids, None), set())
        )
        settle = factory_mod._make_nfl_settler(db=db)
        with caplog.at_level("WARNING"):
            assert settle({"KXNFLGAME-26SEP08KCBAL-KC"}) == []
        assert "not in matchup" in caplog.text

    def test_lar_maps_to_la_in_query_and_comparison(self):
        # Kalshi LAR → nflreadr LA. KXNFLGAME-26SEP13SEALAR-LAR → SEA away,
        # LAR home, betting on LAR. The query must carry the mapped home
        # code AND the team-won comparison must use the same mapping —
        # otherwise team_db ("LA") never equals home_db and the contract
        # silently mis-settles as a loss.
        db = _StubDB(row=(31, 13))
        settle = factory_mod._make_nfl_settler(db=db)
        cid = "KXNFLGAME-26SEP13SEALAR-LAR"
        assert settle({cid}) == [(cid, True)]
        (_sql, params) = db.calls[0]
        assert params == ("2026-09-13", "LA", "SEA")

    def test_query_keys_kickoff_as_et_date(self):
        # kickoff is timestamptz; late Sunday/Monday games land on the
        # next UTC day, so the query must cast in America/New_York.
        db = _StubDB(row=(17, 24))
        settle = factory_mod._make_nfl_settler(db=db)
        settle({"KXNFLGAME-26SEP08KCBAL-KC"})
        (sql, params) = db.calls[0]
        assert "AT TIME ZONE 'America/New_York'" in sql
        assert params == ("2026-09-08", "BAL", "KC")

    def test_db_exception_is_logged_and_skipped(self, caplog):
        db = _StubDB(raise_exc=RuntimeError("connection lost"))
        settle = factory_mod._make_nfl_settler(db=db)
        with caplog.at_level("WARNING"):
            result = settle({"KXNFLGAME-26SEP08KCBAL-KC"})
        assert result == []
        assert any("nfl_settler query failed" in r.message for r in caplog.records)

    def test_returns_empty_for_empty_input(self):
        db = _StubDB(row=(17, 24))
        settle = factory_mod._make_nfl_settler(db=db)
        assert settle(set()) == []

    def test_one_bad_contract_never_blanks_the_whole_pass(self, monkeypatch, caplog):
        # Head-of-line safety (MLB has had this since 2026-07-12, NFL had not): an
        # exception on ONE contract must not abort the sweep and discard the
        # settlements already found — that is the same total-freeze class the
        # per-reason counters exist to expose.
        from sibyl.domains.nfl.parser import NFLContractParser

        real_parse = NFLContractParser.parse

        def _explode(self, contract_id):
            if contract_id == "KXNFLGAME-26SEP08KCBAL-KC":
                raise RuntimeError("parser blew up")
            return real_parse(self, contract_id)

        monkeypatch.setattr(NFLContractParser, "parse", _explode)
        db = _NFLStubDB(game_row=(31, 13))
        settle = factory_mod._make_nfl_settler(db=db)
        with caplog.at_level("WARNING"):
            out = settle({"KXNFLGAME-26SEP08KCBAL-KC", "KXNFLGAME-26SEP13SEALAR-LAR"})
        assert out == [("KXNFLGAME-26SEP13SEALAR-LAR", True)]
        assert "nfl settler: contract failed" in caplog.text


# ---------------------------------------------------------------------
# Weather settler — monkey-patches NWSFetcher.fetch_observation
# ---------------------------------------------------------------------


class TestWeatherSettler:
    @staticmethod
    def _patch_fetch(monkeypatch, observation_map):
        from sibyl.domains.weather.data.nws_fetcher import NWSFetcher

        async def _fake(self, city, target_date):  # noqa: ARG001
            return observation_map[(city, target_date)]

        async def _close(self):  # noqa: ARG001
            return None

        monkeypatch.setattr(NWSFetcher, "fetch_observation", _fake, raising=True)
        monkeypatch.setattr(NWSFetcher, "close", _close, raising=True)

    def _past_date_str(self, days_back: int = 7) -> tuple[str, str]:
        """Return (kalshi_date_str, iso_date_str) for a past date."""
        d = datetime.now(UTC).date() - timedelta(days=days_back)
        return d.strftime("%y%b%d").upper(), d.isoformat()

    @staticmethod
    def _db(
        verdicts: dict[str, list[str]],
        *,
        determined_since: dict[str, datetime] | None = None,
        reviewed_at: dict[str, datetime] | None = None,
    ):
        """A db handle answering the settler's venue-verdict lookup.

        Values are the DISTINCT usable verdicts for that ticker, matching the real
        query's shape — so a two-element list is genuinely contradictory evidence and
        exercises the settler's refusal rather than being pre-resolved here. A ticker
        absent from the mapping is one the venue has not ruled on yet.

        Captures are FINALIZED unless the ticker is in ``determined_since``, which maps
        it to the time its first (only-``determined``) capture was fetched — the query
        splits the verdicts by status and returns that time beside them (#2325, #2326).

        A ``verdicts`` map may carry ``scalar_values`` (ticker -> the settlement values
        of its finalized ``scalar`` captures, #2393), returned as the query's
        ``final_scalar_values``.
        ``reviewed_at`` maps a ticker to its latest capture at a REVIEW status (#2394);
        its finalized captures (if any) are taken to be older, so the review stands.
        """
        pending_final = determined_since or {}
        scalar_values: dict[str, list[str | None]] = getattr(verdicts, "scalar_values", {})
        reviews = reviewed_at or {}

        class _Db:
            def fetch_all_dicts(self, query, params=None):
                requested = set((params or (None, []))[1] or [])
                return [
                    {
                        "ticker": t,
                        "final_verdicts": None if t in pending_final else list(v),
                        "determined_verdicts": list(v) if t in pending_final else None,
                        "first_unfinalized_at": pending_final.get(t),
                        "final_scalar_values": None
                        if t in pending_final or t not in scalar_values
                        else list(dict.fromkeys(scalar_values[t])),
                        "last_review_at": reviews.get(t),
                    }
                    for t, v in verdicts.items()
                    if t in requested
                ]

        return _Db()

    def test_the_outcome_is_the_venues_even_when_the_ticker_reads_the_other_way(self, monkeypatch):
        """The regression guard for the defect this settler was rewritten to fix.

        ``T79`` with an observed high of 82 is the textbook case for the old reading:
        ``direction == "T"`` meant "at or above", so 82 >= 79 settled YES. The venue
        says NO — ``T79`` is the ``less`` rung of its ladder here, and the letter never
        encoded a direction. On the pre-fix settler this test fails.
        """
        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        kalshi_date, iso = self._past_date_str(7)
        cid = f"KXHIGHNYC-{kalshi_date}-T79"
        obs = ObservationData(
            city="NYC",
            target_date=iso,
            observed_high_f=82.0,
            observed_low_f=58.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("NYC", iso): obs})

        settle = factory_mod._make_weather_settler(self._db({cid: ["no"]}))
        # 4th element: WHERE the verdict came from, so the ledger column is not two
        # conventions wearing one name. 3rd is still the NWS scalar (ADR-021 #52).
        assert settle({cid}) == [(cid, False, 82.0, "venue_determination")]

    def test_a_contract_the_venue_has_not_ruled_on_is_pending_never_guessed(self, monkeypatch):
        """The fail-closed half, and the one that costs settlement latency.

        The venue's determination lands a median of 6.37h after this settler used to
        resolve. Until then there is no verdict, and the settler must say so rather
        than derive one — PENDING, which ``_sweep_forecast_domain`` retries instead of
        counting toward the dead-letter budget. The pre-fix settler settles this row.
        """
        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        # The clock is PINNED rather than relative, because the wait has a bound and a
        # `days_back` fixture would drift across it. 12:00Z the day after the target
        # day is 12h past that day's UTC end — inside the window — and also past
        # Denver's 06:00Z local close, so the day-closed gate is satisfied too.
        cid = "KXLOWDEN-26AUG14-B38.5"
        iso = "2026-08-14"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})

        settle = factory_mod._make_weather_settler(
            self._db({}), now_fn=lambda: datetime(2026, 8, 15, 12, 0, tzinfo=UTC)
        )
        batch = settle({cid})
        assert list(batch) == []
        assert batch.pending == {cid}

    def test_waiting_for_a_verdict_is_bounded_so_a_stuck_row_can_dead_letter(
        self, monkeypatch, caplog
    ):
        """PENDING must not swallow everything, or the dead-letter guard stops working.

        A contract the venue will never rule on — rotated out of its API, answering 404
        forever — is not "not yet", it is stuck, and calling it pending would park it in
        the sweep permanently. So the wait is bounded at VENUE_SETTLEMENT_BOUND past the
        target day's UTC end (#2395; it was 24h, which gave up on verdicts the venue
        really does publish up to 211h late).

        Same contract and same absent verdict as the test above; only the clock moves.
        That is the point — the two differ in nothing but how long we have waited.
        """
        import logging

        from sibyl.domains.weather.data.nws_fetcher import ObservationData
        from sibyl.reality.determination_store import VENUE_SETTLEMENT_BOUND

        cid = "KXLOWDEN-26AUG14-B38.5"
        iso = "2026-08-14"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})

        settle = factory_mod._make_weather_settler(
            # One microsecond past the bound.
            self._db({}),
            now_fn=lambda: (
                datetime(2026, 8, 15, tzinfo=UTC)
                + VENUE_SETTLEMENT_BOUND
                + timedelta(microseconds=1)
            ),
        )
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            batch = settle({cid})
        assert list(batch) == []
        assert batch.pending == set(), (
            "past the bound the contract must fall OUT of pending so the sweep's "
            "dead-letter accounting can see it"
        )
        gave_up = [
            r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.WARNING and "no venue verdict" in r.getMessage()
        ]
        # Announced, naming the contract, why (the bound, with its VALUE) and the outcome.
        assert len(gave_up) == 1, gave_up
        assert cid in gave_up[0]
        assert "past VENUE_SETTLEMENT_BOUND (10 days, 0:00:00 after its target day" in gave_up[0]
        assert "unresolved" in gave_up[0]

    @pytest.mark.parametrize(
        ("late", "announced"),
        [
            (timedelta(hours=24), False),
            (timedelta(hours=24, microseconds=1), True),
            # KXHIGHDEN-25AUG16's late cells: the venue settled them 61.62h after the day.
            (timedelta(hours=61, minutes=37), True),
            (None, True),  # VENUE_SETTLEMENT_BOUND itself: the bound is inclusive
        ],
        ids=["24h", "24h+1us", "61h37m", "the-bound"],
    )
    def test_past_the_24h_wait_a_missing_verdict_stays_pending_up_to_the_bound(
        self, monkeypatch, caplog, late, announced
    ):
        """#2395: the venue may hold a verdict for a revision, and 17 of 3,415 archived
        events settled more than 24h after their target day (the latest 211.11h). Past the
        24h wait a row with no verdict is still PENDING, never a dead-letter miss, so the
        sweep keeps asking the venue for it. The 24h mark now only announces the wait."""
        import logging

        from sibyl.reality.determination_store import VENUE_SETTLEMENT_BOUND

        cid = "KXLOWDEN-26AUG14-B38.5"
        self._patch_fetch(monkeypatch, {("DEN", "2026-08-14"): None})
        at = datetime(2026, 8, 15, tzinfo=UTC) + (VENUE_SETTLEMENT_BOUND if late is None else late)
        settle = factory_mod._make_weather_settler(self._db({}), now_fn=lambda: at)
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            batch = settle({cid})
        assert list(batch) == []
        assert batch.pending == {cid}
        warned = [
            r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.WARNING and "no venue verdict" in r.getMessage()
        ]
        if announced:
            assert len(warned) == 1 and cid in warned[0] and "still asking" in warned[0], warned
            # The two durations it states, by VALUE (round 1, F4).
            assert "more than 1 day, 0:00:00 after its target day ended" in warned[0]
            assert "up to 10 days, 0:00:00 after it" in warned[0]
        else:
            assert warned == []

    def test_a_late_contract_is_announced_once_per_process_and_counted_every_sweep(
        self, monkeypatch, caplog
    ):
        """#2395 round 1, F2: a verdict may take up to 10 days, and a WARNING per contract
        per sweep would be ~2,600 lines each at a 300 s poll. Each contract is announced
        once per settler (one per process), and every sweep logs ONE aggregate INFO line."""
        import logging

        first, second = "KXLOWDEN-26AUG14-B38.5", "KXLOWDEN-26AUG14-B40.5"
        older = "KXLOWDEN-26AUG13-B38.5"  # its day ended 24h earlier: the "oldest"
        self._patch_fetch(monkeypatch, {("DEN", "2026-08-14"): None, ("DEN", "2026-08-13"): None})
        clock = [datetime(2026, 8, 16, 6, 0, tzinfo=UTC)]  # 30h past the day's UTC end
        settle = factory_mod._make_weather_settler(self._db({}), now_fn=lambda: clock[0])

        def _sweep(ids):
            caplog.clear()
            with caplog.at_level(logging.INFO, logger="sibyl.cli.factory"):
                batch = settle(set(ids))
            assert batch.pending == set(ids)
            warned = [
                r.getMessage()
                for r in caplog.records
                if r.levelno == logging.WARNING and "still asking" in r.getMessage()
            ]
            counted = [
                r.getMessage()
                for r in caplog.records
                if r.levelno == logging.INFO
                and "still waiting on a venue verdict" in r.getMessage()
            ]
            return warned, counted

        warned, counted = _sweep([first])
        assert len(warned) == 1 and first in warned[0]
        assert counted == [
            "weather settle: 1 contract(s) still waiting on a venue verdict more than "
            "1 day, 0:00:00 after their target day (oldest 30.0h past its end); asking up "
            "to 10 days, 0:00:00 after it"
        ]

        clock[0] += timedelta(hours=1)
        warned, counted = _sweep([first, second])
        assert len(warned) == 1 and second in warned[0], "the first was announced already"
        assert len(counted) == 1 and counted[0].startswith("weather settle: 2 contract(s)")
        assert "(oldest 31.0h past its end)" in counted[0]

        clock[0] += timedelta(hours=1)
        warned, counted = _sweep([first, second])
        assert warned == []
        assert len(counted) == 1 and "(oldest 32.0h past its end)" in counted[0]

        # "oldest" is the LONGEST wait, not the shortest: a contract from the day before.
        clock[0] += timedelta(hours=1)
        warned, counted = _sweep([first, second, older])
        assert len(warned) == 1 and older in warned[0]
        assert len(counted) == 1 and counted[0].startswith("weather settle: 3 contract(s)")
        assert "(oldest 57.0h past its end)" in counted[0]

    def test_inside_the_24h_wait_nothing_is_counted_as_late(self, monkeypatch, caplog):
        """CONTROL for the aggregate: a contract still inside the 24h wait is pending,
        unannounced and uncounted."""
        import logging

        self._patch_fetch(monkeypatch, {("DEN", "2026-08-14"): None})
        settle = factory_mod._make_weather_settler(
            self._db({}), now_fn=lambda: datetime(2026, 8, 16, 0, 0, tzinfo=UTC)
        )
        with caplog.at_level(logging.INFO, logger="sibyl.cli.factory"):
            batch = settle({"KXLOWDEN-26AUG14-B38.5"})
        assert batch.pending == {"KXLOWDEN-26AUG14-B38.5"}
        assert not any("still waiting" in r.getMessage() for r in caplog.records)
        assert not any("still asking" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        "now",
        [datetime(2026, 8, 15, 12, 0, tzinfo=UTC), datetime(2026, 8, 18, 0, 0, tzinfo=UTC)],
        ids=["inside-24h", "past-24h"],
    )
    def test_a_last_fair_price_travels_out_of_band_only(self, monkeypatch, caplog, now):
        """#2393: a finalized scalar verdict with one exact value is FRACTIONAL: not a
        yes/no item, not pending (nothing about it is unresolved), announced once per
        process, whichever side of the 24h wait it lands on."""
        import logging

        class _Captures(dict):
            scalar_values: dict[str, list[str]]

        cid = "KXLOWDEN-26AUG14-B38.5"
        verdicts = _Captures({cid: ["scalar"]})
        verdicts.scalar_values = {cid: ["0.9900"]}
        self._patch_fetch(monkeypatch, {("DEN", "2026-08-14"): None})
        settle = factory_mod._make_weather_settler(self._db(verdicts), now_fn=lambda: now)
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            first, second = settle({cid}), settle({cid})
        for batch in (first, second):
            assert list(batch) == []
            assert batch.pending == set()
            assert batch.fractional == {cid: 99}
        said = [r.getMessage() for r in caplog.records if "last fair price" in r.getMessage()]
        assert len(said) == 1 and cid in said[0] and "99¢" in said[0], said
        assert not any("no venue verdict" in r.getMessage() for r in caplog.records)

    def test_a_contract_whose_day_cannot_be_bounded_is_named_as_such(self, monkeypatch, caplog):
        """#2395 round 1, F3: unreachable while grouping requires a parseable date, and if
        it is ever reached (the day end is None) it is named for what it is, not as "past
        VENUE_SETTLEMENT_BOUND"."""
        import logging

        import sibyl.domains.weather.parser as parser_mod

        cid = "KXLOWDEN-26AUG14-B38.5"
        self._patch_fetch(monkeypatch, {("DEN", "2026-08-14"): None})
        # Before the settler is built: it imports the function when it is made.
        monkeypatch.setattr(parser_mod, "target_day_end", lambda ticker: None)
        settle = factory_mod._make_weather_settler(
            self._db({}), now_fn=lambda: datetime(2026, 8, 16, 6, 0, tzinfo=UTC)
        )
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            batch = settle({cid})
        assert list(batch) == [] and batch.pending == set()
        named = [r.getMessage() for r in caplog.records if "no venue verdict" in r.getMessage()]
        assert len(named) == 1 and cid in named[0]
        assert "names no day to bound the wait" in named[0] and "unresolved" in named[0]
        assert "past VENUE_SETTLEMENT_BOUND" not in named[0]

    def test_a_failed_lookup_pends_everything_even_past_the_wait_window(self, monkeypatch, caplog):
        """ "The database did not answer" must never read as "the venue has not ruled".

        Same contract, same clock, same absent verdict as the bounded-wait test above —
        the ONLY difference is that the lookup raises instead of returning no rows. That
        test asserts the contract falls out of `pending` so it can dead-letter. This one
        asserts the opposite, because a failure teaches us nothing, including whether we
        have waited long enough to give up.

        Without the distinction, a DB outage lasting three sweeps (fifteen minutes at a
        300s poll) permanently dead-letters contracts whose verdict was sitting in
        Postgres unread the whole time — and an outage is exactly the thing that lasts
        three sweeps.
        """
        import logging

        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        cid = "KXLOWDEN-26AUG14-B38.5"
        iso = "2026-08-14"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})

        class _BrokenDb:
            def fetch_all_dicts(self, query, params=None):
                raise RuntimeError("connection reset by peer")

        settle = factory_mod._make_weather_settler(
            _BrokenDb(),
            # 25h past the target day's UTC end — past the bound, where the
            # bounded-wait test asserts NOT pending.
            now_fn=lambda: datetime(2026, 8, 16, 1, 0, tzinfo=UTC),
        )
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            batch = settle({cid})
        assert list(batch) == []
        assert batch.pending == {cid}, (
            "a lookup failure past the window must still PEND — dead-lettering here "
            "discards a verdict we simply failed to read"
        )

    def test_no_database_at_all_pends_rather_than_dead_letters(self, monkeypatch):
        """A deployment with no reality store must stall loudly, not settle quietly.

        `handle is None` is a different branch from a raising lookup but has to reach
        the same conclusion: we cannot ask, so we know nothing. Without it the whole
        weather book would dead-letter one window after each target day — an entire
        domain silently draining on a missing config, which is the shape this repo has
        already paid for once when a consumer's producer was never wired.
        """
        from sibyl.domains.weather.data.nws_fetcher import ObservationData
        from sibyl.reality import determination_store as ds

        cid = "KXLOWDEN-26AUG14-B38.5"
        iso = "2026-08-14"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})
        monkeypatch.setattr(ds.DeterminationStore, "_db", property(lambda self: None))

        settle = factory_mod._make_weather_settler(
            # No db passed, so the factory falls through to the store's own handle.
            now_fn=lambda: datetime(2026, 8, 16, 1, 0, tzinfo=UTC),  # past the bound
        )
        batch = settle({cid})
        assert list(batch) == []
        assert batch.pending == {cid}, "no database is 'we could not ask', not 'no verdict'"

    def test_an_unreadable_verdict_is_refused_rather_than_scored(self, monkeypatch, caplog):
        """A venue answer that is not yes/no is refused, and says so in its own words.

        Measured 2026-09-22: no such value exists in 5,713 captures — the venue writes
        only '', 'yes' and 'no' — so this guards against a venue that changes rather
        than a path anything travels today. It earns its place because the refusal has
        to be DISTINGUISHABLE: "captures disagree" sends an operator looking for two
        captures and "no verdict" sends them waiting for one that already arrived.
        """
        import logging

        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        cid = "KXLOWDEN-26AUG14-B38.5"
        iso = "2026-08-14"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})

        settle = factory_mod._make_weather_settler(
            self._db({cid: ["void"]}),
            now_fn=lambda: datetime(2026, 8, 15, 12, 0, tzinfo=UTC),
        )
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            batch = settle({cid})
        assert list(batch) == [], "an unreadable verdict must never be scored as NO"
        assert batch.pending == {cid}
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("neither 'yes' nor 'no'" in m and cid in m for m in warnings), (
            f"the refusal must name its own reason, not borrow another's. {warnings}"
        )

    def test_one_readable_verdict_beside_an_unreadable_one_is_a_disagreement(self, monkeypatch):
        """The case that made the SQL-side binary filter a defect.

        With `AND lower(venue_result) IN ('yes','no')` in the WHERE clause, the
        unreadable sibling was deleted BEFORE `array_agg`, the ticker aggregated to a
        unanimous {'yes'}, and the contract settled YES on half its evidence. Filtering
        in Python — where both answers are still visible — makes it a disagreement.
        """
        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        cid = "KXLOWDEN-26AUG14-B38.5"
        iso = "2026-08-14"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})

        settle = factory_mod._make_weather_settler(
            self._db({cid: ["yes", "void"]}),
            now_fn=lambda: datetime(2026, 8, 15, 12, 0, tzinfo=UTC),
        )
        batch = settle({cid})
        assert list(batch) == [], "a lone 'yes' beside an unreadable capture is not unanimous"
        assert batch.pending == {cid}

    def test_an_absorbing_refusal_stops_pending_once_the_window_closes(self, monkeypatch):
        """A contradiction cannot heal, so it must not pend forever.

        `venue_determination` is append-only and the query aggregates DISTINCT over every
        usable row, so a verdict set can only GROW — once `{yes, no}` exists no later
        capture reduces it to a singleton. An earlier revision pended these indefinitely
        on the claim that "a later capture can break the tie", which is impossible by
        construction. Forever-pending is a livelock the dead-letter accounting cannot
        see, which is worse than giving up. Same contract and same contradictory
        captures as the test below; only the clock differs.
        """
        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        cid = "KXLOWDEN-26AUG14-B38.5"
        iso = "2026-08-14"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})
        settle = factory_mod._make_weather_settler(
            self._db({cid: ["yes", "no"]}),
            now_fn=lambda: datetime(2026, 8, 16, 1, 0, tzinfo=UTC),  # 25h — past the bound
        )
        batch = settle({cid})
        assert list(batch) == []
        assert batch.pending == set(), (
            "an absorbing refusal must fall out of pending once the window closes, or "
            "it never settles, never dead-letters, and never appears in the accounting"
        )

    def test_an_unreadable_verdict_also_stops_pending_once_the_window_closes(self, monkeypatch):
        """The mirror of the contradiction test, and the half the suite was missing.

        Two reviewers independently named the same surviving mutation: make this
        branch's `pending.add` unconditional again. It survived, because the only
        past-window pin covered `contradictory` while the unreadable pins all sat
        inside the window. The fix was symmetric in the code and asymmetric in the
        tests, so one of the two states could have quietly regressed to the round-2
        livelock — pending forever, exempt from the dead-letter budget, invisible.
        """
        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        cid = "KXLOWDEN-26AUG14-B38.5"
        iso = "2026-08-14"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})
        settle = factory_mod._make_weather_settler(
            self._db({cid: ["void"]}),
            now_fn=lambda: datetime(2026, 8, 16, 1, 0, tzinfo=UTC),  # 25h — past the bound
        )
        batch = settle({cid})
        assert list(batch) == []
        assert batch.pending == set(), (
            "an unreadable verdict is absorbing too — past the window it must fall out "
            "of pending so the dead-letter accounting can see it"
        )

    def test_a_verdict_is_read_case_insensitively(self, monkeypatch):
        """The venue writes lowercase today; the reader must not depend on that.

        Measured 2026-09-22: every one of 5,713 captures is '', 'yes' or 'no', all
        lowercase — so nothing exercises the fold, and without this test both the SQL
        `lower()` and the Python `.lower()` could be deleted with the suite still green.
        A venue that starts answering 'YES' would otherwise stop settling entirely and
        look exactly like a venue that stopped answering.
        """
        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        cid = "KXLOWDEN-26AUG14-B38.5"
        iso = "2026-08-14"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})
        settle = factory_mod._make_weather_settler(
            self._db({cid: ["  YES  "]}),
            now_fn=lambda: datetime(2026, 8, 15, 12, 0, tzinfo=UTC),
        )
        assert settle({cid}) == [(cid, True, 35.0, "venue_determination")]

    @pytest.mark.parametrize(
        ("now", "pending"),
        [
            (datetime(2026, 8, 16, 12, 0, tzinfo=UTC), True),  # inside the settlement bound
            (datetime(2026, 8, 26, 12, 0, tzinfo=UTC), False),  # past it: no longer claimed
        ],
        ids=["inside-the-bound", "past-the-bound"],
    )
    def test_a_market_under_outcome_review_is_never_settled_and_says_so(
        self, monkeypatch, caplog, now, pending
    ):
        """#2394 (R4 B6): determined YES 30+ h ago, then a review capture. The 24 h
        fallback would settle YES; Rule 7.1 says settlement waits for the committee. Not
        settled, named, and pended while the venue's settlement bound runs."""
        import logging

        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        cid = "KXHIGHDEN-26AUG14-B68.5"
        iso = "2026-08-14"
        obs = ObservationData(city="DEN", target_date=iso, observed_high_f=68.0,
                              observed_low_f=50.0, precipitation_in=None, snowfall_in=None)  # fmt: skip
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})
        first = datetime(2026, 8, 15, 6, 0, tzinfo=UTC)
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            batch = factory_mod._make_weather_settler(
                self._db(
                    {cid: ["yes"]},
                    determined_since={cid: first},
                    reviewed_at={cid: first + timedelta(hours=2)},
                ),
                now_fn=lambda: now,
            )({cid})
        assert list(batch) == []
        assert (cid in batch.pending) is pending
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("outcome review" in m and cid in m for m in warnings), warnings

    def test_contradictory_captures_are_refused_rather_than_resolved(self, monkeypatch, caplog):
        """Two usable captures disagreeing is evidence of a problem, not a tiebreak.

        Kalshi does restate settlements, so a flip can be legitimate — but a capture
        defect is indistinguishable from here, and taking the newer one would silently
        resolve contradictory evidence. PENDING rather than unresolvable, so a later
        capture can break the tie and the contract does not drop out of ``attempted``
        (which would also stop the warning firing).

        THE WARNING IS THE ASSERTION, and that is not belt-and-braces. A mutation sweep
        deleted the settler's contradiction branch outright and every test still passed:
        ``venue_verdicts`` already withholds a contradicted ticker from ``decided``, so
        the row falls to PENDING by the missing-verdict path and the observable
        settlement is identical. The branch's entire job is to say WHICH ticker and WHY
        — so a test that checks only ``pending`` pins the store's behaviour and leaves
        the branch free. Silent refusal and announced refusal are different products:
        the first looks exactly like "the venue has not ruled yet", which is the one
        state an operator must not confuse this with.
        """
        import logging

        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        cid = "KXLOWDEN-26AUG14-B38.5"
        iso = "2026-08-14"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})

        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            batch = factory_mod._make_weather_settler(
                self._db({cid: ["yes", "no"]}),
                # INSIDE the window — the sibling test above covers the far side.
                now_fn=lambda: datetime(2026, 8, 15, 12, 0, tzinfo=UTC),
            )({cid})
        assert list(batch) == []
        assert batch.pending == {cid}
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("not a unanimous readable yes/no" in m and cid in m for m in warnings), (
            f"the refusal was silent; it must name the contract. warnings={warnings}"
        )

    @pytest.mark.parametrize(
        ("waited", "settles"),
        [
            (timedelta(hours=1), False),
            (timedelta(hours=24) - timedelta(seconds=1), False),
            (timedelta(hours=24), True),
            (timedelta(hours=40), True),
        ],
        ids=["1h", "one-second-short", "at-the-cap", "past-the-cap"],
    )
    def test_a_determined_verdict_waits_for_finality_up_to_the_cap(
        self, monkeypatch, caplog, waited, settles
    ):
        """#2325, operator decision 2026-09-24: settle on the venue's FINALIZED word;
        a verdict it has only DETERMINED waits up to 24h from its first capture, then
        settles under its own reason so it is never silent.

        The target day is 7 days back — far past the 24h-after-day-end window that
        bounds a wait for a verdict that may never come. That window must NOT
        dead-letter this one: its verdict has come, it is only not final, and the cap
        bounds the wait."""
        kalshi_date, iso = self._past_date_str(7)
        cid = f"KXHIGHDEN-{kalshi_date}-B60.5"
        self._patch_fetch(monkeypatch, {("DEN", iso): None})
        now = datetime.now(UTC)
        first_seen = now - waited
        settle = factory_mod._make_weather_settler(
            self._db({cid: ["no"]}, determined_since={cid: first_seen}),
            now_fn=lambda: now,
        )
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            batch = settle({cid})
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        if settles:
            assert list(batch) == [(cid, False, None, "venue_determined_unfinalized")]
            assert batch.pending == set()
            # Visible when used (operator, 2026-09-24): the fallback always says so, and
            # names WHEN the verdict was first seen — the fact an operator checks the
            # 24h against (#2326 round 2: OpenAI, GLM — that half was unpinned).
            assert any(
                cid in w
                and "settle_reason=venue_determined_unfinalized" in w
                and first_seen.isoformat() in w
                for w in warnings
            ), warnings
        else:
            assert list(batch) == []
            assert batch.pending == {cid}, "a verdict awaiting finality must stay PENDING"
            # ...and is not reported as given up on: its verdict has come.
            assert not any("no longer waiting" in w for w in warnings), warnings

    def test_a_finalized_verdict_after_a_different_determined_one_settles_final(self, monkeypatch):
        """The venue restated between determination and finalization: the finalized
        word is the verdict, settled at once under the ordinary reason."""
        kalshi_date, iso = self._past_date_str(7)
        cid = f"KXHIGHDEN-{kalshi_date}-B60.5"
        self._patch_fetch(monkeypatch, {("DEN", iso): None})

        class _Db:
            def fetch_all_dicts(self, query, params=None):
                return [
                    {
                        "ticker": cid,
                        "final_verdicts": ["no"],
                        "determined_verdicts": ["yes"],
                        "first_unfinalized_at": datetime.now(UTC) - timedelta(hours=3),
                    }
                ]

        settle = factory_mod._make_weather_settler(_Db())
        assert settle({cid}) == [(cid, False, None, "venue_determination")]

    def test_a_verdict_settles_even_when_nws_has_no_observation(self, monkeypatch):
        """The outcome no longer depends on NWS, so a missing observation cannot
        withhold it. The scalar is NULL — honest — rather than fabricated, and the
        row is still scoreable on its verdict."""
        kalshi_date, iso = self._past_date_str(9)
        cid = f"KXHIGHDEN-{kalshi_date}-B60.5"
        self._patch_fetch(monkeypatch, {("DEN", iso): None})

        settle = factory_mod._make_weather_settler(self._db({cid: ["yes"]}))
        assert settle({cid}) == [(cid, True, None, "venue_determination")]

    def test_the_observed_scalar_still_comes_from_nws(self, monkeypatch):
        """The one thing NWS still decides: the realized ``y`` CRPS scores against.
        The venue publishes a verdict but not the observation it settled on."""
        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        kalshi_date, iso = self._past_date_str(8)
        cid = f"KXLOWDEN-{kalshi_date}-B38.5"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})
        settle = factory_mod._make_weather_settler(self._db({cid: ["yes"]}))
        assert settle({cid}) == [(cid, True, 35.0, "venue_determination")]

    def test_skips_future_target_date(self, monkeypatch):
        """target_date >= today → settler must not even fetch."""
        from sibyl.domains.weather.data.nws_fetcher import NWSFetcher

        called = {"n": 0}

        async def _fake(self, city, target_date):  # noqa: ARG001
            called["n"] += 1
            raise AssertionError("fetch should not run for future dates")

        monkeypatch.setattr(NWSFetcher, "fetch_observation", _fake, raising=True)

        # Target date in the far future relative to wall-clock "now".
        future_date = (datetime.now(UTC) + timedelta(days=14)).strftime("%y%b%d").upper()
        cid = f"KXHIGHNYC-{future_date}-T70"
        settle = factory_mod._make_weather_settler()
        assert settle({cid}) == []
        assert called["n"] == 0

    def test_compact_city_code_normalizes_and_settles(self, monkeypatch):
        """The 2026-07-16 NY wedge: real Kalshi tickers embed COMPACT city codes
        (KXHIGHNY -> parser city 'NY'), but CITY_STATIONS is keyed canonical
        ('NYC'). Pre-fix the settler gated on the raw code and silently skipped
        every non-canonical city forever — NY sat at 678 open legs / 0 settled
        (the fleet's only measurement-health FAIL) while DEN settled fine."""
        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        kalshi_date, iso = self._past_date_str(5)
        cid = f"KXHIGHNY-{kalshi_date}-T79"  # REAL series form, compact 'NY'
        obs = ObservationData(
            city="NYC",
            target_date=iso,
            observed_high_f=84.0,
            observed_low_f=61.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        # Observation map keyed CANONICAL — proves the fetch got 'NYC', not 'NY'.
        self._patch_fetch(monkeypatch, {("NYC", iso): obs})
        settle = factory_mod._make_weather_settler(self._db({cid: ["yes"]}))
        assert settle({cid}) == [(cid, True, 84.0, "venue_determination")]

    @pytest.mark.parametrize("city", ["CHI", "LAX", "MIA", "DEN"])
    def test_canonical_city_codes_pass_through_and_settle(self, monkeypatch, city):
        """Kalshi's current series use canonical codes (KXHIGHCHI/LAX/MIA);
        they must pass through normalize_city unchanged — and DEN, the one
        city that settled correctly pre-fix, must not regress. The fetch stub
        records its call args to prove the fetcher receives the canonical key
        for the right date."""
        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        kalshi_date, iso = self._past_date_str(6)
        cid = f"KXHIGH{city}-{kalshi_date}-B88.5"
        obs = ObservationData(
            city=city,
            target_date=iso,
            # 86.0 is not why this settles YES any more — the venue is. Kept as-is so
            # the fetch assertion below still exercises the same path.
            observed_high_f=86.0,
            observed_low_f=70.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        calls: list[tuple[str, str]] = []
        from sibyl.domains.weather.data.nws_fetcher import NWSFetcher

        async def _fake(self, c, td):  # noqa: ARG001
            calls.append((c, td))
            return obs

        async def _close(self):  # noqa: ARG001
            return None

        monkeypatch.setattr(NWSFetcher, "fetch_observation", _fake, raising=True)
        monkeypatch.setattr(NWSFetcher, "close", _close, raising=True)
        settle = factory_mod._make_weather_settler(self._db({cid: ["yes"]}))
        assert settle({cid}) == [(cid, True, 86.0, "venue_determination")]
        assert calls == [(city, iso)]

    def test_live_but_unmapped_city_skips_without_fetch(self, monkeypatch):
        """KXHIGHAUS is live on Kalshi but deliberately unmapped (settlement
        station unverified — Austin settles on Camp Mabry, not the airport).
        normalize_city('AUS') -> None must skip without fetching, never guess."""
        from sibyl.domains.weather.data.nws_fetcher import NWSFetcher

        async def _fake(self, city, target_date):  # noqa: ARG001
            raise AssertionError("should not fetch an unmapped city")

        monkeypatch.setattr(NWSFetcher, "fetch_observation", _fake, raising=True)
        past = (datetime.now(UTC) - timedelta(days=3)).strftime("%y%b%d").upper()
        cid = f"KXHIGHAUS-{past}-T100"
        settle = factory_mod._make_weather_settler()
        assert settle({cid}) == []

    def test_skips_unknown_city(self, monkeypatch):
        # ZZZ is not in CITY_STATIONS — settler must skip without fetching.
        from sibyl.domains.weather.data.nws_fetcher import NWSFetcher

        async def _fake(self, city, target_date):  # noqa: ARG001
            raise AssertionError("should not fetch unknown city")

        monkeypatch.setattr(NWSFetcher, "fetch_observation", _fake, raising=True)

        # Use a past date so the today-gate doesn't short-circuit first.
        past = (datetime.now(UTC) - timedelta(days=3)).strftime("%y%b%d").upper()
        cid = f"KXHIGHZZZ-{past}-T70"
        settle = factory_mod._make_weather_settler()
        assert settle({cid}) == []

    def test_wind_contracts_are_skipped(self, monkeypatch):
        # KXWIND parses with contract_type="wind_speed" → settler refuses
        # to fabricate an outcome from data NWSFetcher doesn't expose.
        from sibyl.domains.weather.data.nws_fetcher import NWSFetcher

        async def _fake(self, city, target_date):  # noqa: ARG001
            raise AssertionError("wind contracts must not hit the fetcher")

        monkeypatch.setattr(NWSFetcher, "fetch_observation", _fake, raising=True)
        past = (datetime.now(UTC) - timedelta(days=3)).strftime("%y%b%d").upper()
        cid = f"KXWIND-{past}-CHI-W25"
        settle = factory_mod._make_weather_settler()
        assert settle({cid}) == []


# ---------------------------------------------------------------------
# Equities settler — horizon-based synthetic settlement
# ---------------------------------------------------------------------


class _StubStore:
    """In-memory stand-in for EquityDataStore.load_prices."""

    def __init__(self, frames: dict[str, pd.DataFrame]):
        self._frames = {k.upper(): v for k, v in frames.items()}

    def load_prices(self, ticker, start=None, end=None):  # noqa: ARG002
        return self._frames.get(ticker.upper(), pd.DataFrame())


class TestEquitiesSettler:
    @staticmethod
    def _build_settler(monkeypatch, signal_registry, store):
        # Replace the EquityDataStore class with a factory returning our stub.
        import sibyl.cli.factory as fmod
        from sibyl.domains.equities.data import store as eq_store_mod

        monkeypatch.setattr(eq_store_mod, "EquityDataStore", lambda data_dir: store, raising=True)
        # The factory function imports inside its body — re-import the
        # symbol there too.
        return fmod._make_equities_settler(signal_registry)

    def test_buy_signal_price_up_favorable(self, monkeypatch):
        registered = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        # Frame with entry close at $100 yesterday and exit close at $110 today.
        # Settlement only fires for horizon-day-elapsed positions; default
        # horizon is 21d so 30d-old positions resolve.
        frame = pd.DataFrame(
            {
                "date": [
                    (datetime.now(UTC) - timedelta(days=30)).date().isoformat(),
                    (datetime.now(UTC) - timedelta(days=5)).date().isoformat(),
                ],
                "open": [100.0, 110.0],
                "high": [101.0, 112.0],
                "low": [99.0, 108.0],
                "close": [100.0, 110.0],
                "volume": [1_000_000, 1_000_000],
                "vwap": [100.0, 110.0],
            }
        )
        store = _StubStore({"AAPL": frame})
        signal_registry = {
            "AAPL": {
                "side": "buy",
                "price_cents": 10000,  # $100.00
                "registered_at": registered,
                "metadata": {},
            }
        }
        settle = self._build_settler(monkeypatch, signal_registry, store)
        assert settle({"AAPL"}) == [("AAPL", True)]

    def test_sell_signal_price_up_unfavorable(self, monkeypatch):
        registered = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        frame = pd.DataFrame(
            {
                "date": [
                    (datetime.now(UTC) - timedelta(days=5)).date().isoformat(),
                ],
                "open": [120.0],
                "high": [121.0],
                "low": [118.0],
                "close": [120.0],
                "volume": [1_000_000],
                "vwap": [120.0],
            }
        )
        store = _StubStore({"AAPL": frame})
        signal_registry = {
            "AAPL": {
                "side": "sell",
                "price_cents": 10000,  # entry $100
                "registered_at": registered,
                "metadata": {},
            }
        }
        settle = self._build_settler(monkeypatch, signal_registry, store)
        # Short signal but price went up → unfavorable
        assert settle({"AAPL"}) == [("AAPL", False)]

    def test_skips_before_horizon(self, monkeypatch):
        registered = (datetime.now(UTC) - timedelta(days=5)).isoformat()
        store = _StubStore({"AAPL": pd.DataFrame()})
        signal_registry = {
            "AAPL": {
                "side": "buy",
                "price_cents": 10000,
                "registered_at": registered,
                "metadata": {"horizon_days": 21},
            }
        }
        settle = self._build_settler(monkeypatch, signal_registry, store)
        assert settle({"AAPL"}) == []

    def test_skips_missing_signal(self, monkeypatch):
        store = _StubStore({})
        settle = self._build_settler(monkeypatch, {}, store)
        assert settle({"AAPL"}) == []


# ---------------------------------------------------------------------
# Futures settler — parquet-backed continuous series
# ---------------------------------------------------------------------


class _StubPoint:
    def __init__(self, observation_date, raw_settle_cents):
        from datetime import date as _date

        self.observation_date = (
            observation_date
            if isinstance(observation_date, _date)
            else _date.fromisoformat(observation_date)
        )
        self.raw_settle_cents = int(raw_settle_cents)
        self.adjusted_settle_cents = int(raw_settle_cents)
        self.front_month = ""


class TestFuturesSettler:
    @staticmethod
    def _patch(monkeypatch, *, series_map, expiry):
        from datetime import date as _date

        def _fake_builder(base_dir):  # noqa: ARG001
            def _fetch(root):
                return series_map.get(root)

            return _fetch

        # Stub the registry to return a fixed expiry.
        from sibyl.markets import futures_registry as freg

        class _Reg:
            def expiry_for(self, root, year, month_code):  # noqa: D401, ARG002
                return expiry if isinstance(expiry, _date) else _date.fromisoformat(expiry)

        monkeypatch.setattr(freg, "FuturesContractRegistry", lambda: _Reg(), raising=True)

        # Monkeypatch the parquet series fetcher module path used by the
        # settler's local import.
        from sibyl.trading.futures import parquet_series_fetcher as pqsf

        monkeypatch.setattr(pqsf, "build_parquet_series_fetcher", _fake_builder, raising=True)

    @staticmethod
    def _past_expiry(days_back: int = 30):
        from datetime import date as _date

        return _date.today() - timedelta(days=days_back)

    @staticmethod
    def _future_expiry(days_ahead: int = 90):
        from datetime import date as _date

        return _date.today() + timedelta(days=days_ahead)

    def test_long_position_settle_up_favorable(self, monkeypatch):
        from datetime import timedelta as _td

        expiry = self._past_expiry(30)
        series = [_StubPoint(expiry - _td(days=1), 500000), _StubPoint(expiry, 510000)]
        self._patch(monkeypatch, series_map={"MES": series}, expiry=expiry)

        signal_registry = {"MESH26": {"side": "buy", "price_cents": 500000, "registered_at": ""}}
        settle = factory_mod._make_futures_settler(signal_registry, client=None)
        # settle (510_000) > entry (500_000) and side=buy → favorable
        assert settle({"MESH26"}) == [("MESH26", True)]

    def test_short_position_settle_up_unfavorable(self, monkeypatch):
        expiry = self._past_expiry(30)
        series = [_StubPoint(expiry, 520000)]
        self._patch(monkeypatch, series_map={"MES": series}, expiry=expiry)

        signal_registry = {"MESH26": {"side": "sell", "price_cents": 500000, "registered_at": ""}}
        settle = factory_mod._make_futures_settler(signal_registry, client=None)
        assert settle({"MESH26"}) == [("MESH26", False)]

    def test_skips_before_expiry(self, monkeypatch):
        expiry = self._future_expiry(90)
        series = [_StubPoint(self._past_expiry(180), 500000)]
        self._patch(monkeypatch, series_map={"MES": series}, expiry=expiry)

        signal_registry = {"MESH30": {"side": "buy", "price_cents": 500000, "registered_at": ""}}
        settle = factory_mod._make_futures_settler(signal_registry, client=None)
        assert settle({"MESH30"}) == []

    def test_skips_when_signal_registry_empty(self, monkeypatch):
        expiry = self._past_expiry(30)
        series = [_StubPoint(expiry, 500000)]
        self._patch(monkeypatch, series_map={"MES": series}, expiry=expiry)

        settle = factory_mod._make_futures_settler({}, client=None)
        assert settle({"MESH26"}) == []

    def test_unknown_root_returns_empty(self, monkeypatch):
        self._patch(monkeypatch, series_map={}, expiry=self._past_expiry(30))

        signal_registry = {"MESH26": {"side": "buy", "price_cents": 500000, "registered_at": ""}}
        settle = factory_mod._make_futures_settler(signal_registry, client=None)
        # No series for MES → skip
        assert settle({"MESH26"}) == []

    def test_missing_parquet_is_retried_not_cached(self, monkeypatch):
        # Regression for the cache-empty trap: cleanup_models wipes
        # data/futures/<root>_continuous.parquet on gmk. If the settler
        # cached the empty result from the first miss, subsequent expiries
        # would silently skip until the worker restarts, breaking the
        # flywheel for futures.
        from datetime import date as _date

        expiry = self._past_expiry(30)

        call_count = {"n": 0}

        def _fake_builder(base_dir):  # noqa: ARG001
            def _fetch(root):
                call_count["n"] += 1
                # First call: parquet missing (cleanup_models just ran).
                # Second call: rebuilt out-of-band, data is back.
                if call_count["n"] == 1:
                    return []
                return [_StubPoint(expiry, 510000)]

            return _fetch

        from sibyl.markets import futures_registry as freg
        from sibyl.trading.futures import parquet_series_fetcher as pqsf

        class _Reg:
            def expiry_for(self, root, year, month_code):  # noqa: ARG002
                return expiry if isinstance(expiry, _date) else _date.fromisoformat(expiry)

        monkeypatch.setattr(freg, "FuturesContractRegistry", lambda: _Reg(), raising=True)
        monkeypatch.setattr(pqsf, "build_parquet_series_fetcher", _fake_builder, raising=True)

        signal_registry = {"MESH26": {"side": "buy", "price_cents": 500000, "registered_at": ""}}
        settle = factory_mod._make_futures_settler(signal_registry, client=None)

        # First call: empty parquet → skip. Cache must NOT pin [].
        assert settle({"MESH26"}) == []
        # Second call: parquet now populated → should settle.
        assert settle({"MESH26"}) == [("MESH26", True)]
        assert call_count["n"] == 2


# ── #2393 round 1: the composer carries a last fair price, and never two of them ──────


def test_the_composer_carries_a_last_fair_price_beside_a_plain_list_settler():
    # F8a: a weather batch with a fractional payout, composed with a plain-list settler
    # (every other domain), keeps both: the item, the pending id, and the price.
    from sibyl.execution.live_trader import SettlementBatch

    weather = lambda ids: SettlementBatch(  # noqa: E731
        [("W-YES", True)], pending={"W-WAIT"}, fractional={"W-PRICE": 99}
    )
    composed = factory_mod._compose_settlers([weather, lambda ids: [("C-1", False)]])
    out = composed({"W-YES", "W-WAIT", "W-PRICE", "C-1"})
    assert list(out) == [("W-YES", True), ("C-1", False)]
    assert (out.pending, out.fractional) == (frozenset({"W-WAIT"}), {"W-PRICE": 99})


@pytest.mark.parametrize(
    "prices", [(99, 98), (98, 99), (99, 98, 99)], ids=["99-98", "98-99", "99-98-99"]
)
def test_settlers_pricing_one_contract_differently_book_none_in_any_order(prices, caplog):
    # F7: last-wins would book whichever settler ran last. Conflicting cents are dropped
    # and named (fail closed), whichever order they arrive in (round 2: a '!=' -> '>'
    # mutant survived one order); the same price from every settler is one price.
    from sibyl.execution.live_trader import SettlementBatch

    settlers = [(lambda ids, c=c: SettlementBatch(fractional={"X": c, "SAME": 40})) for c in prices]
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
        out = factory_mod._compose_settlers(settlers)({"X", "SAME"})
    assert out.fractional == {"SAME": 40}
    assert sum("X has conflicting" in r.getMessage() for r in caplog.records) == 1
