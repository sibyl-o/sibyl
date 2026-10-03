"""One weather cycle through the REAL composition root writes observation rows.

The BLOCKED criterion on PR #2014: *one weather cycle through the real
composition root, venue stubbed only at the network seam, asserting rows written
> 0*. Every other test of the recorder injects `_quote_quality_info` or
`_record_alpha_prediction` directly and so proves only static reachability — a
recorder wired to a quote cache only crypto ever filled passed all of them.

The book composed here is the shape of the live `sibyl-paper-weather.service`
(`/etc/sibyl/paper_weather.toml`, read 2026-09-07): strategy `directional`,
`model_dir` pinned to `models/weather_v2`, `[tournament] model_id =
"weather_v2"` as the ledger identity, forecast feeder on. That is the ONLY
weather book with a ledger identity source — every one of the 5,381 weather
rows on gmk is `weather_v2 / v2 / directional`; the ensemble book has no
`[tournament]` block and no `@production` sentinel, so `_record_alpha_prediction`
returns None for everything it scores (see the last test).

What is REAL here: `create_live_trader` (the factory), `PaperMarketClient`, the
`KalshiQuoteFeed` + `KalshiPriceFeed` the factory composes, the weather
`DomainRegistry` with `WeatherPredictionModel` loaded from `models/weather_v2`,
`DirectionalStrategy` under its `WeatherStrategyWrapper`, `ladder_cache`,
`LiveTrader.start` / `_poll_cycle` / `stop`,
`_record_weather_baseline_observations`, `_record_alpha_prediction`,
`_resolve_alpha_model_identity`, `mint_signal_provenance` and
`AlphaEventLedger.record_prediction`.

What is stubbed, and why each is the smallest seam available:

* **Kalshi HTTP** — `httpx.AsyncClient.request`, the ONE transport both the
  public quote sweep (`quote_feed._fetch_public_quote`) and the authenticated
  `KalshiClient._request` go through. Serves `GET /markets/{ticker}` from a
  canned two-sided book; everything else 404s. `parse_market_listing`,
  `two_sided_quote_ok`, `update_quote`, `quote_quality` all run for real.
* **Kalshi credentials** — a throwaway RSA key in the env (conftest scrubs the
  real ones), so the factory builds the authenticated scan/price clients
  exactly as it does on gmk instead of skipping them with a warning.
* **Open-Meteo / GFS** — `WeatherForecastService.refresh`, the network method
  the feeder calls; the stub fills the service's own cache the way a real
  refresh does, so `get_prediction_context` -> `predict_full` -> the PAVA
  ladder memo are all the production path.
* **Postgres** — `AlphaEventLedger(db=<fake>)`, the ledger's documented
  injection point. `record_prediction` runs its real identity validation; the
  fake only captures the INSERT.
* **The model registry** — the JSON backend reading a temp
  `models/registry.json` (via `monkeypatch.chdir`) that holds weather's
  production entry, which `_resolve_alpha_model_identity` needs for the
  version. gmk runs the PG backend; `ModelRegistry().get` is the same call.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]
WEATHER_MODEL_DIR = REPO / "models" / "weather_v2"
MODEL_ID = "weather_v2"
MODEL_VERSION = 2

# One scanned strike ladder: a COMPLETE daily-high partition of one NY event, dated a
# few days out so `_filter_expired_contracts` keeps them and nothing settles.
#
#     less 80 -> Y<=79 | [80,81] | [82,83] | [84,85] | greater 85 -> Y>=86
#
# The previous fixture was `(80.5, 84.5, 86.5)`: three intervals, no tails, and floors
# 80/84/86 — a 4-degree gap where the venue's pitch is 2. The model refuses that now,
# correctly, and this test went to zero rows. It is the same invented shape as the pure-T
# CRPS fixture: not a partition, and not something the venue lists.
TARGET = (datetime.now(UTC) + timedelta(days=3)).date()
EVENT_STAMP = TARGET.strftime("%y%b%d").upper()
STRIKES = (80.0, 80.5, 82.5, 84.5, 85.0)
CONTRACTS = [
    f"KXHIGHNY-{EVENT_STAMP}-{'T' if float(t).is_integer() else 'B'}{int(t) if float(t).is_integer() else t}"
    for t in STRIKES
]
#: The venue's book, per ticker: (yes_bid, yes_ask) cents.
BOOK = {cid: (40 + 2 * i, 44 + 2 * i) for i, cid in enumerate(CONTRACTS)}


class _CapturingDb:
    """The `_DbLike` slice `AlphaEventLedger` needs, recording every INSERT."""

    def __init__(self) -> None:
        self.inserts: list[tuple[Any, ...]] = []
        self.queries: list[str] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        self.queries.append(query)
        if query.lstrip().upper().startswith("INSERT INTO ALPHA_EVENT_LEDGER"):
            self.inserts.append(tuple(params or ()))

    def execute_returning(self, query: str, params: tuple[Any, ...] | None = None):
        self.queries.append(query)
        return None

    def fetch_all_dicts(self, query: str, params: tuple[Any, ...] | None = None):
        self.queries.append(query)
        return []


def _throwaway_kalshi_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _install_kalshi_transport(monkeypatch) -> list[str]:
    """Stub the Kalshi network at the httpx transport; return the tickers hit."""
    import httpx

    hits: list[str] = []

    async def fake_request(self, method: str, url: Any, *args: Any, **kwargs: Any):
        text = str(url)
        request = httpx.Request(method, text if text.startswith("http") else f"https://x{text}")
        if "/markets/" in text:
            ticker = text.rstrip("/").rsplit("/", 1)[-1]
            hits.append(ticker)
            book = BOOK.get(ticker)
            if book is not None:
                bid, ask = book
                # The venue's shape (#2473): prices only as *_dollars, counts only as *_fp,
                # the integer fields having been removed on 2026-03-12. BOOK stays clear of
                # 29/57/58c, where the listing's legacy conversion reads a cent low, so this
                # drives the production branch end to end, and KalshiPriceFeed parses it.
                market = {
                    "ticker": ticker,
                    "status": "active",
                    "yes_bid_dollars": f"{bid / 100:.4f}",
                    "yes_ask_dollars": f"{ask / 100:.4f}",
                    "last_price_dollars": f"{(bid + ask) // 2 / 100:.4f}",
                    "yes_bid_size_fp": "10.00",
                    "yes_ask_size_fp": "10.00",
                    "volume_fp": "25.00",
                    "volume_24h_fp": "25.00",
                    "open_interest_fp": "25.00",
                }
                return httpx.Response(200, json={"market": market}, request=request)
        return httpx.Response(404, json={"error": "not found"}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
    return hits


def _install_forecast_seam(monkeypatch) -> None:
    """Stub the Open-Meteo fetch: `refresh` fills the service cache like a real one."""
    from sibyl.domains.weather.data.forecast_service import WeatherForecastService
    from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData

    async def fake_refresh(self, cities: list[str] | None = None) -> int:
        today = datetime.now(UTC).date()
        count = 0
        for city in cities or ["NYC"]:
            for d in range(self._horizon_days):
                date = (today + timedelta(days=d)).isoformat()
                self._forecasts[self._cache_key(city, date)] = ForecastData(
                    city=city,
                    target_date=date,
                    forecast_high_f=84.0,
                    forecast_low_f=66.0,
                    forecast_date=today.isoformat(),
                )
                count += 1
        self._last_refresh = datetime.now(UTC)
        return count

    monkeypatch.setattr(WeatherForecastService, "refresh", fake_refresh)


def _install_registry(tmp_path: Path, monkeypatch) -> None:
    """A JSON registry holding weather's production entry, where the trader looks."""
    from sibyl.models.registry import ModelEntry, ModelRegistry

    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.chdir(tmp_path)
    now = datetime.now(UTC).isoformat()
    ModelRegistry(path=tmp_path / "models" / "registry.json", backend="json").register(
        ModelEntry(
            model_id=MODEL_ID,
            domain="weather",
            version=MODEL_VERSION,
            path=str(WEATHER_MODEL_DIR),
            status="production",
            trained_at=now,
            registered_at=now,
            n_features=42,
        )
    )


