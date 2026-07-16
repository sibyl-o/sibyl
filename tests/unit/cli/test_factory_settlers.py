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


class TestNFLSettler:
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
        # KXNFL-26-WIN-KC parses (contract_type="win") but has no kickoff
        # date — a raising db proves the settler never queries for it.
        db = _StubDB(raise_exc=RuntimeError("db must not be touched"))
        settle = factory_mod._make_nfl_settler(db=db)
        assert settle({"KXNFL-26-WIN-KC"}) == []

    def test_skips_futures_contract(self):
        db = _StubDB(raise_exc=RuntimeError("db must not be touched"))
        settle = factory_mod._make_nfl_settler(db=db)
        assert settle({"KXSB-26-KC"}) == []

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

    def test_daily_high_above_threshold_resolves_yes(self, monkeypatch):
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

        settle = factory_mod._make_weather_settler()
        # ADR-021 #52-weather: settler now carries the observed scalar (NWS high=82.0).
        assert settle({cid}) == [(cid, True, 82.0)]

    def test_daily_low_below_threshold_compact_b(self, monkeypatch):
        from sibyl.domains.weather.data.nws_fetcher import ObservationData

        kalshi_date, iso = self._past_date_str(8)
        cid = f"KXLOWDEN-{kalshi_date}-B38.5"
        obs = ObservationData(
            city="DEN",
            target_date=iso,
            observed_high_f=72.0,
            observed_low_f=35.0,  # below threshold
            precipitation_in=None,
            snowfall_in=None,
        )
        self._patch_fetch(monkeypatch, {("DEN", iso): obs})
        settle = factory_mod._make_weather_settler()
        # observed_low (35) < threshold (38.5) AND direction="B" → favorable=True;
        # the observed scalar (35.0) rides along as the 3rd element (CRPS realized y).
        assert settle({cid}) == [(cid, True, 35.0)]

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
        settle = factory_mod._make_weather_settler()
        assert settle({cid}) == [(cid, True, 84.0)]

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
            observed_high_f=86.0,  # below 88.5, direction B -> YES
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
        settle = factory_mod._make_weather_settler()
        assert settle({cid}) == [(cid, True, 86.0)]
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
        settle = factory_mod._make_futures_settler(signal_registry)
        # settle (510_000) > entry (500_000) and side=buy → favorable
        assert settle({"MESH26"}) == [("MESH26", True)]

    def test_short_position_settle_up_unfavorable(self, monkeypatch):
        expiry = self._past_expiry(30)
        series = [_StubPoint(expiry, 520000)]
        self._patch(monkeypatch, series_map={"MES": series}, expiry=expiry)

        signal_registry = {"MESH26": {"side": "sell", "price_cents": 500000, "registered_at": ""}}
        settle = factory_mod._make_futures_settler(signal_registry)
        assert settle({"MESH26"}) == [("MESH26", False)]

    def test_skips_before_expiry(self, monkeypatch):
        expiry = self._future_expiry(90)
        series = [_StubPoint(self._past_expiry(180), 500000)]
        self._patch(monkeypatch, series_map={"MES": series}, expiry=expiry)

        signal_registry = {"MESH30": {"side": "buy", "price_cents": 500000, "registered_at": ""}}
        settle = factory_mod._make_futures_settler(signal_registry)
        assert settle({"MESH30"}) == []

    def test_skips_when_signal_registry_empty(self, monkeypatch):
        expiry = self._past_expiry(30)
        series = [_StubPoint(expiry, 500000)]
        self._patch(monkeypatch, series_map={"MES": series}, expiry=expiry)

        settle = factory_mod._make_futures_settler({})
        assert settle({"MESH26"}) == []

    def test_unknown_root_returns_empty(self, monkeypatch):
        self._patch(monkeypatch, series_map={}, expiry=self._past_expiry(30))

        signal_registry = {"MESH26": {"side": "buy", "price_cents": 500000, "registered_at": ""}}
        settle = factory_mod._make_futures_settler(signal_registry)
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
        settle = factory_mod._make_futures_settler(signal_registry)

        # First call: empty parquet → skip. Cache must NOT pin [].
        assert settle({"MESH26"}) == []
        # Second call: parquet now populated → should settle.
        assert settle({"MESH26"}) == [("MESH26", True)]
        assert call_count["n"] == 2
