"""Every alpha_event_ledger row says WHICH EVENT its ``predicted_prob`` is a probability OF.

Measured 2026-09-24 (``docs/process/2026-09-24-prob-convention/MEASUREMENT_TABLE.md``):

- The ledger records ``metadata['forecast_prob']`` when stamped, else ``signal.model_prob``.
  Nothing on the row says which branch ran.
- Nothing says whether the stamped value is P(YES) of THIS contract at all:
  - economics stamps ``forecast_prob`` on CPI rows that are P(YoY > T) written against
    month-over-month contracts;
  - MLB prices away-team tickers with P(home wins) (#2315).
- So the PRESENCE of ``forecast_prob`` cannot be the label.

The contract pinned here (PR-1: labels only, no recorded value changes anywhere):

- ``prob_convention = 'p_yes'`` only when the producer DECLARED it, the declaration carries
  a basis, and ``forecast_prob`` (the value actually recorded) is present.
- Everything else lands ``'unknown'``: undeclared, unrecognised or unbacked. Scoring
  consumers refuse ``'unknown'`` (PR-3).
- The label never changes the recorded ``predicted_prob``.

Literal strings, not imported constants, so these tests run (and fail by ASSERTION) on a
tree that predates the label.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.learning import alpha_event_ledger as ael
from sibyl.learning.alpha_event_ledger import AlphaEventLedger, mint_signal_provenance
from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel, Position, Side
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy
from sibyl.trading.signal import Signal

pytestmark = pytest.mark.anyio

WX = "KXHIGHNY-26AUG27-B80.5"
CPI = "KXCPI-26AUG-T0.2"
WEATHER_ATTESTATION = "weather.partition_cell_mass"


class _Db:
    """Captures each INSERT as a row dict keyed by the column list the ledger sent."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        if query.lstrip().startswith("INSERT INTO alpha_event_ledger"):
            m = re.search(r"alpha_event_ledger\s*\((.*?)\)\s*VALUES", query, re.DOTALL)
            assert m, query
            cols = [c.strip() for c in m.group(1).split(",")]
            self.rows.append(dict(zip(cols, params or (), strict=True)))

    def execute_returning(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        return None

    def fetch_all_dicts(self, query: str, params: tuple[Any, ...] | None = None) -> list:
        return []


def _signal(
    *,
    side: Side = Side.NO,
    model_prob: float = 0.70,
    metadata: dict[str, Any] | None = None,
    contract_id: str = CPI,
    domain: str = "economics",
) -> Signal:
    sig = Signal(
        contract_id=contract_id,
        side=side,
        quantity=1,
        price_cents=40,
        edge_cents=5,
        model_prob=model_prob,
        confidence=0.7,
        strategy="directional",
        domain=domain,
        metadata=dict(metadata or {}),
    )
    mint_signal_provenance(sig, model_id="m", model_version=1, model_dir=None, regime_id="1")
    return sig


def _row(sig: Signal) -> dict[str, Any]:
    db = _Db()
    assert AlphaEventLedger(db=db).record_prediction(sig) is not None
    assert len(db.rows) == 1
    return db.rows[0]


def _declared(convention: str, basis: Any = "writer:test", **extra: Any) -> dict[str, Any]:
    return {"prob_convention": convention, "prob_convention_basis": basis, **extra}


def _refusals() -> int | None:
    return getattr(ael, "PROB_CONVENTION_REFUSALS", None)


# ── The writer: a label is a DECLARATION, never an inference ───────────────────────────


def test_forecast_prob_alone_is_not_a_declaration():
    """The measured failure. A NO-side economics entry stamps a pre-flip forecast_prob that
    is P(YES) of a DIFFERENT event (CPI YoY vs a MoM contract). If the ledger inferred
    'p_yes' from the stamp, this row would be scored."""
    row = _row(_signal(metadata={"forecast_prob": 0.30}))
    assert row.get("prob_convention") == "unknown", row
    assert row.get("prob_convention_basis") is None, row
    assert row["predicted_prob"] == pytest.approx(0.30)  # the value is untouched


def test_an_empty_signal_is_unknown():
    row = _row(_signal(side=Side.YES, model_prob=0.62))
    assert row.get("prob_convention") == "unknown", row
    assert row.get("prob_convention_basis") is None, row


def test_a_declared_p_yes_lands_with_its_basis():
    meta = _declared("p_yes", "writer:directional/x", forecast_prob=0.30)
    row = _row(_signal(metadata=meta))
    assert row.get("prob_convention") == "p_yes", row
    assert row.get("prob_convention_basis") == "writer:directional/x", row
    assert row["predicted_prob"] == pytest.approx(0.30)


def test_p_yes_is_refused_without_the_forecast_prob_it_describes(monkeypatch):
    """A p_yes label describes forecast_prob. Without it the ledger falls back to
    model_prob, the SIDE-RELATIVE bet confidence, and the label would be a lie about it."""
    monkeypatch.setattr(ael, "PROB_CONVENTION_REFUSALS", 0, raising=False)
    row = _row(_signal(metadata=_declared("p_yes")))
    assert row.get("prob_convention") == "unknown", row
    assert row.get("prob_convention_basis") is None, row
    assert row["predicted_prob"] == pytest.approx(0.70)
    assert _refusals() == 1


@pytest.mark.parametrize("basis", [None, "", "   ", 5, b"writer:x"])
def test_a_declaration_without_a_usable_basis_is_unknown(monkeypatch, basis):
    """No non-default label exists without provenance: the DB CHECK would refuse the
    INSERT (and lose the row). The writer downgrades instead, loudly."""
    monkeypatch.setattr(ael, "PROB_CONVENTION_REFUSALS", 0, raising=False)
    row = _row(_signal(metadata=_declared("p_yes", basis, forecast_prob=0.3)))
    assert row.get("prob_convention") == "unknown", row
    assert row.get("prob_convention_basis") is None, row
    assert _refusals() == 1


@pytest.mark.parametrize("value", ["P_YES", "p_side", "yes", "", "  p_yes", True, 1, 0.5])
def test_an_unrecognised_declaration_is_unknown(monkeypatch, value):
    monkeypatch.setattr(ael, "PROB_CONVENTION_REFUSALS", 0, raising=False)
    row = _row(_signal(metadata=_declared(value, forecast_prob=0.3)))
    assert row.get("prob_convention") == "unknown", row
    assert row.get("prob_convention_basis") is None, row
    assert _refusals() == 1


def test_an_explicit_unknown_is_not_a_refusal(monkeypatch):
    monkeypatch.setattr(ael, "PROB_CONVENTION_REFUSALS", 0, raising=False)
    row = _row(_signal(metadata=_declared("unknown", forecast_prob=0.3)))
    assert row.get("prob_convention") == "unknown", row
    assert row.get("prob_convention_basis") is None, row
    assert _refusals() == 0


def test_undeclared_is_not_a_refusal(monkeypatch):
    """The fail-closed default is the NORMAL case for an undeclared producer. Counting it
    as a refusal would drown the signal the counter exists to carry."""
    monkeypatch.setattr(ael, "PROB_CONVENTION_REFUSALS", 0, raising=False)
    _row(_signal(metadata={"forecast_prob": 0.3}))
    assert _refusals() == 0


@pytest.mark.parametrize("convention", ["not_probability", "not_p_yes"])
def test_the_other_proven_labels_need_no_forecast_prob(convention):
    row = _row(_signal(side=Side.YES, model_prob=float("nan"), metadata=_declared(convention)))
    assert row.get("prob_convention") == convention, row
    assert row.get("prob_convention_basis") == "writer:test", row


@pytest.mark.parametrize(
    "meta",
    [
        {},
        {"forecast_prob": 0.3},
        _declared("p_yes", forecast_prob=0.3),
        _declared("p_yes"),
        _declared("p_yes", None, forecast_prob=0.3),
        _declared("bogus", forecast_prob=0.3),
        _declared("not_probability"),
    ],
)
def test_labelling_never_changes_the_recorded_value(meta):
    """PR-1 is LABELS ONLY. The value is today's rule: forecast_prob if stamped, else
    model_prob, whatever the label says."""
    row = _row(_signal(metadata=meta))
    expected = meta.get("forecast_prob", 0.70)
    assert row["predicted_prob"] == pytest.approx(expected)


def test_the_insert_names_both_columns():
    cols = AlphaEventLedger._INSERT_COLUMNS
    assert "prob_convention" in cols
    assert "prob_convention_basis" in cols


# ── The directional producer: it declares only what the MODEL attests ─────────────────


def _registry(out: dict[str, Any], *, domain: str = "weather", contract_id: str = WX) -> Any:
    reg = MagicMock()
    reg.parse_contract.return_value = ContractMetadata(
        domain=domain, contract_type="daily_high", raw_id=contract_id, extra={}
    )
    model = MagicMock()
    model.predict_full.return_value = out
    reg.get_model_for_contract.return_value = model
    reg.get_plugin.return_value = MagicMock(get_prediction_context=MagicMock(return_value={}))
    return reg


def _strategy(reg: Any, **overrides: Any) -> DirectionalStrategy:
    cfg = {
        "min_edge_cents": 5,
        "bankroll_cents": 100_000,
        "use_meta_labeling": False,
        "enable_exits": True,
        "exit_edge_cents": 0,
    }
    cfg.update(overrides)
    return DirectionalStrategy(config=DirectionalConfig(**cfg), registry=reg)


def _book(contract_id: str = WX, mid: int = 50) -> tuple[MarketData, OrderBook]:
    md = MarketData(
        contract_id=contract_id,
        last_price_cents=mid,
        yes_bid_cents=mid - 1,
        yes_ask_cents=mid + 1,
        volume_24h=100,
        open_interest=0,
    )
    ob = OrderBook(
        contract_id=contract_id,
        yes_bids=[OrderBookLevel(price_cents=mid - 1, quantity=50)],
        yes_asks=[OrderBookLevel(price_cents=mid + 1, quantity=50)],
    )
    return md, ob


async def _one_signal(reg: Any, *, contract_id: str = WX, positions=None) -> Signal:
    md, ob = _book(contract_id)
    kw = {"positions": positions} if positions is not None else {}
    signals = await _strategy(reg).on_market_data(contract_id, md, ob, **kw)
    assert len(signals) == 1, signals
    return signals[0]


def _out(prob: float, attested_by: Any = WEATHER_ATTESTATION) -> dict[str, Any]:
    out: dict[str, Any] = {"probability": prob, "confidence": 0.8}
    if attested_by is not None:
        out["yes_prob_attested_by"] = attested_by
    return out


async def test_an_attested_yes_entry_declares_p_yes():
    sig = await _one_signal(_registry(_out(0.70)))
    assert sig.side == Side.YES
    assert sig.metadata.get("prob_convention") == "p_yes", sig.metadata
    assert sig.metadata.get("prob_convention_basis") == f"writer:directional/{WEATHER_ATTESTATION}"


async def test_an_attested_no_entry_declares_p_yes_for_the_pre_flip_forecast():
    """The NO flip makes model_prob P(NO). The label describes forecast_prob, which is
    snapshotted BEFORE the flip, so it is still P(YES)."""
    sig = await _one_signal(_registry(_out(0.30)))
    assert sig.side == Side.NO
    assert sig.metadata.get("prob_convention") == "p_yes", sig.metadata
    assert sig.metadata["forecast_prob"] == pytest.approx(0.30)
    assert sig.model_prob == pytest.approx(0.70)


async def test_an_unattested_entry_declares_nothing():
    sig = await _one_signal(_registry(_out(0.30, attested_by=None)))
    assert "forecast_prob" in sig.metadata  # the stamp exists...
    assert "prob_convention" not in sig.metadata  # ...and is still not a declaration
    assert "prob_convention_basis" not in sig.metadata


@pytest.mark.parametrize("attested_by", [True, 1, "", "   ", ["weather"], None])
async def test_only_a_named_attestation_counts(attested_by):
    sig = await _one_signal(_registry(_out(0.70, attested_by=attested_by)))
    assert "prob_convention" not in sig.metadata, (attested_by, sig.metadata)


async def test_an_exit_declares_nothing_in_pr1():
    """Exits carry no forecast_prob (tau's PR-1 ruling: labels only, no value change), so
    they cannot honestly declare. They land 'unknown' even when the model attests."""
    held = Position(contract_id=WX, side=Side.YES, quantity=10, avg_entry_cents=50)
    sig = await _one_signal(_registry(_out(0.45)), positions=[held])
    assert sig.metadata.get("exit") is True
    assert "forecast_prob" not in sig.metadata
    assert "prob_convention" not in sig.metadata


# ── Through the REAL trader writer to the INSERT ──────────────────────────────────────


def _trader(db: _Db, *, model_id: str) -> Any:
    from sibyl.execution.live_trader import LiveTrader

    lt = LiveTrader.__new__(LiveTrader)
    lt._config = SimpleNamespace(
        tournament_model_id=model_id,
        production_model_id="",
        tournament_variant="",
        ledger_domain="",
    )
    lt._alpha_model_cache = {model_id: (2, f"models/{model_id}")}
    lt._cycle_signals = [{"regime": 1}]
    lt._alpha_ledger = AlphaEventLedger(db=db)
    lt._signal_registry = {}
    lt._forecast_seen = set()
    lt._game_start_cache = {}
    lt._record_skipped_game_started = {}
    lt._record_skipped_no_game_start = {}
    lt._skipped_contracts_logged = set()
    lt._nfl_db_missing_warned = False
    lt._nhl_db_missing_warned = False
    return lt


async def test_an_attested_weather_entry_lands_p_yes_through_the_trader():
    sig = await _one_signal(_registry(_out(0.30)))
    sig.created_at = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)
    db = _Db()
    assert _trader(db, model_id="weather_v2")._record_alpha_prediction(sig) is not None
    (row,) = db.rows
    assert row["domain"] == "weather"
    assert row.get("prob_convention") == "p_yes", row
    assert row.get("prob_convention_basis") == f"writer:directional/{WEATHER_ATTESTATION}"
    assert row["predicted_prob"] == pytest.approx(0.30)