def _config(tmp_path: Path, *, tournament_model_id: str):
    """`/etc/sibyl/paper_weather.toml`'s shape, minus the live-only knobs."""
    from sibyl.config.schema import (
        DomainConfig,
        RiskConfig,
        SibylConfig,
        TournamentConfig,
        TraderConfig,
    )

    cfg = SibylConfig(
        risk=RiskConfig(bankroll_cents=100_000),
        domains={
            "weather": DomainConfig(
                enabled=True,
                model_dir=str(WEATHER_MODEL_DIR),
                extra={"cache_dir": str(tmp_path / "forecast_cache")},
            )
        },
        trader=TraderConfig(
            mode="paper",
            domain="weather",
            contract_ids=list(CONTRACTS),
            auto_generate_contracts=False,
            paper_spread_cents=2,
        ),
        tournament=TournamentConfig(model_id=tournament_model_id),
    )
    assert cfg.strategies.weather.use_forecast_feeder is True, "mirror the live book"
    return cfg


def _compose(tmp_path, monkeypatch, *, tournament_model_id: str):
    if not (WEATHER_MODEL_DIR / "bias_corrections.json").exists():
        pytest.skip("models/weather_v2 artifact not present in this checkout")
    monkeypatch.setenv("KALSHI_KEY_ID", "aliveness-test-key")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", _throwaway_kalshi_pem())
    hits = _install_kalshi_transport(monkeypatch)
    _install_forecast_seam(monkeypatch)
    _install_registry(tmp_path, monkeypatch)

    from sibyl.cli.factory import create_live_trader
    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    trader = create_live_trader(
        _config(tmp_path, tournament_model_id=tournament_model_id),
        strategy="directional",
        domain="weather",
        paper=True,
    )
    db = _CapturingDb()
    # The ledger's injection point — the only Postgres seam. Set BEFORE the cycle
    # so every lazy `AlphaEventLedger()` construction inside the trader is
    # pre-empted by this one instance.
    trader._alpha_ledger = AlphaEventLedger(db=db)
    return trader, db, hits


