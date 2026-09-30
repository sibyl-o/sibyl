"""#2165 (b): a directional EXIT reports its probability the way every other Signal does.

The settle bus reads ``Signal.model_prob`` as the probability of the side the signal trades
(``SettlementEvent.prob_yes`` flips a ``side="no"`` value back to P(YES)), and the ledger and
the validator ledger read the P(YES) from ``metadata["forecast_prob"]``. The four exit sites
in ``DirectionalStrategy`` (full exit of a YES or a NO holding, the partial exit, the
stop-loss) emitted ``model_prob=prediction.probability``, the P(YES), whatever side they
traded, and stamped no ``forecast_prob``. So an exit that sold YES (side NO) settled as
1 - P(YES), and ``compute_yes_prob`` turned it into the complement. gmk (read-only,
2026-09-29T18:49-18:51Z): 227 to 403 of the 1,971 weather rows in validator_outcomes.jsonl
carry an inverted ``yes_prob`` (49 exact exit matches + 178 on YES-only contracts + up to
176 mixed).

Each exit is driven through the real ``on_market_data`` with a held position; only the
model and the registry are faked.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.learning.prob_convention import (
    PROB_CONVENTION_BASIS_KEY,
    PROB_CONVENTION_KEY,
    YES_PROB_ATTESTED_BY_KEY,
    directional_basis,
)
from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel, Position, Side
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy
from sibyl.trading.validator_outcome_ledger import compute_yes_prob

CID = "KXBTC-260220-T95000"


def _strategy(**overrides: Any) -> tuple[DirectionalStrategy, MagicMock]:
    from sibyl.domains.base import ContractMetadata

    config = DirectionalConfig(
        **{
            "min_edge_cents": 5,
            "bankroll_cents": 100_000,
            "use_meta_labeling": False,
            "kelly_fraction_cap": 0.25,
            "enable_exits": True,
            "exit_edge_cents": 0,
            **overrides,
        }
    )
    reg = MagicMock()
    reg.parse_contract.return_value = ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=CID,
        extra={"asset": "BTC", "strike": 95000},
    )
    model = MagicMock()
    reg.get_model_for_contract.return_value = model
    reg.get_plugin.return_value = MagicMock(get_prediction_context=MagicMock(return_value={}))
    return DirectionalStrategy(config=config, registry=reg), model


def _book(market: int) -> tuple[MarketData, OrderBook]:
    md = MarketData(
        contract_id=CID,
        last_price_cents=market,
        yes_bid_cents=market - 1,
        yes_ask_cents=market + 1,
        volume_24h=100,
        open_interest=0,
    )
    ob = OrderBook(
        contract_id=CID,
        yes_bids=[OrderBookLevel(price_cents=market - 1, quantity=50)],
        yes_asks=[OrderBookLevel(price_cents=market + 1, quantity=50)],
    )
    return md, ob


#: (id, config overrides, P(YES), held side, avg entry, market, the metadata tag, the exit side)
EXITS = [
    ("full-exit-of-yes", {}, 0.45, Side.YES, 50, 50, "exit", Side.NO),
    ("full-exit-of-no", {}, 0.55, Side.NO, 50, 50, "exit", Side.YES),
    ("stop-loss-of-yes", {"stop_loss_cents": 8}, 0.55, Side.YES, 60, 50, "stop_loss", Side.NO),
    ("stop-loss-of-no", {"stop_loss_cents": 8}, 0.35, Side.NO, 40, 70, "stop_loss", Side.YES),
    (
        "partial-exit-of-yes",
        {"partial_exit_enabled": True, "partial_exit_edge_cents": 5},
        0.53,
        Side.YES,
        50,
        50,
        "partial_exit",
        Side.NO,
    ),
    (
        "partial-exit-of-no",
        {"partial_exit_enabled": True, "partial_exit_edge_cents": 5},
        0.47,
        Side.NO,
        50,
        50,
        "partial_exit",
        Side.YES,
    ),
]
_IDS = [e[0] for e in EXITS]


async def _exit(
    overrides: dict[str, Any], p_yes: float, held: Side, entry: int, market: int, **full: Any
) -> Any:
    strategy, model = _strategy(**overrides)
    model.predict_full.return_value = {"probability": p_yes, "confidence": 0.7, **full}
    md, ob = _book(market)
    position = Position(contract_id=CID, side=held, quantity=10, avg_entry_cents=entry)
    (sig,) = await strategy.on_market_data(CID, md, ob, positions=[position])
    return sig


def _settled(sig: Any) -> SettlementEvent:
    return SettlementEvent(
        contract_id=CID,
        predicted_prob=sig.model_prob,
        outcome=False,
        realized_pnl_cents=0,
        side=sig.side.value,
        domain="crypto",
        settled_at=datetime.now(UTC),
        side_known=True,
    )


# ── RED on 02d80c632 ─────────────────────────────────────────────────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "overrides", "p_yes", "held", "entry", "market", "tag", "side"), EXITS, ids=_IDS
)
async def test_an_exit_stamps_its_p_yes_and_reports_a_side_relative_model_prob(
    name, overrides, p_yes, held, entry, market, tag, side
):
    sig = await _exit(overrides, p_yes, held, entry, market)
    assert sig.side == side and sig.metadata.get(tag) is True, f"{name}: precondition"
    assert sig.metadata.get("forecast_prob") == pytest.approx(p_yes), name
    assert sig.model_prob == pytest.approx(p_yes if side == Side.YES else 1.0 - p_yes), name


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "overrides", "p_yes", "held", "entry", "market", "tag", "side"), EXITS, ids=_IDS
)
async def test_every_reader_of_an_exit_recovers_its_p_yes(
    name, overrides, p_yes, held, entry, market, tag, side
):
    """The settle bus (``prob_yes``) and the validator ledger (``compute_yes_prob``, which
    prefers the stamp) both land on the P(YES) the exit was priced on."""
    sig = await _exit(overrides, p_yes, held, entry, market)
    assert _settled(sig).prob_yes == pytest.approx(p_yes), name
    yes = compute_yes_prob(sig.model_prob, sig.side, sig.metadata.get("forecast_prob"))
    assert yes == pytest.approx(p_yes), name


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "overrides", "p_yes", "held", "entry", "market", "tag", "side"), EXITS, ids=_IDS
)
async def test_an_exit_declares_p_yes_exactly_when_the_model_attests_it(
    name, overrides, p_yes, held, entry, market, tag, side
):
    """The entry's rule, applied to exits: the model's attestation, or no declaration (the
    ledger records 'unknown'). A forecast_prob is P(YES) of SOMETHING; only the model can
    say it is this contract's event."""
    attested = await _exit(
        overrides,
        p_yes,
        held,
        entry,
        market,
        **{YES_PROB_ATTESTED_BY_KEY: "nfl.moneyline_ticker_team"},
    )
    assert attested.metadata.get(PROB_CONVENTION_KEY) == "p_yes", name
    assert attested.metadata.get(PROB_CONVENTION_BASIS_KEY) == directional_basis(
        "nfl.moneyline_ticker_team"
    )
    silent = await _exit(overrides, p_yes, held, entry, market)
    assert PROB_CONVENTION_KEY not in silent.metadata, name