async def test_an_unattested_economics_no_entry_lands_unknown_through_the_trader():
    """The control that fails on the old tree: the row the ledger writes today for this
    signal is indistinguishable from a P(YES) row."""
    reg = _registry(_out(0.30, attested_by=None), domain="economics", contract_id=CPI)
    sig = await _one_signal(reg, contract_id=CPI)
    assert sig.side == Side.NO
    db = _Db()
    assert _trader(db, model_id="economics_bayesian_v3")._record_alpha_prediction(sig) is not None
    (row,) = db.rows
    assert row.get("prob_convention") == "unknown", row
    assert row.get("prob_convention_basis") is None, row
    assert row["predicted_prob"] == pytest.approx(0.30)


# ── The other writers ─────────────────────────────────────────────────────────────────


def test_the_equities_slate_declares_not_probability():
    from sibyl.execution.equities_slate_ledger import EquitiesSlateLedger, SlateName

    db = _Db()
    result = EquitiesSlateLedger(ledger=AlphaEventLedger(db=db)).record_slate(
        [SlateName(ticker="AAPL", rank=1, score=2.5), SlateName(ticker="MSFT", rank=2, score=1.0)],
        model_id="equities_v7",
        model_version=7,
        as_of=datetime(2026, 8, 5, 14, 0, tzinfo=UTC),
        horizon_bucket="90d",
    )
    assert result.recorded == 2
    for row in db.rows:
        assert math.isnan(row["predicted_prob"])  # unchanged: the rank-only sentinel
        assert row.get("prob_convention") == "not_probability", row
        assert row.get("prob_convention_basis") == "writer:equities_slate/rank_only_nan", row