@pytest.fixture
def composed(tmp_path, monkeypatch):
    return _compose(tmp_path, monkeypatch, tournament_model_id=MODEL_ID)


def _run_cycles(trader, n: int = 1) -> None:
    async def _go() -> None:
        await trader.start()
        try:
            for _ in range(n):
                await trader._poll_cycle()
        finally:
            await trader.stop()

    asyncio.run(_go())


def _rows(db: _CapturingDb) -> list[dict[str, Any]]:
    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    cols = AlphaEventLedger._INSERT_COLUMNS
    return [dict(zip(cols, params, strict=True)) for params in db.inserts]


def _observations(db: _CapturingDb) -> list[dict[str, Any]]:
    return [r for r in _rows(db) if r["strategy"] == "weather_baseline"]


def test_the_composition_is_the_live_one(composed):
    """The pieces the BLOCKED comment named must actually be in the trader."""
    from sibyl.domains.weather.model import WeatherPredictionModel
    from sibyl.execution.price_feed import KalshiPriceFeed
    from sibyl.execution.quote_feed import KalshiQuoteFeed
    from sibyl.markets.paper_client import PaperMarketClient

    trader, _db, _hits = composed
    assert isinstance(trader._client, PaperMarketClient)
    feeds: list[Any] = [trader._price_feed]
    seen: list[Any] = []
    while feeds:  # CompositePriceFeed nests; flatten it
        f = feeds.pop()
        seen.append(f)
        feeds.extend(getattr(f, "_feeds", ()))
    assert any(isinstance(f, KalshiQuoteFeed) for f in seen), "the quote sweep is not composed"
    assert any(isinstance(f, KalshiPriceFeed) for f in seen), "the Kalshi price feed is absent"
    assert isinstance(trader._domain_registry.get_model("weather"), WeatherPredictionModel)
    assert trader._config.tournament_model_id == MODEL_ID


def test_one_cycle_writes_observation_rows(composed):
    trader, db, hits = composed

    _run_cycles(trader, 1)

    # The venue seam was exercised — the quote came THROUGH the wire, not from
    # an injected snapshot.
    assert set(CONTRACTS) <= set(hits), f"quote sweep never asked the venue: {hits}"
    for cid in CONTRACTS:
        qq = trader._client.quote_quality(cid)
        assert qq is not None and qq["source"] == "kalshi_live" and qq["fresh"], qq
        assert (qq["bid_cents"], qq["ask_cents"]) == BOOK[cid]

    observations = _observations(db)
    assert len(observations) > 0, (
        "rows written == 0: the recorder is a no-op through the real composition root; "
        f"ledger queries seen: {db.queries[-5:]}"
    )
    assert {r["contract_id"] for r in observations} == set(CONTRACTS), (
        "every scanned strike of the ladder must become an observation"
    )
    for r in observations:
        assert r["domain"] == "weather"
        assert (r["model_id"], r["model_version"]) == (MODEL_ID, MODEL_VERSION)
        assert r["record_only"] is True
        assert (r["quote_bid_cents"], r["quote_ask_cents"]) == BOOK[r["contract_id"]]
        assert r["quote_observed_at"] is not None
        assert 0.0 <= float(r["predicted_prob"]) <= 1.0
        assert r["event_ticker"] == f"WX:DAILY_HIGH:{TARGET.isoformat()}:NY"
    # One shared snapshot per ladder: a CDF can be reassembled from these rows.
    assert len({r["predicted_at"] for r in observations}) == 1
    # The probabilities are the CELL MASSES the book priced, served from the same memo
    # the strategy acted on. They are a DISTRIBUTION over the event's partition, so the
    # invariant is that they total 1 — not that they decrease.
    #
    # This assertion used to be `probs == sorted(probs, reverse=True)`, a monotone
    # non-increasing exceedance ladder. That was correct while the recorded number was a
    # survival value P(high > t). A cell mass is not monotone in the strike and must not
    # be: for a forecast inside the ladder the shape rises to the containing cell and
    # falls away, and forcing it to decrease would be the representation error this PR
    # removes, re-asserted by the test.
    by_strike = {
        float(r["contract_id"].rsplit("-", 1)[1].lstrip("TB")): float(r["predicted_prob"])
        for r in observations
    }
    probs = [by_strike[t] for t in STRIKES]
    assert all(0.0 <= p <= 1.0 for p in probs), probs
    assert sum(probs) == pytest.approx(1.0, abs=1e-6), (
        f"the recorded cells must be a distribution over the partition, got {sum(probs)}: {probs}"
    )


