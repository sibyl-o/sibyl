"""Mid-band trade filter + crypto pre-gate record-once (S1 evidence).

Two coupled LiveTrader changes:

1. crypto joins the pre-gate record path (``_PRE_GATE_RECORD_DOMAINS``): every
   scanned crypto contract is recorded to the alpha ledger BEFORE the
   risk/approval gate, once per contract (the ``_RECORD_ONCE_DOMAINS`` seen-set
   dedups the legacy post-approval record call too), so the band structure of
   the model's skill stays observable even though the filter blocks trading.
2. ``[trader.market_band_filter]`` — config-driven, domain-scoped ENTRY gate
   applied after the pre-gate record and before the risk pipeline: rejects
   TRADING (never recording) when band = |price_cents/100 - 0.5| falls outside
   [band_min, band_max].

Default band provenance (S1 skill map, live gmk, n=384 side-reconstructed
settled v16b contracts): v16b skill vs Kalshi mid = +0.017 overall; +0.105 with
80.6% hit in the MID band |market_prob - 0.5| in [0.15, 0.35] (n=103); ~zero
near-money (<0.15); NEGATIVE (-0.065) far-OTM (>0.35).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.live_trader import (
    _PRE_GATE_RECORD_DOMAINS,
    _RECORD_ONCE_DOMAINS,
    LiveTrader,
    LiveTraderConfig,
)
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.markets.base import Position, Side
from sibyl.trading.signal import Signal

pytestmark = pytest.mark.anyio


def _sig(
    cid: str = "KXBTC-26JUN0508-B62000",
    *,
    domain: str = "crypto",
    price_cents: int = 30,
    side: Side = Side.YES,
) -> Signal:
    return Signal(
        contract_id=cid,
        side=side,
        quantity=1,
        price_cents=price_cents,
        edge_cents=10,
        model_prob=0.5,
        confidence=0.5,
        strategy="directional",
        domain=domain,
        metadata={},
        created_at=datetime.now(UTC),
    )


# ── Constants ───────────────────────────────────────────────────────────────


def test_pre_gate_record_domains_covers_weather_and_crypto():
    assert _PRE_GATE_RECORD_DOMAINS == frozenset({"weather", "crypto"})


def test_every_pre_gate_domain_is_record_once():
    # Pre-gate recording fires every scan cycle for every scanned contract, so
    # any pre-gate domain that is NOT record-once floods the ledger (the
    # economics ~230-rows/day precedent).
    assert _PRE_GATE_RECORD_DOMAINS <= _RECORD_ONCE_DOMAINS
    assert "crypto" in _RECORD_ONCE_DOMAINS


# ── _market_band_filter_rejects: band math ──────────────────────────────────


def _bare_trader(
    *,
    enabled: bool = True,
    domains: list[str] | None = None,
    band_min: float = 0.15,
    band_max: float = 0.35,
) -> LiveTrader:
    """A LiveTrader with only what _market_band_filter_rejects reads."""
    lt = LiveTrader.__new__(LiveTrader)
    lt._config = LiveTraderConfig(
        market_band_filter_enabled=enabled,
        market_band_filter_domains=domains if domains is not None else ["crypto"],
        market_band_filter_band_min=band_min,
        market_band_filter_band_max=band_max,
    )
    return lt


@pytest.mark.parametrize(
    ("price_cents", "rejected"),
    [
        # Boundaries are inclusive (tradeable): band == band_min / band_max pass.
        (35, False),  # band = 0.15 exactly → trade
        (65, False),  # band = 0.15 exactly (other side) → trade
        (15, False),  # band = 0.35 exactly → trade
        (85, False),  # band = 0.35 exactly (other side) → trade
        # Mid-band interior → trade.
        (25, False),  # band = 0.25
        (75, False),  # band = 0.25
        # Near-money (band < 0.15) → reject.
        (36, True),  # band = 0.14
        (64, True),  # band = 0.14
        (50, True),  # band = 0.00 — the paper unknown-price placeholder → safe reject
        # Far-OTM (band > 0.35, NEGATIVE measured skill) → reject.
        (14, True),  # band = 0.36
        (86, True),  # band = 0.36
        (5, True),  # band = 0.45
        (95, True),  # band = 0.45
    ],
)
def test_band_boundaries(price_cents: int, rejected: bool):
    lt = _bare_trader()
    assert lt._market_band_filter_rejects(_sig(price_cents=price_cents)) is rejected


def test_filter_disabled_by_default_and_never_rejects():
    # Repo default is OFF (overlays-off convention) — behavior identical to
    # pre-filter code even at band=0.
    assert LiveTraderConfig().market_band_filter_enabled is False
    lt = _bare_trader(enabled=False)
    for price in (50, 5, 95, 30):
        assert lt._market_band_filter_rejects(_sig(price_cents=price)) is False


def test_non_crypto_domain_untouched():
    lt = _bare_trader()
    assert lt._market_band_filter_rejects(_sig(domain="nfl", price_cents=50)) is False
    assert lt._market_band_filter_rejects(_sig(domain="weather", price_cents=5)) is False


def test_default_band_matches_s1_evidence():
    cfg = LiveTraderConfig()
    assert cfg.market_band_filter_band_min == 0.15
    assert cfg.market_band_filter_band_max == 0.35
    assert cfg.market_band_filter_domains == ["crypto"]


def test_exit_signal_exempt_from_band_filter():
    # ENTRY gate only: an opposite-side signal against a held position (how the
    # directional strategy expresses exits/stop-losses on Kalshi binaries) must
    # NEVER be band-blocked — a collapsing position leaves the band exactly when
    # its stop-loss must fire.
    lt = _bare_trader()
    held = Position(
        contract_id="KXBTC-26JUN0508-B62000",
        side=Side.YES,
        quantity=5,
        avg_entry_cents=65,
    )
    exit_sig = _sig(price_cents=10, side=Side.NO)  # band = 0.40, but it's a close
    assert lt._market_band_filter_rejects(exit_sig, positions=[held]) is False
    # Same price as a fresh ENTRY (no held position) is rejected.
    assert lt._market_band_filter_rejects(exit_sig, positions=[]) is True
    # Same-side add-on (not a close) is still an entry → rejected.
    same_side = _sig(price_cents=10, side=Side.YES)
    assert lt._market_band_filter_rejects(same_side, positions=[held]) is True


# ── Pipeline: pre-gate record + band rejection through _process_cycle_signals ─


def _pipeline_trader(
    *,
    enabled: bool = True,
    band_min: float = 0.15,
    band_max: float = 0.35,
) -> tuple[LiveTrader, MagicMock, AsyncMock, list[str]]:
    """A fully-constructed LiveTrader with mocks + a call-order log."""
    client = AsyncMock()
    strategy = AsyncMock()
    risk = MagicMock()
    risk.kill_switch = MagicMock()
    risk.kill_switch.is_triggered = False
    executor = AsyncMock()
    pnl = MagicMock()

    config = LiveTraderConfig(
        market_band_filter_enabled=enabled,
        market_band_filter_domains=["crypto"],
        market_band_filter_band_min=band_min,
        market_band_filter_band_max=band_max,
    )
    trader = LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk,
        executor=executor,
        pnl_tracker=pnl,
    )

    trader._cycle_signals = []  # normally initialized by start()

    calls: list[str] = []
    trader._record_alpha_prediction = lambda s: calls.append(f"record:{s.contract_id}")  # type: ignore[method-assign]

    def _check(signal, positions=None, orderbook=None, features=None):
        calls.append(f"risk:{signal.contract_id}")
        return SimpleNamespace(approved=True, reason="", layer="", signal=signal, reduced=False)

    risk.check_signal.side_effect = _check
    executor.submit_signal.return_value = SimpleNamespace(
        order_id="o1", contract_id="c", side=Side.YES, price_cents=30, quantity=1
    )
    trader._trade_approval_check = lambda s: True  # type: ignore[method-assign]
    trader._foreign_contract_blocked = lambda c: False  # type: ignore[method-assign]
    trader._publish_tournament_rec = lambda s: None  # type: ignore[method-assign]
    return trader, risk, executor, calls


async def test_crypto_in_band_not_recorded_mid_loop_but_still_trades():
    # P1b (ADR-023): crypto records its FULL scalar-bracket ladder via the
    # end-of-cycle single-writer pass (_record_crypto_full_ladders), NOT mid-loop —
    # so an in-band crypto signal is NOT recorded here. The trade pipeline (band
    # filter → risk → execute) is entirely unaffected by the recording suppression.
    trader, risk, executor, calls = _pipeline_trader()
    sig = _sig(price_cents=30)  # in-band → proceeds to risk + execution

    await trader._process_cycle_signals([sig], positions=[])

    assert f"record:{sig.contract_id}" not in calls  # single-writer: no mid-loop record
    assert f"risk:{sig.contract_id}" in calls  # trade pipeline unaffected
    executor.submit_signal.assert_awaited_once()


async def test_band_rejected_crypto_not_recorded_mid_loop_and_never_traded():
    # P1b: a band-rejected crypto signal is NOT recorded mid-loop (single-writer;
    # its event is tracked + recorded end-of-cycle from the full ladder instead) and
    # is still never traded. The band-filter bookkeeping is unchanged.
    trader, risk, executor, calls = _pipeline_trader()
    sig = _sig(price_cents=50)  # band = 0 → near-money reject

    await trader._process_cycle_signals([sig], positions=[])

    assert f"record:{sig.contract_id}" not in calls  # single-writer: no mid-loop record
    # …and the approval pipeline was never invoked and no order was placed.
    risk.check_signal.assert_not_called()
    executor.submit_signal.assert_not_awaited()
    assert trader._signals_blocked_band == 1
    assert trader._signals_blocked == 1
    assert trader._cycle_signals[-1]["approved"] is False
    assert trader._cycle_signals[-1]["reason"] == "market_band_filter"


async def test_filter_disabled_behavior_unchanged():
    trader, risk, executor, _calls = _pipeline_trader(enabled=False)
    sig = _sig(price_cents=50)  # would be rejected if the filter were on

    await trader._process_cycle_signals([sig], positions=[])

    risk.check_signal.assert_called_once()
    executor.submit_signal.assert_awaited_once()
    assert trader._signals_blocked_band == 0


async def test_non_crypto_signal_not_band_filtered_in_pipeline():
    trader, risk, executor, _calls = _pipeline_trader()
    sig = _sig(cid="KXNFLGAME-26SEP07-KC", domain="nfl", price_cents=50)

    await trader._process_cycle_signals([sig], positions=[])

    risk.check_signal.assert_called_once()
    executor.submit_signal.assert_awaited_once()
    assert trader._signals_blocked_band == 0


# ── Record-once: crypto records ONE ledger row per contract ─────────────────


class _FakeLedgerDb:
    """Captures alpha_event_ledger INSERTs (same shape as test_alpha_ledger_crypto)."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        params = params or ()
        if query.lstrip().startswith("INSERT INTO alpha_event_ledger"):
            m = re.search(r"\((.*?)\)\s*VALUES", query, re.DOTALL)
            assert m is not None
            cols = [c.strip() for c in m.group(1).split(",")]
            self.rows.append(dict(zip(cols, params, strict=True)))

    def execute_returning(self, query: str, params: tuple[Any, ...] | None = None):
        return None

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        return []


