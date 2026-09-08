"""P1b (ADR-023): end-of-cycle single-writer full-ladder crypto recording.

The crypto daemon records ALL brackets of every scalar-bracket event scored this
cycle from ONE model snapshot, under BOTH the production and shadow identities,
via a single end-of-cycle pass (``_record_crypto_full_ladders``). Mid-loop crypto
recording is SUPPRESSED at the four ``_record_alpha_prediction`` call sites so the
recorded partition telescopes to Σp≈1 (single-writer, single-snapshot).

Two test surfaces:

* ``_record_crypto_full_ladders`` in isolation on a ``__new__``-constructed
  LiveTrader (real method + provenance mint + geometry stamp, in-memory ledger) —
  the writer half.
* ``_handle_market_data`` / ``_poll_cycle`` on a fully-mocked real LiveTrader —
  the suppression + event-tracking + fail-soft half.
"""

from __future__ import annotations

import logging
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.execution.live_trader import _SHADOW_FAIL_LOG_INTERVAL_S, LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.markets.base import MarketClient, MarketData, OrderBook, Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.risk_manager import RiskCheckResult, RiskManager
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import TradingStrategy

_EVENT = "KXBTC-26JUN0508"
# A 3-leg coherent partition (Σp = 1.0): two `between/below` brackets + one tail.
_BRACKETS: dict[str, float] = {
    "KXBTC-26JUN0508-B62000": 0.2,
    "KXBTC-26JUN0508-B62500": 0.5,
    "KXBTC-26JUN0508-T63000": 0.3,
}


# ── Fakes ────────────────────────────────────────────────────────────────────