def test_a_second_unmoved_cycle_writes_no_duplicate_observations(composed):
    """Cadence is the forecast identity, not the poll counter."""
    trader, db, _hits = composed
    _run_cycles(trader, 2)
    observations = _observations(db)
    assert len(observations) == len(CONTRACTS), (
        "two cycles on an unmoved forecast must record the ladder exactly once"
    )


def test_a_book_without_a_ledger_identity_records_nothing_loudly(tmp_path, monkeypatch, caplog):
    """The live `sibyl-paper-weather-ensemble.service` shape: `model_dir` pinned
    to a path and NO `[tournament]` block, so `_record_alpha_prediction` has no
    `model_id` to attribute to and returns None for every row — decision rows
    included, which is why every weather row on gmk is `directional`. The
    recorder cannot repair that (attribution is the operator's call: arming a
    tournament id also arms the validator-outcome bridge), but it must not fail
    silently: the funnel must show built > written and warn.
    """
    trader, db, _hits = _compose(tmp_path, monkeypatch, tournament_model_id="")
    with caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"):
        _run_cycles(trader, 1)
    assert _observations(db) == []
    baseline_warnings = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno >= logging.WARNING and rec.getMessage().startswith("weather baseline:")
    ]
    # The ladder WAS built (3 observations) and NONE landed — the funnel must say
    # so at WARNING and leave every leg unobserved for the next pass to retry,
    # so the gap is visible in journald every cycle rather than once at boot.
    assert any(f"0/{len(CONTRACTS)}" in msg and "retry" in msg for msg in baseline_warnings), (
        baseline_warnings
    )


def test_observation_rows_land_labelled_p_yes_with_their_basis(composed):
    """prob_convention (PR-1), end to end through the REAL composition root.

    The observation cohort does NOT pass through `predict_full`'s output: the recorder
    builds its Signals from the model's `_cell_memo`. So the model's attestation can never
    reach it, and it carries its own declaration from the one caller that knows the lookup
    is the placed-cell mass. This drives that caller, not the builder, to the INSERT.
    """
    trader, db, _hits = composed
    _run_cycles(trader, 1)
    observations = _observations(db)
    assert observations, "vacuous: no observation rows were written"
    for r in observations:
        assert r["prob_convention"] == "p_yes", r
        assert r["prob_convention_basis"] == "writer:weather_baseline/cell_memo", r


def test_no_row_the_live_composition_writes_claims_p_yes_without_provenance(composed):
    """Whatever the cycle wrote (observations and any decision rows), a non-default label
    always names its basis, and a decision row's basis is the model's own attestation."""
    trader, db, _hits = composed
    _run_cycles(trader, 1)
    rows = _rows(db)
    assert rows, "vacuous: the cycle wrote nothing"
    for r in rows:
        assert r["prob_convention"] in {"p_yes", "unknown"}, r
        if r["prob_convention"] != "unknown":
            assert r["prob_convention_basis"], r
        if r["strategy"] == "directional" and r["prob_convention"] == "p_yes":
            assert r["prob_convention_basis"] == "writer:directional/weather.partition_cell_mass"


def test_the_served_market_parses_on_both_production_paths(monkeypatch):
    """#2473: the transport serves the venue's dollars/fp shape, so BOTH paths a weather book
    runs parse it: the quote sweep (legacy listing prices) and KalshiPriceFeed
    (get_market_data). On the removed integer shape the price feed raised for every
    contract and skipped each one after three tries."""
    import asyncio
    from unittest.mock import MagicMock

    import httpx

    from sibyl.exchanges.kalshi.client import KalshiClient
    from sibyl.execution.quote_feed import _fetch_public_quote

    _install_kalshi_transport(monkeypatch)
    cid = CONTRACTS[0]
    auth = MagicMock()
    auth.sign.return_value = {}

    async def run():
        client = KalshiClient(auth=auth, demo=True)
        try:
            md = await client.get_market_data(cid)
        finally:
            await client.close()
        async with httpx.AsyncClient() as http:
            quote = await _fetch_public_quote(http, cid)
        return md, quote

    md, quote = asyncio.run(run())
    assert (md.yes_bid_cents, md.yes_ask_cents) == BOOK[cid] == quote
    assert (md.volume_24h, md.open_interest) == (25, 25)
