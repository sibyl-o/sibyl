"""A position settled on the venue's verdict records WHERE its outcome came from (#2349).

The weather settler returns ``(cid, outcome, scalar, settle_reason)``, and since #2313
the reason is the venue's (``venue_determination`` / ``venue_determined_unfinalized``).
``_settle_expired`` read only the first three elements and ``SettlementEvent`` had no
field for the fourth, so the ledger row a position settles was written with
``settle_reason`` NULL. The agreement check then compared that row as if our settler
had DERIVED it: an AGREE the venue gave itself.

Driven for real: the REAL weather settler (only its verdict read and NWS are stood in
for), the REAL ``_settle_expired`` on a REAL ``PnLTracker``, the REAL ``SettlementBus``
and the REAL ``AlphaEventLedger``, whose settle UPDATE is recorded on a db double.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import sibyl.cli.factory as factory_mod
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.strategy import TradingStrategy

# A real stranded contract (gmk, 2026-09-25); DEN's 09-23 day closed at 06:00Z on 09-24.
HELD = "KXHIGHDEN-26SEP23-B80.5"
NOW = datetime(2026, 9, 24, 14, 0, tzinfo=UTC)
REPO = Path(__file__).resolve().parents[3]


class _VerdictDb:
    """Answers the settler's venue-verdict read (and only that): the venue said NO."""

    def __init__(self, *, determined_since: datetime | None = None) -> None:
        self._determined_since = determined_since

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        import sibyl.reality.determination_store as store_mod

        assert query is store_mod._VERDICTS_FOR_TICKERS, query
        if HELD not in (params[1] or []):
            return []
        determined = self._determined_since is not None
        return [
            {
                "ticker": HELD,
                "final_verdicts": None if determined else ["no"],
                "determined_verdicts": ["no"] if determined else None,
                "first_unfinalized_at": self._determined_since,
            }
        ]


class _LedgerDb:
    """Records every settle UPDATE the REAL ledger issues; the prediction_id match hits."""

    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    def execute_returning(self, query: str, params: tuple[Any, ...]) -> Any:
        # A column's placeholder may sit inside a COALESCE (#2353): the recorded value is
        # the PARAM, i.e. what this settle asks to write.
        columns = re.findall(r"(\w+)=(?:COALESCE\()?%s", query.split(" WHERE ")[0])
        assert len(columns) == query.split(" WHERE ")[0].count("%s"), query
        values = dict(zip(columns, params, strict=False))
        values["_where_prediction_id"] = "WHERE prediction_id=%s" in query
        self.updates.append(values)
        return {"prediction_id": params[-1]} if values["_where_prediction_id"] else None


@pytest.fixture
def nws(monkeypatch):
    from sibyl.domains.weather.data.nws_fetcher import NWSFetcher, ObservationData

    async def _observation(self: Any, city: str, target_date: str) -> Any:
        return ObservationData(
            city=city,
            target_date=target_date,
            observed_high_f=79.0,
            observed_low_f=55.0,
            precipitation_in=None,
            snowfall_in=None,
        )

    async def _close(self: Any) -> None:
        return None

    monkeypatch.setattr(NWSFetcher, "fetch_observation", _observation, raising=True)
    monkeypatch.setattr(NWSFetcher, "close", _close, raising=True)


def _settle(settler: Any, tmp_path: Path, monkeypatch) -> _LedgerDb:
    """One ``_settle_expired`` pass over gmk's position (BUY YES 36 @9c); returns the ledger db."""
    monkeypatch.chdir(tmp_path)  # the settle path appends to relative log paths
    risk_manager = MagicMock(spec=RiskManager)
    risk_manager.kill_switch = MagicMock(spec=KillSwitch)
    tracker = PnLTracker(initial_equity_cents=100_000_000)
    tracker.record_fill(HELD, Side.YES, 9, 36)
    trader = LiveTrader(
        config=LiveTraderConfig(mode="paper", contract_ids=[HELD], poll_interval_seconds=0.01),
        client=type("PaperMarketClient", (), {})(),
        strategy=AsyncMock(spec=TradingStrategy),
        risk_manager=risk_manager,
        executor=AsyncMock(spec=TradeExecutor),
        pnl_tracker=tracker,
    )
    ledger_db = _LedgerDb()
    bus = SettlementBus()
    bus.subscribe(AlphaEventLedger(db=ledger_db))  # type: ignore[arg-type]
    trader._settlement_bus = bus
    trader._contract_settler = settler
    trader._signal_registry[HELD] = {
        "domain": "weather",
        "side": "yes",
        "model_prob": 0.6,
        "price_cents": 9,
        "metadata": {"prediction_id": "p-held", "model_id": "weather_v2", "model_version": 2},
    }
    trader._settle_expired()
    assert tracker.open_position_ids == set(), "the position did not settle"
    return ledger_db


def _the_one_update(ledger_db: _LedgerDb) -> dict[str, Any]:
    # ONE row per position settle: the open row its prediction_id names.
    assert len(ledger_db.updates) == 1, ledger_db.updates
    update = ledger_db.updates[0]
    assert update["_where_prediction_id"]
    return update


def test_a_venue_settled_position_stamps_venue_determination(nws, tmp_path, monkeypatch):
    """RED on main: the row was written with settle_reason NULL."""
    settler = factory_mod._make_weather_settler(_VerdictDb(), now_fn=lambda: NOW)
    update = _the_one_update(_settle(settler, tmp_path, monkeypatch))
    assert update["outcome"] is False  # the venue's NO
    assert update["settle_reason"] == "venue_determination"