class _FakeLedgerDb:
    """Captures alpha_event_ledger INSERTs into column-keyed row dicts."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        params = params or ()
        if query.lstrip().startswith("INSERT INTO alpha_event_ledger"):
            m = re.search(r"\((.*?)\)\s*VALUES", query, re.DOTALL)
            assert m is not None
            cols = [c.strip() for c in m.group(1).split(",")]
            self.rows.append(dict(zip(cols, params, strict=True)))


class _FakeCryptoModel:
    """Production crypto model stand-in exposing ``latest_partition`` (Task 5)."""

    def __init__(
        self, partitions: dict[str, dict[str, float] | None], *, raises: bool = False
    ) -> None:
        self._partitions = partitions
        self._raises = raises
        self.calls: list[str] = []

    def latest_partition(self, event_ticker: str) -> dict[str, float] | None:
        self.calls.append(event_ticker)
        if self._raises:
            raise RuntimeError("boom: latest_partition")
        return self._partitions.get(event_ticker)


class _FakeRegistry:
    """Registry whose ``get_model('crypto')`` returns the warm production model and
    whose ``get_plugin`` resolves crypto price contracts to a crypto plugin."""

    def __init__(self, model: Any = None, *, get_model_raises: bool = False) -> None:
        self._model = model
        self._get_model_raises = get_model_raises

    def get_model(self, domain: str) -> Any:
        if self._get_model_raises:
            raise RuntimeError("boom: get_model")
        return self._model if domain == "crypto" else None

    def get_plugin(self, contract_id: str, **_kw: Any) -> Any:
        from sibyl.domains.crypto.parser import CryptoContractParser

        if CryptoContractParser().can_handle(contract_id):
            return SimpleNamespace(name="crypto")
        return None


class _FakeShadow:
    """Shadow forecaster stand-in; records which events ``record_event_ladder`` saw
    and the ``snapshot`` kwarg each call carried (the P1b cross-identity invariant)."""

    domain = "crypto"

    def __init__(self, *, raises: bool = False) -> None:
        self.ladder_calls: list[str] = []
        self.snapshots: list[Any] = []
        self.quote_maps: list[Any] = []
        self._raises = raises

    def record_event_ladder(
        self, event_ticker: str, snapshot: Any = None, quotes: Any = None
    ) -> int:
        self.ladder_calls.append(event_ticker)
        self.snapshots.append(snapshot)
        self.quote_maps.append(quotes)
        if self._raises:
            raise RuntimeError("boom: shadow record_event_ladder")
        return len(_BRACKETS)


def _ladder_trader(
    db: _FakeLedgerDb,
    *,
    model: Any = None,
    shadow: Any = None,
    registry: Any = "default",
    events: set[str] | None = None,
) -> LiveTrader:
    """A LiveTrader carrying only the attributes the full-ladder pass + the real
    ``_record_alpha_prediction`` touch (mirrors test_alpha_ledger_crypto)."""
    lt = LiveTrader.__new__(LiveTrader)
    lt._config = SimpleNamespace(
        tournament_model_id="crypto_v16b",
        production_model_id="",
        tournament_variant="",
        ledger_domain="crypto",
    )
    lt._alpha_model_cache = {"crypto_v16b": (16, "models/crypto_v16b")}
    lt._cycle_signals = [{"regime": 1}]
    lt._alpha_ledger = AlphaEventLedger(db=db)
    lt._signal_registry = {}
    lt._forecast_seen = set()
    # game-start guard state (crypto never triggers it, set defensively)
    lt._game_start_cache = {}
    lt._record_skipped_game_started = {}
    lt._record_skipped_no_game_start = {}
    lt._skipped_contracts_logged = set()
    lt._nfl_db_missing_warned = False
    lt._nhl_db_missing_warned = False
    lt._domain_registry = _FakeRegistry(model) if registry == "default" else registry
    lt._shadow_forecaster = shadow
    lt._crypto_events_scored = set(events or [])
    return lt


# ── Writer half: _record_crypto_full_ladders ────────────────────────────────


def test_full_ladder_records_all_brackets_record_only_single_snapshot():
    db = _FakeLedgerDb()
    model = _FakeCryptoModel({_EVENT: dict(_BRACKETS)})
    shadow = _FakeShadow()
    lt = _ladder_trader(db, model=model, shadow=shadow, events={_EVENT})

    lt._record_crypto_full_ladders()

    # One row per bracket — the FULL ladder, not just the near-money subset.
    assert len(db.rows) == len(_BRACKETS)
    # Every row is record_only (P1b: crypto paper is observe-only, all forecasts).
    assert all(r["record_only"] is True for r in db.rows)
    # Production identity (resolved from tournament_model_id).
    assert {r["model_id"] for r in db.rows} == {"crypto_v16b"}
    assert {r["model_version"] for r in db.rows} == {16}
    assert {r["domain"] for r in db.rows} == {"crypto"}
    # SINGLE SNAPSHOT: all brackets share ONE predicted_at.
    assert len({r["predicted_at"] for r in db.rows}) == 1
    # The recorded probs ARE the model's partition and telescope to ~1.
    got = {r["contract_id"]: r["predicted_prob"] for r in db.rows}
    assert got == pytest.approx(_BRACKETS)
    assert sum(got.values()) == pytest.approx(1.0)
    # Partition grouping key.
    assert {r["event_ticker"] for r in db.rows} == {_EVENT}
    # Shadow identity recorded exactly once for the event.
    assert shadow.ladder_calls == [_EVENT]
    # CROSS-IDENTITY SNAPSHOT (P1b hardening): the shadow was handed the SAME
    # snapshot object production stamped, so both identities' partitions share
    # ONE predicted_at (the paired comparator's `since` predicate can never
    # bisect a partition).
    assert shadow.snapshots == [db.rows[0]["predicted_at"]]
    assert {r["predicted_at"] for r in db.rows} == {shadow.snapshots[0]}
    # Production read the freshest cached partition (never force-computed twice).
    assert model.calls == [_EVENT]


def test_full_ladder_nan_bracket_skipped_rest_recorded_shadow_still_called():
    # Panel fix: float("nan") passes the float() cast, and round(nan*100) would
    # raise OUTSIDE any per-bracket handler — aborting the pass mid-event and
    # splitting the partition across two snapshots. The isfinite guard must skip
    # ONLY the bad bracket: the finite brackets still record (one snapshot) and
    # the shadow call still happens (the pass never aborts).
    db = _FakeLedgerDb()
    partition = dict(_BRACKETS)
    partition["KXBTC-26JUL1410-BNAN"] = float("nan")
    model = _FakeCryptoModel({_EVENT: partition})
    shadow = _FakeShadow()
    lt = _ladder_trader(db, model=model, shadow=shadow, events={_EVENT})

    lt._record_crypto_full_ladders()  # must not raise

    recorded = {r["contract_id"] for r in db.rows}
    assert "KXBTC-26JUL1410-BNAN" not in recorded  # bad bracket skipped
    assert recorded == set(_BRACKETS)  # every finite bracket still recorded
    assert len({r["predicted_at"] for r in db.rows}) == 1  # one snapshot intact
    assert shadow.ladder_calls == [_EVENT]  # pass completed through to the shadow


def test_unknown_price_constants_match_across_identities():
    # Panel fix (drift guard): production and shadow book their record-only rows
    # at the SAME unknown-price placeholder so the two identities' ladders stay
    # shaped identically. A drift here is silent (the RPS scorer reads
    # predicted_prob, not price) — pin it with an equality assertion.
    from sibyl.execution import live_trader as _lt_mod
    from sibyl.execution import shadow_forecaster as _sf_mod

    assert _lt_mod._CRYPTO_LADDER_UNKNOWN_PRICE_CENTS == _sf_mod._UNKNOWN_PRICE_CENTS


def test_full_ladder_cold_event_records_nothing_for_production_but_completes():
    db = _FakeLedgerDb()
    model = _FakeCryptoModel({_EVENT: None})  # cold memo → latest_partition None
    shadow = _FakeShadow()
    lt = _ladder_trader(db, model=model, shadow=shadow, events={_EVENT})

    lt._record_crypto_full_ladders()  # completes without raising

    assert db.rows == []  # no production rows for a cold event
    assert shadow.ladder_calls == [_EVENT]  # shadow still attempted (its own memo)
    assert shadow.snapshots[0] is not None  # …and still handed the cycle snapshot


def test_full_ladder_latest_partition_raise_does_not_propagate():
    db = _FakeLedgerDb()
    model = _FakeCryptoModel({_EVENT: dict(_BRACKETS)}, raises=True)
    shadow = _FakeShadow()
    lt = _ladder_trader(db, model=model, shadow=shadow, events={_EVENT})

    lt._record_crypto_full_ladders()  # fail-soft: MUST NOT raise

    assert db.rows == []  # the partition read blew up → nothing recorded
    assert shadow.ladder_calls == [_EVENT]  # the shadow leg still runs


def test_full_ladder_get_model_raise_is_fail_soft():
    db = _FakeLedgerDb()
    shadow = _FakeShadow()
    lt = _ladder_trader(
        db, shadow=shadow, registry=_FakeRegistry(get_model_raises=True), events={_EVENT}
    )

    lt._record_crypto_full_ladders()

    assert db.rows == []
    assert shadow.ladder_calls == [_EVENT]


def test_full_ladder_no_registry_skips_production_still_shadows():
    db = _FakeLedgerDb()
    shadow = _FakeShadow()
    lt = _ladder_trader(db, shadow=shadow, registry=None, events={_EVENT})

    lt._record_crypto_full_ladders()

    assert db.rows == []  # no way to reach a production model
    assert shadow.ladder_calls == [_EVENT]


def test_full_ladder_shadow_raise_does_not_propagate():
    db = _FakeLedgerDb()
    model = _FakeCryptoModel({_EVENT: dict(_BRACKETS)})
    shadow = _FakeShadow(raises=True)
    lt = _ladder_trader(db, model=model, shadow=shadow, events={_EVENT})

    lt._record_crypto_full_ladders()  # MUST NOT raise

    assert len(db.rows) == len(_BRACKETS)  # production side still recorded
    assert shadow.ladder_calls == [_EVENT]


def test_full_ladder_no_shadow_still_records_production():
    db = _FakeLedgerDb()
    model = _FakeCryptoModel({_EVENT: dict(_BRACKETS)})
    lt = _ladder_trader(db, model=model, shadow=None, events={_EVENT})

    lt._record_crypto_full_ladders()

    assert len(db.rows) == len(_BRACKETS)


def test_full_ladder_no_events_is_noop():
    db = _FakeLedgerDb()
    model = _FakeCryptoModel({_EVENT: dict(_BRACKETS)})
    shadow = _FakeShadow()
    lt = _ladder_trader(db, model=model, shadow=shadow, events=set())

    lt._record_crypto_full_ladders()

    assert db.rows == []
    assert shadow.ladder_calls == []
    assert model.calls == []  # short-circuits BEFORE reaching the model


def test_full_ladder_record_once_per_bracket_across_cycles():
    # Crypto is a _RECORD_ONCE_DOMAINS: the same warm event on the next cycle must
    # not re-write duplicate rows (the pass reuses _record_alpha_prediction's
    # _forecast_seen dedup) — record the full ladder ONCE per contract.
    db = _FakeLedgerDb()
    model = _FakeCryptoModel({_EVENT: dict(_BRACKETS)})
    shadow = _FakeShadow()
    lt = _ladder_trader(db, model=model, shadow=shadow, events={_EVENT})

    lt._record_crypto_full_ladders()
    lt._record_crypto_full_ladders()  # next cycle, same warm partition

    assert len(db.rows) == len(_BRACKETS)  # no duplicates


def test_full_ladder_multiple_events_each_partition_its_own_snapshot():
    db = _FakeLedgerDb()
    event_b = "KXETH-26JUN0508"
    brackets_b = {"KXETH-26JUN0508-B3000": 0.6, "KXETH-26JUN0508-T3000": 0.4}
    model = _FakeCryptoModel({_EVENT: dict(_BRACKETS), event_b: dict(brackets_b)})
    shadow = _FakeShadow()
    lt = _ladder_trader(db, model=model, shadow=shadow, events={_EVENT, event_b})

    lt._record_crypto_full_ladders()

    assert len(db.rows) == len(_BRACKETS) + len(brackets_b)
    assert {_EVENT, event_b} == {r["event_ticker"] for r in db.rows}
    assert sorted(shadow.ladder_calls) == sorted([_EVENT, event_b])


# ── Suppression guard ────────────────────────────────────────────────────────


def _bare_trader() -> LiveTrader:
    lt = LiveTrader.__new__(LiveTrader)
    lt._domain_registry = None
    lt._config = SimpleNamespace(ledger_domain="")
    return lt


def _sig(domain: str, cid: str = "KXBTC-26JUN0508-B62000") -> Signal:
    return Signal(
        contract_id=cid,
        side=Side.YES,
        quantity=1,
        price_cents=50,
        edge_cents=0,
        model_prob=0.5,
        confidence=0.5,
        strategy="s",
        domain=domain,
    )


def test_crypto_records_end_of_cycle_true_only_for_crypto():
    lt = _bare_trader()
    assert lt._crypto_records_end_of_cycle(_sig("crypto")) is True
    for other in ("nfl", "mlb", "nhl", "weather", "economics"):
        assert lt._crypto_records_end_of_cycle(_sig(other, cid="KX-X")) is False


# ── Suppression + tracking half: _handle_market_data ────────────────────────


def _make_md_trader(
    contract_ids: list[str],
    signals: list[Signal],
    *,
    risk_approved: bool = True,
) -> tuple[LiveTrader, dict]:
    """A fully-mocked real LiveTrader (mirrors tests/unit/execution/test_live_trader
    :func:`_make_trader`, trimmed to what _handle_market_data / _poll_cycle need)."""
    config = LiveTraderConfig(mode="paper", contract_ids=contract_ids, poll_interval_seconds=0.01)

    client = AsyncMock(spec=MarketClient)
    client.get_market_data = AsyncMock(side_effect=lambda cid: _md(cid))
    client.get_orderbook = AsyncMock(side_effect=lambda cid: OrderBook(contract_id=cid))
    client.get_positions = AsyncMock(return_value=[])
    client.get_balance_cents = AsyncMock(return_value=100_000)

    strategy = AsyncMock(spec=TradingStrategy)
    strategy.on_market_data = AsyncMock(return_value=signals)
    strategy.on_start = AsyncMock()
    strategy.on_stop = AsyncMock()
    strategy.on_fill = AsyncMock()
    strategy.on_cycle_start = AsyncMock()
    strategy.generate_cycle_signals = AsyncMock(return_value=[])

    risk_manager = MagicMock(spec=RiskManager)
    kill_switch = MagicMock(spec=KillSwitch)
    kill_switch.is_triggered = False
    risk_manager.kill_switch = kill_switch
    risk_manager.record_api_success = MagicMock()
    risk_manager.record_api_error = MagicMock(return_value=None)

    sig = signals[0] if signals else _sig("nfl", cid="KXNFL-KC")
    risk_result = RiskCheckResult(
        approved=risk_approved,
        signal=sig,
        layer="all_passed" if risk_approved else "position_limits",
        reason="" if risk_approved else "blocked",
        original_quantity=sig.quantity,
    )
    risk_manager.check_signal = MagicMock(return_value=risk_result)
    risk_manager.update_equity = MagicMock(return_value=None)
    risk_manager.update_bankroll = MagicMock(return_value=None)

    executor = AsyncMock(spec=TradeExecutor)
    order = MagicMock()
    order.order_id = "ord-1"
    executor.submit_signal = AsyncMock(return_value=order)
    executor.cancel_all = AsyncMock(return_value=0)
    executor.on_fill = None
    executor.queue_full = False
    executor.pending_count = 0
    executor.snapshot_tracked_orders = MagicMock(return_value=[])
    executor.sweep_stale_orders = AsyncMock(return_value=[])
    executor.evict_stale_tracked = MagicMock(return_value=0)

    pnl_tracker = MagicMock(spec=PnLTracker)
    pnl_tracker.total_equity_cents = 100_000
    pnl_tracker.open_position_ids = set()

    trader = LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk_manager,
        executor=executor,
        pnl_tracker=pnl_tracker,
    )
    # Per-cycle state normally set at the top of _poll_cycle; seed it so a direct
    # _handle_market_data() call (which appends to _cycle_signals) works standalone.
    trader._cycle_signals = []
    mocks = {"client": client, "strategy": strategy, "executor": executor}
    return trader, mocks


def _md(contract_id: str) -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=50,
        yes_bid_cents=49,
        yes_ask_cents=51,
        volume_24h=100,
        open_interest=10,
    )


def _crypto_signal(cid: str = "KXBTC-26JUN0508-B62000") -> Signal:
    return Signal(
        contract_id=cid,
        side=Side.YES,
        quantity=1,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.6,
        strategy="directional",
        domain="crypto",
        metadata={"forecast_prob": 0.55},
    )


async def test_handle_market_data_suppresses_crypto_midloop_and_tracks_event():
    cid = "KXBTC-26JUN0508-B62000"
    trader, _ = _make_md_trader([cid], [_crypto_signal(cid)])
    trader._domain_registry = _FakeRegistry(_FakeCryptoModel({_EVENT: dict(_BRACKETS)}))
    # Spy: the mid-loop recorder must NEVER fire for a crypto signal (single-writer).
    trader._record_alpha_prediction = MagicMock()

    await trader._handle_market_data(cid, _md(cid), OrderBook(contract_id=cid), positions=[])

    trader._record_alpha_prediction.assert_not_called()
    assert trader._crypto_events_scored == {_EVENT}  # event tracked for the pass


async def test_handle_market_data_nfl_still_records_midloop():
    cid = "KXNFLGAME-26SEP08KCBAL-KC"
    nfl_sig = Signal(
        contract_id=cid,
        side=Side.YES,
        quantity=1,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.6,
        strategy="directional",
        domain="nfl",
    )
    trader, _ = _make_md_trader([cid], [nfl_sig])
    trader._record_alpha_prediction = MagicMock()

    await trader._handle_market_data(cid, _md(cid), OrderBook(contract_id=cid), positions=[])

    # Non-crypto is UNCHANGED — nfl still records mid-loop (post-approval site).
    trader._record_alpha_prediction.assert_called()
    assert trader._crypto_events_scored == set()  # nfl is not a scalar-bracket event


async def test_poll_cycle_resets_crypto_events_and_swallows_pass_error():
    # The end-of-cycle pass is wrapped fail-soft in _poll_cycle: a raising pass must
    # never propagate out of / stall the production cycle. Also proves the per-cycle
    # reset of _crypto_events_scored.
    trader, _ = _make_md_trader(["KXNFL-KC"], [])
    trader._crypto_events_scored = {"STALE-FROM-LAST-CYCLE"}
    boom = MagicMock(side_effect=RuntimeError("boom: full-ladder pass"))
    trader._record_crypto_full_ladders = boom

    await trader._poll_cycle()  # MUST NOT raise

    boom.assert_called_once()
    # reset at cycle top wiped last cycle's set (a real pass would repopulate it).
    assert trader._crypto_events_scored == set()


# ── deferred panel items: fail loudly at boot, quietly thereafter ────────────
#
# The per-event handler around `record_event_ladder` catches everything, so a
# STRUCTURAL break (a signature mismatch) is not an error there — it is a total,
# silent shadow outage that empties one half of the ADR-023 paired comparison while
# every other indicator looks healthy. Two complementary fixes:
#   * boot-time contract check  -> the break is announced ONCE, before data is lost
#   * rate-limited warning      -> a permanent break stays visible without emitting
#                                  ~1,400 identical tracebacks an hour


class _ShadowMissingQuotes:
    """A collaborator on the OLD signature — the exact break that happened."""

    def record_event_ladder(self, event_ticker, snapshot=None):  # no `quotes`
        return 0


class _ShadowKwargs:
    """Accepts `quotes` but may silently ignore it — the quieter failure."""

    def record_event_ladder(self, event_ticker, **kwargs):
        return 0


class _ShadowNoLadder:
    pass


def _trader_for_contract_check():
    lt = LiveTrader.__new__(LiveTrader)
    lt._strategy = object()  # no set_shadow_forecaster hook; irrelevant here
    return lt


def test_boot_check_flags_a_collaborator_missing_the_quotes_kwarg(caplog):
    lt = _trader_for_contract_check()
    with caplog.at_level(logging.ERROR):
        lt.set_shadow_forecaster(_ShadowMissingQuotes())
    assert any("does not accept 'quotes'" in r.getMessage() for r in caplog.records), (
        "a signature break must be announced at BOOT, not once per event forever"
    )


def test_boot_check_flags_a_kwargs_collaborator_as_possibly_ignoring_the_pin(caplog):
    lt = _trader_for_contract_check()
    with caplog.at_level(logging.WARNING):
        lt.set_shadow_forecaster(_ShadowKwargs())
    assert any("**kwargs" in r.getMessage() for r in caplog.records)


def test_boot_check_flags_a_collaborator_with_no_ladder_method(caplog):
    lt = _trader_for_contract_check()
    with caplog.at_level(logging.ERROR):
        lt.set_shadow_forecaster(_ShadowNoLadder())
    assert any("no record_event_ladder" in r.getMessage() for r in caplog.records)


def test_boot_check_is_silent_on_a_correct_collaborator(caplog):
    lt = _trader_for_contract_check()
    with caplog.at_level(logging.WARNING):
        lt.set_shadow_forecaster(_FakeShadow())
    assert not [r for r in caplog.records if "record_event_ladder" in r.getMessage()]


def test_boot_check_never_raises_and_never_blocks_the_book():
    """A diagnostic must not be able to take down a book that would otherwise trade."""
    lt = _trader_for_contract_check()
    lt.set_shadow_forecaster(_ShadowNoLadder())  # must not raise
    assert lt._shadow_forecaster is not None  # and must still attach


def test_repeated_ladder_failures_are_rate_limited(caplog):
    """First failure loud; the flood after it collapsed to a counted summary."""
    db = _FakeLedgerDb()
    model = _FakeCryptoModel({_EVENT: dict(_BRACKETS)})
    lt = _ladder_trader(db, model=model, shadow=_FakeShadow(raises=True), events={_EVENT})

    with caplog.at_level(logging.WARNING):
        for _ in range(25):
            lt._record_crypto_full_ladders()  # MUST NOT raise, ever

    hits = [r for r in caplog.records if "shadow record_event_ladder raised" in r.getMessage()]
    assert len(hits) == 1, f"expected one line inside the interval, got {len(hits)}"
    assert lt._shadow_ladder_failures == 25, "every failure must still be COUNTED"


def test_the_rate_limit_reports_the_suppressed_count(caplog):
    db = _FakeLedgerDb()
    model = _FakeCryptoModel({_EVENT: dict(_BRACKETS)})
    lt = _ladder_trader(db, model=model, shadow=_FakeShadow(raises=True), events={_EVENT})

    with caplog.at_level(logging.WARNING):
        lt._record_crypto_full_ladders()
        for _ in range(9):
            lt._record_crypto_full_ladders()
        # Expire the gate rather than sleeping through it.
        lt._shadow_fail_last_log_s -= _SHADOW_FAIL_LOG_INTERVAL_S + 1
        lt._record_crypto_full_ladders()

    hits = [r for r in caplog.records if "shadow record_event_ladder raised" in r.getMessage()]
    assert len(hits) == 2
    assert hits[1].args[-1] == 10, "the second line must name the 10 suppressed failures"


def test_the_failure_counters_survive_an_object_built_without_init():
    """They are read inside a fail-soft `except`; an AttributeError there would turn
    a caught error into an escaping one. Class-level defaults make that impossible."""
    lt = LiveTrader.__new__(LiveTrader)
    assert lt._shadow_ladder_failures == 0
    assert lt._shadow_fail_logged_at == 0


# ── approvals are COUNTED on the forecast row, never inserted as new rows ─────


def _approval_sig(cid: str, domain: str) -> Signal:
    return Signal(
        contract_id=cid,
        side=Side.YES,
        quantity=1,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.6,
        strategy="directional",
        domain=domain,
    )


async def _approve(cid: str, domain: str, *, touched: int, raises: bool = False):
    """Drive the real production path and report (increment_calls, create_calls)."""
    trader, _ = _make_md_trader([cid], [_approval_sig(cid, domain)])
    trader._record_alpha_prediction = MagicMock()
    trader._alpha_model_identity = MagicMock(return_value=("m", 0, None))

    ledger = MagicMock()
    ledger.record_approval = MagicMock(
        side_effect=RuntimeError("db down") if raises else MagicMock(return_value=touched)
    )
    if not raises:
        ledger.record_approval.return_value = touched
    with patch("sibyl.learning.alpha_event_ledger.AlphaEventLedger", return_value=ledger):
        await trader._handle_market_data(cid, _md(cid), OrderBook(contract_id=cid), positions=[])
    return ledger.record_approval, trader._record_alpha_prediction


class TestApprovalsCountRatherThanInsert:
    """Crypto traded six weeks recording zero decisions: 40 approvals and 12 fills
    on its final day, zero rows. Inserting a row per approval is unbounded (a
    mispricing outliving its order TTL re-approves every cycle) and would join a
    crypto event's partition as an extra leg, so the ladder would stop telescoping
    to Sigma-p ~= 1 and RPS would score a corrupted partition.
    """

    async def test_crypto_increments_and_does_NOT_create(self):
        """The ladder already wrote this bracket's forecast."""
        increment, create = await _approve("KXBTCD-26SEP01-B100", "crypto", touched=1)
        increment.assert_called_once()
        create.assert_not_called()

    async def test_weather_increments_and_adds_no_SECOND_write(self):
        """Weather's pre-gate write recorded the forecast; before this its
        post-approval write was silently deduped by `_forecast_seen`, so weather
        had never recorded a decision either.

        Asserted as a call COUNT, not `assert_not_called`: weather legitimately
        takes the pre-gate path in the same `_handle_market_data` pass, so exactly
        one create is expected and the approval must not add another.
        """
        increment, create = await _approve("KXHIGHNY-26SEP01-B84", "weather", touched=1)
        increment.assert_called_once()
        assert create.call_count == 1, "the pre-gate write, and no second row"

    async def test_nfl_with_no_forecast_row_still_CREATES(self):
        """nfl/mlb/nhl/economics have no pre-gate writer — this write IS their
        forecast row and always has been. Swapping straight to an increment would
        have recorded nothing at all for them."""
        increment, create = await _approve("KXNFLGAME-26SEP08KCBAL-KC", "nfl", touched=0)
        create.assert_called_once()
        # ONCE, and AFTER the create. The count is what stamps approval_count on a
        # row born at 0, so a gate reading `WHERE approval_count > 0` still sees a
        # sports decision approved exactly once. It used to run twice — a failed
        # probe before the create, then the real one after — and that first probe
        # is what made `unmatched_approvals` report every sports contract as a
        # censored decision. See TestTheCensoredCounterMeansWhatItSays.
        assert increment.call_count == 1

    async def test_nfl_RE_approval_counts_exactly_once(self):
        """The path a mispricing outliving its order TTL takes ~100 times a day per
        contract. Every one of those approvals must be a single counter bump.

        This asserts the COUNT only. The row-level half of boundedness — that the
        second approval adds no second row — is not observable while the forecast
        writer is a mock, so it is proven against a stateful ledger double in
        `TestTheCensoredCounterMeansWhatItSays::test_a_re_approval_adds_no_second_row`.
        The writer IS invoked here, and must be: it is record-once per contract
        (`_RECORD_ONCE_DOMAINS`) over an ON CONFLICT DO NOTHING insert, so calling
        it on a contract that already has a row is by construction a no-op.
        """
        increment, create = await _approve("KXNFLGAME-26SEP08KCBAL-KC", "nfl", touched=1)
        increment.assert_called_once()
        assert create.call_count == 1, "the record-once writer, which cannot duplicate"

    async def test_a_failed_count_still_creates_for_nfl(self):
        """A count that raises must not cost nfl its forecast row — the hazard
        the pre-existing test_handle_market_data_nfl_still_records_midloop pins.

        Under create-before-count this is structural rather than a matter of where
        the `try` starts: the row is already written before anything can throw.
        """
        _, create = await _approve("KXNFLGAME-26SEP08KCBAL-KC", "nfl", touched=0, raises=True)
        create.assert_called_once()

    async def test_a_failed_increment_does_NOT_create_for_crypto(self):
        """Losing one decision is bad; corrupting the forecast series is worse.

        A created crypto row joins the event's partition as an extra leg with a
        different predicted_prob. Domains WITH a forecast writer must not have one
        synthesised here — a missing row means that writer failed, and papering
        over it hides the real fault.
        """
        _, create = await _approve("KXBTCD-26SEP01-B100", "crypto", touched=0, raises=True)
        create.assert_not_called()

    async def test_an_unmatched_crypto_approval_is_LOUD(self, caplog):
        """The previous version of this test pinned the SILENCE as contract.

        Not creating a row is right — a synthesised crypto row corrupts the
        partition. Saying nothing about it is not: the ladder writes at END of
        cycle while approvals fire DURING it, so a contract's first tracked cycle
        has no row to count against, and new listings are exactly where
        mispricings cluster. A silent skip there is the same shape as the 48-day
        silence this repair exists to end.
        """
        with caplog.at_level("WARNING"):
            _, create = await _approve("KXBTCD-26SEP01-B100", "crypto", touched=0)
        create.assert_not_called()
        assert any("alpha_approval_unmatched" in r.message for r in caplog.records), (
            "an approval that recorded nothing must be greppable, not invisible"
        )