class _InsertOnlyDb:
    """The one statement ``record_prediction`` issues: the INSERT, kept as a dict."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        import re

        m = re.search(r"alpha_event_ledger\s*\((.*?)\)\s*VALUES", query, re.DOTALL)
        assert m, query
        cols = [c.strip() for c in m.group(1).split(",")]
        self.rows.append(dict(zip(cols, params or (), strict=True)))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "overrides", "p_yes", "held", "entry", "market", "tag", "side"), EXITS, ids=_IDS
)
async def test_the_ledger_records_an_exits_p_yes_labelled_and_never_by_fallback(
    name, overrides, p_yes, held, entry, market, tag, side, monkeypatch
):
    """The real writer: the row's predicted_prob is the P(YES), from the stamp (the
    side='no' fallback tripwire stays at 0), labelled p_yes when the model attests it."""
    import sibyl.learning.alpha_event_ledger as ael

    monkeypatch.setattr(ael, "SIDE_RELATIVE_NO_FALLBACKS", 0)
    monkeypatch.setattr(ael, "_side_relative_warned_models", set())
    sig = await _exit(
        overrides,
        p_yes,
        held,
        entry,
        market,
        **{YES_PROB_ATTESTED_BY_KEY: "nfl.moneyline_ticker_team"},
    )
    ael.mint_signal_provenance(
        sig, model_id="directional_test", model_version=1, model_dir=None, regime_id="1"
    )
    db = _InsertOnlyDb()
    assert ael.AlphaEventLedger(db=db).record_prediction(sig) is not None
    (row,) = db.rows
    assert row["predicted_prob"] == pytest.approx(p_yes), name
    assert row["prob_convention"] == "p_yes", name
    assert ael.SIDE_RELATIVE_NO_FALLBACKS == 0, name