def test_a_position_settled_on_an_unfinalized_verdict_says_so(nws, tmp_path, monkeypatch):
    """RED on main. A DETERMINED verdict the venue had not finalized within 24h settles
    with the fallback's own reason, which the agreement check also counts as inherited."""
    settler = factory_mod._make_weather_settler(
        _VerdictDb(determined_since=NOW - timedelta(hours=25)), now_fn=lambda: NOW
    )
    update = _the_one_update(_settle(settler, tmp_path, monkeypatch))
    assert update["settle_reason"] == "venue_determined_unfinalized"


@pytest.mark.parametrize(
    "result",
    [(HELD, False, 79.0), (HELD, False)],
    ids=["3-tuple", "2-tuple"],
)
def test_control_a_settler_that_names_no_reason_still_writes_null(result, tmp_path, monkeypatch):
    """CONTROL (passes on main): every other domain's settler returns 2- or 3-tuples, and
    its position rows keep settle_reason NULL, byte-unchanged."""
    update = _the_one_update(_settle(lambda ids: [result], tmp_path, monkeypatch))
    assert update["settle_reason"] is None


def test_a_4_tuple_whose_reason_is_none_writes_null_not_the_string_none(tmp_path, monkeypatch):
    """r1 (M1): a settler that returns a 4-tuple with no reason means "no reason"; a blind
    str() would stamp the row with the literal string 'None'."""
    update = _the_one_update(
        _settle(lambda ids: [(HELD, False, 79.0, None)], tmp_path, monkeypatch)
    )
    assert update["settle_reason"] is None


def test_a_venue_stamped_traded_row_is_still_a_fee_paying_executed_row():
    """r1 (M4, reachable). After this change every venue-settled TRADED weather row carries
    `venue_determination`. A reason in FORECAST_SETTLE_REASONS means "never traded, no
    fee": adding a venue reason there would stop its fee being derived AND drop it from
    measurement_health's executed/costed cohort, silently."""
    from sibyl.learning.alpha_event_ledger import FORECAST_SETTLE_REASONS
    from sibyl.monitoring import measurement_health
    from sibyl.reality.determination_store import INHERITED_SETTLE_REASONS

    assert FORECAST_SETTLE_REASONS.isdisjoint(INHERITED_SETTLE_REASONS)
    for reason in INHERITED_SETTLE_REASONS:
        assert f"'{reason}'" not in measurement_health._COST_ACCOUNTING_SELECT, reason
    event = SettlementEvent(
        contract_id=HELD,
        predicted_prob=0.6,
        outcome=False,
        realized_pnl_cents=-324,
        side="yes",
        domain="weather",
        settled_at=NOW,
        entry_price_cents=9,
        quantity=36,
        settle_reason="venue_determination",
    )
    fee = AlphaEventLedger(db=_LedgerDb())._derive_cost_cents(  # type: ignore[arg-type]
        event, quantity=36, settle_reason="venue_determination"
    )
    assert fee is not None and fee > 0


def _agreement_mod() -> Any:
    name = "check_determination_agreement"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, REPO / "scripts" / "check_determination_agreement.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_the_row_it_writes_is_judged_as_a_copy_not_counted_as_an_agreement(
    nws, tmp_path, monkeypatch
):
    """The point of the reason. RED on main: the NULL row was classified AGREE, the venue
    agreeing with itself. Now it is INHERITED, judged on its copy."""
    settler = factory_mod._make_weather_settler(_VerdictDb(), now_fn=lambda: NOW)
    update = _the_one_update(_settle(settler, tmp_path, monkeypatch))
    row = {
        "prediction_id": "p-held",
        "contract_id": HELD,
        "model_id": "weather_v2",
        "model_version": 2,
        "outcome": update["outcome"],
        "settled_at": update["settled_at"],
        "settle_reason": update["settle_reason"],
        "quarantined": False,
        "quarantine_reason": None,
    }
    capture = {
        "determination_id": "d-1",
        "requested_ticker": HELD,
        "venue_ticker": HELD,
        "venue_result": "no",
        "venue_status": "finalized",
        "attachment": "confirmed",
        "fetched_at": NOW - timedelta(hours=1),
        "http_status": 200,
        "fetch_error": None,
    }
    report = _agreement_mod().evaluate_agreement(
        [row], [capture], domain="weather", now=update["settled_at"] + timedelta(hours=1)
    )
    assert report.inherited_rows == 1
    assert report.agreements == 0


def test_the_reason_survives_the_cross_process_bus():
    """PgEventBus serializes field by field (the strike_type trap): a field it does not
    round-trip is silently dropped for every subscriber in another process. RED on main."""
    from sibyl.learning.pg_event_bus import _deserialize_settlement, _serialize_settlement

    event = SettlementEvent(
        contract_id=HELD,
        predicted_prob=0.6,
        outcome=False,
        realized_pnl_cents=-324,
        side="yes",
        domain="weather",
        settled_at=NOW,
        settle_reason="venue_determination",
    )
    payload = _serialize_settlement(event)
    assert payload["settle_reason"] == "venue_determination"
    assert _deserialize_settlement(payload).settle_reason == "venue_determination"
    # A reason-less event stays compact, and a legacy payload still decodes.
    bare = _serialize_settlement(SettlementEvent(**{**event.__dict__, "settle_reason": None}))
    assert "settle_reason" not in bare
    assert _deserialize_settlement(bare).settle_reason is None
    # r1 (M3): an EMPTY reason is a value, not an absence: it round-trips as itself.
    empty = _serialize_settlement(SettlementEvent(**{**event.__dict__, "settle_reason": ""}))
    assert empty["settle_reason"] == ""
    assert _deserialize_settlement(empty).settle_reason == ""