# ── the censored counter has to mean the same thing in every domain ───────────

_MODEL = "nfl_lf4_20260711"


class _ForecastRowDb:
    """A DB double for the REAL ``AlphaEventLedger``, stateful in the one dimension
    the create/count ordering lives in: whether the forecast row exists YET.

    ``record_approval``'s ``UPDATE ... RETURNING`` matches only rows that exist, so
    it answers 0 before the forecast row is written and 1 after — which is the
    whole of what the ordering can change. Nothing else is modelled: this cannot
    prove the SQL, and does not try to (that is the Postgres integration test's
    job). What it CAN do is let the real counter be computed by the real code from
    a real answer, so the test observes ``unmatched_approvals`` rather than
    staging it — a test that set the counter directly could not tell the two
    orderings apart at all.

    ``rows`` is a set because the production insert is ON CONFLICT DO NOTHING on
    the natural key and the writer is record-once per contract, so "write the
    forecast row twice" genuinely yields one row.
    """

    def __init__(self) -> None:
        self.rows: set[str] = set()
        self.counted: list[str] = []  # every record_approval query, in order
        self.matched: list[str] = []  # ...and the ones that found a row

    def execute_returning(self, sql: str, params: tuple) -> tuple:
        contract_id = str(params[0])
        self.counted.append(contract_id)
        if contract_id not in self.rows:
            return (0,)
        self.matched.append(contract_id)
        return (1,)