def _ledger_trader(db: _FakeLedgerDb) -> LiveTrader:
    lt = LiveTrader.__new__(LiveTrader)
    lt._config = SimpleNamespace(
        tournament_model_id="crypto_v16b",
        production_model_id="",
        tournament_variant="",
        ledger_domain="",
    )
    lt._alpha_model_cache = {"crypto_v16b": (1, "models/crypto_v16b")}
    lt._cycle_signals = [{"regime": 1}]
    lt._alpha_ledger = AlphaEventLedger(db=db)
    lt._signal_registry = {}
    lt._forecast_seen = set()
    return lt


def test_crypto_records_once_per_contract():
    # crypto is in _RECORD_ONCE_DOMAINS: the pre-gate call fires every scan
    # cycle AND the legacy post-approval call fires for approved signals — the
    # shared seen-set must collapse all of it to ONE decision-time row.
    db = _FakeLedgerDb()
    lt = _ledger_trader(db)
    cid = "KXBTC-26JUN0508-B62000"

    lt._record_alpha_prediction(_sig(cid))  # pre-gate, cycle 1
    lt._record_alpha_prediction(_sig(cid))  # post-approval, same cycle
    lt._record_alpha_prediction(_sig(cid))  # pre-gate, cycle 2

    assert len(db.rows) == 1
    # A different contract still records.
    lt._record_alpha_prediction(_sig("KXBTC-26JUN0508-T62000"))
    assert len(db.rows) == 2


