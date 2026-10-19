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


# ── the review's round-1 fold ────────────────────────────────────────────────────────

#: Every field an exit Signal carried BEFORE this change, read off 02d80c632's src through
#: the same scenarios (scratchpad/pconv/base_exit_values.py). Only model_prob (NO exits)
#: and the stamp/declaration may differ now.
BASE_EXIT_FIELDS = {
    "full-exit-of-yes": ("no", 10, 50, 5, 0.7, {"exit": True}),
    "full-exit-of-no": ("yes", 10, 50, 5, 0.7, {"exit": True}),
    "stop-loss-of-yes": ("no", 10, 50, 5, 0.7, {"stop_loss": True, "loss_cents": 10}),
    "stop-loss-of-no": ("yes", 10, 70, 35, 0.7, {"stop_loss": True, "loss_cents": 10}),
    "partial-exit-of-yes": (
        "no",
        5,
        50,
        3,
        0.7,
        {"partial_exit": True, "partial_qty": 5, "remaining_qty": 5},
    ),
    "partial-exit-of-no": (
        "yes",
        5,
        50,
        3,
        0.7,
        {"partial_exit": True, "partial_qty": 5, "remaining_qty": 5},
    ),
}
_TAG_KEYS = ("exit", "partial_exit", "partial_qty", "remaining_qty", "stop_loss", "loss_cents")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "overrides", "p_yes", "held", "entry", "market", "tag", "side"), EXITS, ids=_IDS
)
async def test_an_exits_order_fields_are_the_pre_refactor_ones(
    name, overrides, p_yes, held, entry, market, tag, side
):
    """The refactor moved four Signal constructions into one helper: every field an order
    or a risk layer reads is pinned to its pre-refactor value."""
    sig = await _exit(overrides, p_yes, held, entry, market)
    tags = {k: v for k, v in sig.metadata.items() if k in _TAG_KEYS}
    got = (sig.side.value, sig.quantity, sig.price_cents, sig.edge_cents, sig.confidence, tags)
    assert got == BASE_EXIT_FIELDS[name], name
    assert sig.strategy == "directional"


@pytest.mark.anyio
async def test_a_no_exit_settles_through_the_real_publisher(tmp_path, monkeypatch):
    """The real LiveTrader cycle registers the exit, the real ``_settle_expired`` publishes
    it: the SettlementEvent's prob_yes and the validator row's yes_prob are the P(YES) the
    exit was priced on (0.45), not its complement."""
    import json

    from sibyl.learning.settlement_bus import SettlementBus

    from ..execution.test_live_trader import _make_trader

    sig = await _exit({}, 0.45, Side.YES, 50, 50)
    assert sig.side == Side.NO and sig.metadata.get("exit") is True, "precondition"

    received: list[SettlementEvent] = []

    class _Collector:
        def on_settlement(self, event: SettlementEvent) -> None:
            received.append(event)

    bus = SettlementBus()
    bus.subscribe(_Collector())
    monkeypatch.chdir(tmp_path)  # the validator row is written to ./data/
    trader, mocks = _make_trader(signals=[sig], contract_ids=[CID], settlement_bus=bus)
    trader._config.tournament_model_id = "directional_test"  # arms the validator bridge
    # The fixture's contract is dated 2026-02-20: the past-date universe filter (not under
    # test) would drop it before the strategy runs.
    monkeypatch.setattr(trader, "_filter_expired_contracts", lambda: None)
    await trader.start()
    await trader._poll_cycle()
    assert trader._signal_registry[CID]["side"] == "no", "registered by the real cycle"
    trader._contract_settler = lambda ids: [(CID, False)]
    mocks["pnl_tracker"].open_position_ids = {CID}
    mocks["pnl_tracker"].settle_contract.return_value = 500
    trader._settle_expired()
    await trader.stop()

    (event,) = received
    assert event.side == "no" and event.prob_yes == pytest.approx(0.45)
    rows = [
        json.loads(line)
        for line in (tmp_path / "data" / "validator_outcomes.jsonl").read_text().splitlines()
    ]
    (row,) = rows
    assert row["yes_prob"] == pytest.approx(0.45)


def test_directional_builds_exit_signals_only_in_exit_signal():
    """Structural: the entry builds one Signal, _exit_signal builds the other, and every
    exit path calls _exit_signal. A fifth exit site constructing Signal() directly would
    bypass the stamp and the side conversion.

    The one named exception is ``_refused_flatten`` (#2593/#2594): the exit of a contract
    the model REFUSED has no prediction, so there is nothing to stamp, and stamping one
    is exactly what it must not do (test_refused_flatten_2593 pins that it declares no
    forecast_prob and that LiveTrader records none)."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[3] / "src" / "sibyl" / "trading" / "directional.py"
    tree = ast.parse(src.read_text())
    builders: list[str] = []
    exit_calls = 0
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)):
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Signal":
                builders.append(fn.name)
            if (
                fn.name == "_check_exit"
                and isinstance(node, ast.Call)
                and getattr(node.func, "attr", None) == "_exit_signal"
            ):
                exit_calls += 1
    assert sorted(builders) == ["_exit_signal", "_refused_flatten", "on_market_data"], builders
    assert exit_calls == 4