async def _approve_for_real(cid: str, domain: str, *, approvals: int = 1):
    """Drive the real path with a REAL ledger over :class:`_ForecastRowDb`."""
    trader, _ = _make_md_trader([cid], [_approval_sig(cid, domain)])
    trader._alpha_model_identity = MagicMock(return_value=(_MODEL, 0, None))

    db = _ForecastRowDb()
    ledger = AlphaEventLedger(db=db)
    # The forecast writer, modelled by its ONE observable effect: afterwards the
    # row exists. Idempotent, exactly as the real one is.
    trader._record_alpha_prediction = MagicMock(
        side_effect=lambda s: db.rows.add(str(s.contract_id))
    )
    with patch("sibyl.learning.alpha_event_ledger.AlphaEventLedger", return_value=ledger):
        for _ in range(approvals):
            await trader._handle_market_data(
                cid, _md(cid), OrderBook(contract_id=cid), positions=[]
            )
    return ledger, db


class TestTheCensoredCounterMeansWhatItSays:
    """``unmatched_approvals`` counts approvals whose decision was NOT recorded.
    ``_ledger_health`` publishes it as the evidence that an acted cohort is
    CENSORED rather than merely small, so a false positive there does not just add
    noise — it argues that a working book's measurement is untrustworthy.

    Counting before creating made it a false positive on every domain that has no
    forecast writer. nfl/mlb/nhl/economics write their forecast at this very call
    site, so the first approval of every sports contract probed an absent row,
    bumped the counter, then created the row and counted the approval anyway. The
    decision WAS recorded. One per contract is one per contract that ever traded,
    which saturates the signal precisely where it is supposed to discriminate.
    """

    async def test_a_first_sports_approval_is_not_reported_as_censored(self):
        ledger, db = await _approve_for_real("KXNFLGAME-26SEP08KCBAL-KC", "nfl")

        assert ledger.unmatched_approvals == 0, (
            "the decision was recorded — creating the row and then counting on it "
            "is not a censored approval"
        )
        assert ledger.unmatched_approvals_by_model == {}
        # ...and it is not zero because nothing was counted: the approval really
        # did land on a row, in exactly one query.
        assert db.matched == ["KXNFLGAME-26SEP08KCBAL-KC"]
        assert db.counted == ["KXNFLGAME-26SEP08KCBAL-KC"]

    async def test_a_re_approval_adds_no_second_row(self):
        """Boundedness, at the level where rows are observable: two approvals of
        one contract are two counts against ONE row."""
        ledger, db = await _approve_for_real("KXNFLGAME-26SEP08KCBAL-KC", "nfl", approvals=2)

        assert db.rows == {"KXNFLGAME-26SEP08KCBAL-KC"}
        assert len(db.matched) == 2
        assert ledger.unmatched_approvals == 0

    async def test_a_genuinely_unmatched_crypto_approval_IS_still_censored(self):
        """The counter must stay armed. Crypto's ladder writes at END of cycle
        while approvals fire DURING it, so a contract's first tracked cycle really
        does have no row to count against — and new listings are where mispricings
        cluster, which makes that loss biased rather than random.

        Without this, "make the counter always report zero" would pass the test
        above, and the fix would have deleted the signal instead of correcting it.
        """
        ledger, db = await _approve_for_real("KXBTCD-26SEP01-B100", "crypto")

        assert ledger.unmatched_approvals == 1
        assert ledger.unmatched_approvals_by_model == {(_MODEL, 0): 1}
        assert db.rows == set(), "a synthesised crypto row would corrupt the partition"
