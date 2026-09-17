"""Sports fallback uses the official final market, with bounded fair reads."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from sibyl.cli import factory
from sibyl.exchanges.kalshi.auth import KalshiAuth
from sibyl.exchanges.kalshi.client import ContractNotFoundError, KalshiClient


def official_transport(monkeypatch, rows):
    calls = []
    monkeypatch.setattr(KalshiAuth, "from_env", lambda: object())

    async def request(self, method, path, **kwargs):
        assert method == "GET"
        ticker = path.removeprefix("/markets/")
        calls.append(ticker)
        row = rows[ticker] if isinstance(rows, dict) else rows(ticker)
        if isinstance(row, Exception):
            raise row
        return {"market": row}

    monkeypatch.setattr(KalshiClient, "_request", request)
    return calls


def market(requested_ticker, **overrides):
    return {
        "ticker": requested_ticker,
        "status": "finalized",
        "result": "yes",
        "settlement_ts": "2020-09-20T12:00:00Z",
        "settlement_value_dollars": "1.0000",
        **overrides,
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "determined"},
        {"status": "disputed"},
        {"status": "amended"},
        {"status": "closed"},
        {"status": ""},
        {"ticker": "OTHER"},
        {"settlement_ts": None},
        {"settlement_ts": "bad"},
        {"settlement_ts": "2099-01-01T00:00:00Z"},
        {"settlement_ts": "2020-09-20T12:00:00"},
        {"settlement_value_dollars": "0.5"},
        {"settlement_value_dollars": "0"},
        {"settlement_value_dollars": "NaN"},
        {"result": "scalar"},
        {"market_type": "scalar"},
    ],
)
def test_official_result_requires_matching_final_binary_evidence(monkeypatch, overrides):
    official_transport(monkeypatch, {"MARKET": market("MARKET", **overrides)})
    assert factory._kalshi_results_detailed(["MARKET"]) == ({"MARKET": None}, set())


@pytest.mark.parametrize("result,value", [("yes", "1.0000"), ("no", "0.0000"), ("yes", None)])
def test_official_final_binary_result_uses_actual_listing_parser(monkeypatch, result, value):
    official_transport(
        monkeypatch, {"MARKET": market("MARKET", result=result, settlement_value_dollars=value)}
    )
    assert factory._kalshi_results_detailed(["MARKET"]) == ({"MARKET": result}, set())


def test_not_found_is_distinct_from_transport_failure(monkeypatch):
    official_transport(
        monkeypatch, {"gone": ContractNotFoundError("gone"), "offline": OSError("offline")}
    )
    assert factory._kalshi_results_detailed(["gone", "offline"]) == (
        {"gone": None, "offline": None},
        {"gone"},
    )


def missing_db():
    return SimpleNamespace(fetch_one=lambda *args: None, fetch_all=lambda *args: [])


@pytest.mark.parametrize(
    "ticker",
    [
        "KXNHLGAME-20JAN15BOSTOR-TOR",
        "KXNHLGAME-20JAN15BOSTOR-PL-BOS-1.5",
        "KXNHLGAME-20JAN15BOSTOR-TOTAL-O6.5",
        "KXNHLSPREAD-20JAN15BOSTOR-BOS1.5",
        "KXNHLTOTAL-20JAN15BOSTOR-6.5",
    ],
)
def test_nhl_stale_game_and_price_contracts_use_official_result(monkeypatch, ticker):
    calls = official_transport(
        monkeypatch, lambda cid: market(cid, result="no", settlement_value_dollars="0")
    )
    assert factory._make_nhl_settler(db=missing_db())({ticker}) == [(ticker, False)]
    assert calls == [ticker]


@pytest.mark.parametrize(
    "ticker",
    [
        "KXNFL-20-SPREAD-KC-BAL--3.5",
        "KXNFL-20-TOTAL-KC-BAL-44.5",
        "KXNFLSPREAD-20SEP13KCBAL-KC3.5",
        "KXNFLTOTAL-20SEP13KCBAL-44.5",
    ],
)
def test_nfl_price_contracts_use_official_result_without_spread_math(monkeypatch, ticker):
    calls = official_transport(monkeypatch, lambda cid: market(cid))
    assert factory._make_nfl_settler(db=missing_db())({ticker}) == [(ticker, True)]
    assert calls == [ticker]


@pytest.mark.parametrize("domain", ["nfl", "nhl", "mlb"])
def test_fallback_is_bounded_and_rotates_past_persistent_pending_head(monkeypatch, domain):
    # Valid dated game aliases with distinct outcome suffixes; first50 never finalize.
    prefix = {
        "nfl": "KXNFLSPREAD-20SEP13KCBAL-",
        "nhl": "KXNHLTOTAL-20JAN15BOSTOR-",
        "mlb": "KXMLBTOTAL-20JUL15NYYBOS-",
    }[domain]
    cids = {prefix + f"{i:03}" for i in range(105)}
    ordered = sorted(cids)
    calls = official_transport(
        monkeypatch,
        lambda cid: market(cid, status="determined" if cid in ordered[:50] else "finalized"),
    )
    settle = getattr(factory, f"_make_{domain}_settler")(db=missing_db())
    resolved = set()
    for _ in range(3):
        before = len(calls)
        resolved.update(cid for cid, outcome in settle(cids) if outcome)
        assert len(calls) - before <= 50
    assert set(calls) == cids
    assert resolved == set(ordered[50:])


@pytest.mark.parametrize("domain", ["nfl", "nhl", "mlb"])
def test_today_future_or_invalid_alias_is_not_queried(monkeypatch, domain):
    today = datetime.now(UTC).strftime("%y%b%d").upper()
    prefix = f"KX{domain.upper()}TOTAL"
    cids = {
        f"{prefix}-{today}BOSTOR-6.5",
        f"{prefix}-99JAN15BOSTOR-6.5",
        f"{prefix}-20FEB31BOSTOR-6.5",
        "UNRELATED",
    }
    calls = official_transport(monkeypatch, lambda cid: market(cid))
    assert getattr(factory, f"_make_{domain}_settler")(db=missing_db())(cids) == []
    assert calls == []


@pytest.mark.parametrize(
    "domain,ticker",
    [
        ("nfl", "KXNFLGAME-20SEP13KCBAL-KC"),
        ("nhl", "KXNHL-20-BOS"),
        ("mlb", "KXMLBGAME-20JUL151900NYYBOS-BOS"),
    ],
)
def test_settler_refuses_results_for_unrequested_contract(monkeypatch, domain, ticker):
    monkeypatch.setattr(factory, "_kalshi_results_sync", lambda cids: {"FOREIGN": "yes"})
    monkeypatch.setattr(
        factory, "_kalshi_results_detailed", lambda cids: ({"FOREIGN": "yes"}, {"FOREIGN"})
    )
    assert getattr(factory, f"_make_{domain}_settler")(db=missing_db())({ticker}) == []


def test_existing_nfl_season_pool_does_not_repeat_only_first_fifty(monkeypatch):
    cids = {f"KXNFL-20-WINTOTAL-KC-O{i}.5" for i in range(105)}
    calls = official_transport(monkeypatch, lambda cid: market(cid, status="determined"))
    db = SimpleNamespace(fetch_one=lambda *args: (31, 24))
    settle = factory._make_nfl_settler(db=db)
    for _ in range(3):
        settle(cids)
    assert set(calls) == cids


@pytest.mark.parametrize(
    "domain,ticker",
    [
        ("nfl", "KXNFL-20-SPREAD-KC-BAL--3.5"),
        ("nhl", "KXNHLGAME-20JAN15BOSTOR-TOR"),
        ("mlb", "KXMLBGAME-20JUL151900NYYBOS-BOS"),
    ],
)
def test_unavailable_final_proof_is_explicitly_pending(monkeypatch, domain, ticker):
    official_transport(monkeypatch, lambda cid: market(cid, status="disputed"))
    batch = getattr(factory, f"_make_{domain}_settler")(db=missing_db())({ticker})
    assert batch == []
    assert batch.pending == {ticker}


@pytest.mark.parametrize("row", [(None, None, "FUT"), (1, 0, "LIVE"), (3, 3, "FINAL")])
def test_nhl_stale_unfinished_or_rescheduled_row_uses_final_venue(monkeypatch, row):
    ticker = "KXNHLGAME-20JAN15BOSTOR-TOR"
    calls = official_transport(monkeypatch, lambda cid: market(cid))
    db = SimpleNamespace(fetch_one=lambda *args: row)
    assert factory._make_nhl_settler(db=db)({ticker}) == [(ticker, True)]
    assert calls == [ticker]


@pytest.mark.parametrize("ticker", ["KXMLB-20-SPREAD-BOS--1.5", "KXMLB-20-TOTAL-O8.5"])
def test_dateless_mlb_spread_total_requires_venue_proof(monkeypatch, ticker):
    calls = official_transport(monkeypatch, lambda cid: market(cid))
    assert factory._make_mlb_settler(db=missing_db())({ticker}) == [(ticker, True)]
    assert calls == [ticker]


def test_game_grace_uses_eastern_day_at_utc_midnight(monkeypatch):
    import datetime as dt

    class MidnightUTC(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 9, 17, 1, tzinfo=UTC)

    monkeypatch.setattr(
        factory,
        "_dt",
        SimpleNamespace(datetime=MidnightUTC, UTC=UTC, date=dt.date, timedelta=dt.timedelta),
    )
    # At 01:00 UTC the Kalshi date remains Sep16, so Sep15 is only one day old.
    assert not factory._sports_game_is_stale("2026-09-15")
    assert factory._sports_game_is_stale("2026-09-14")