# ── Config plumb-through (the dead-knob regression pattern) ─────────────────


def test_market_band_filter_reaches_live_trader_config():
    """[trader.market_band_filter] must reach the running trader — the
    reconciliation_escalation_threshold precedent: a TOML knob with no
    LiveTraderConfig twin is silently dead config."""
    from sibyl.cli.factory import create_live_trader
    from sibyl.config.schema import (
        DomainConfig,
        MarketBandFilterConfig,
        RiskConfig,
        SibylConfig,
        TraderConfig,
    )

    cfg = SibylConfig(
        risk=RiskConfig(bankroll_cents=50_000),
        domains={"nfl": DomainConfig(enabled=True, model_dir="/tmp/test_models")},
        trader=TraderConfig(
            mode="paper",
            contract_ids=["KXNFL-26-WIN-KC"],
            market_band_filter=MarketBandFilterConfig(
                enabled=True,
                domains=["crypto", "nfl"],
                band_min=0.2,
                band_max=0.3,
            ),
        ),
    )
    trader = create_live_trader(cfg, paper=True)
    assert trader._config.market_band_filter_enabled is True
    assert trader._config.market_band_filter_domains == ["crypto", "nfl"]
    assert trader._config.market_band_filter_band_min == 0.2
    assert trader._config.market_band_filter_band_max == 0.3


def test_market_band_filter_toml_loads_under_strict(tmp_path):
    """The nested [trader.market_band_filter] table parses into the typed
    dataclass under strict validation (the CI config-validate gate)."""
    from sibyl.config.loader import load_config
    from sibyl.config.schema import MarketBandFilterConfig

    toml = tmp_path / "band.toml"
    toml.write_text(
        """
[trader]
mode = "paper"

[trader.market_band_filter]
enabled = true
domains = ["crypto"]
band_min = 0.15
band_max = 0.35
"""
    )
    cfg = load_config(toml, strict=True)
    mbf = cfg.trader.market_band_filter
    assert isinstance(mbf, MarketBandFilterConfig)
    assert mbf.enabled is True
    assert mbf.domains == ["crypto"]
    assert mbf.band_min == 0.15
    assert mbf.band_max == 0.35


def test_market_band_filter_defaults_off_when_absent(tmp_path):
    from sibyl.config.loader import load_config

    toml = tmp_path / "noband.toml"
    toml.write_text('[trader]\nmode = "paper"\n')
    cfg = load_config(toml, strict=True)
    assert cfg.trader.market_band_filter.enabled is False
    assert cfg.trader.market_band_filter.domains == ["crypto"]
