"""Tests for the SettlementEvent side-inference + side_known dispatch.

Audit 2026-05-24 §1.3 → MEDIUM-3 (2026-05-30): when ``sig_data`` lost its
``side`` field (positions checkpointed before side-tracking landed),
publishing with ``side=""`` made EXPLAIN consumers flag every settlement
as anomalous — the MLB cascade of 22 tickets/hour. The 2026-05-24 fix
DROPPED such events, which also starved the counting subscribers and
undercounted realized P&L. The MEDIUM-3 fix always publishes but marks
``side_known=False`` so EXPLAIN consumers opt out while counting
subscribers still receive it. We still try to infer a side for binary
domains first.

This file exercises the inference helper + the side/side_known decision
in isolation. The full LiveTrader settlement path has its own end-to-end
coverage in `test_live_trader.py`.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.execution.live_trader import LiveTrader

# ───────────────────────── helper inference ─────────────────────────


class TestInferSideFromContract:
    """`_infer_side_from_contract(contract_id, domain)` is a pure helper
    living on LiveTrader. Using `LiveTrader.__new__` to bypass `__init__`
    keeps the test free of factory machinery.
    """

    @pytest.fixture
    def trader(self) -> LiveTrader:
        # Bypass __init__: we only exercise a pure helper.
        return LiveTrader.__new__(LiveTrader)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "contract_id, domain, expected",
        [
            # Kalshi binary contracts across all 6 binary domains → yes
            ("KXMLB-26MAY24DETBAL-DET", "mlb", "yes"),
            ("KXNHL-26-WIN-MTL", "nhl", "yes"),
            ("KXNFL-26-WIN-KC", "nfl", "yes"),
            ("KXBTC-26JUN0717-T78000", "crypto", "yes"),
            ("KXFEDDECISION-26JUN", "economics", "yes"),
            ("KXWEATHER-NYC-HIGH", "weather", "yes"),
            # Equities → buy
            ("AAPL", "equities", "buy"),
            # Non-Kalshi binary contract → no inference, caller skips
            ("BAD-PREFIX", "mlb", None),
            # Empty input
            ("", "mlb", None),
            ("KXMLB-X", "", None),
            # Domain we can't safely infer
            ("ES2026M", "futures", None),
            ("KXMLB-X", "vrp", None),
        ],
    )
    def test_inference_table(
        self, trader: LiveTrader, contract_id: str, domain: str, expected: str | None
    ) -> None:
        assert trader._infer_side_from_contract(contract_id, domain) == expected


# ─────────────────────── publish-or-skip dispatch ───────────────────────


def _make_minimal_trader_with_bus() -> tuple[LiveTrader, MagicMock]:
    """Construct just enough of LiveTrader to exercise the publish branch.

    We don't run __init__ — instead we hand-set the two attributes the
    branch reads (`_settlement_bus`, and the helper is already bound on
    the class). The branch under test is the ~30-line block that calls
    `_infer_side_from_contract` then either publishes or skips.
    """
    trader = LiveTrader.__new__(LiveTrader)  # type: ignore[arg-type]
    bus = MagicMock()
    trader._settlement_bus = bus  # type: ignore[attr-defined]
    return trader, bus


class TestSettlementSideFallback:
    """The side / side_known decision cases (MEDIUM-3).

    These mirror the inline branch in `_settle_expired`; rather than
    re-running the whole settlement loop in tests, we exercise the
    inference + decision logic directly.
    """

    def _decide(
        self, trader: LiveTrader, sig_data: dict, contract_id: str, domain: str
    ) -> tuple[str, bool]:
        # Mirrors the inline logic in live_trader.py (the publish branch):
        # returns (side, side_known). Every case PUBLISHES; side_known
        # gates whether EXPLAIN consumers act on it.
        side = sig_data.get("side", "") or ""
        side_known = bool(side)
        if not side:
            inferred = trader._infer_side_from_contract(contract_id, domain) or ""
            if inferred:
                side = inferred
                side_known = True
        return side, side_known

    def test_sig_data_side_present_passes_through(self) -> None:
        trader, _bus = _make_minimal_trader_with_bus()
        side, known = self._decide(trader, {"side": "no"}, "KXMLB-X", "mlb")
        assert side == "no" and known is True

    def test_empty_side_inferred_for_binary_kalshi(self) -> None:
        """Empty side + Kalshi binary contract → infer YES, side_known True."""
        trader, _bus = _make_minimal_trader_with_bus()
        side, known = self._decide(trader, {"side": ""}, "KXMLB-26MAY24-DET", "mlb")
        assert side == "yes" and known is True

    def test_empty_side_unresolvable_published_side_unknown(self) -> None:
        """Empty side + unsafe-to-infer → still published, side_known False
        (MEDIUM-3: counted by money/learning subscribers, EXPLAIN opts out)."""
        trader, _bus = _make_minimal_trader_with_bus()
        side, known = self._decide(trader, {"side": ""}, "ES2026M", "futures")
        assert side == "" and known is False

    def test_no_side_key_still_inferred_when_safe(self) -> None:
        """sig_data missing the key entirely (older checkpoints) still
        inferred for binary domains.
        """
        trader, _bus = _make_minimal_trader_with_bus()
        side, known = self._decide(trader, {}, "KXBTC-26JUN0717-T78000", "crypto")
        assert side == "yes" and known is True


# ── B2: validator-outcome write ordering (audit GAP 3 confirmed-negative) ──


def test_validator_outcome_bridge_precedes_settlement_suppression() -> None:
    """Audit GAP 3 / B2: the MEDIUM-3 fix claimed validator_outcomes.jsonl is
    unaffected by the side-less settlement suppression because the §2 bridge
    write runs BEFORE the bus-publish/side_known block. Pin that ordering
    structurally (source position) so a future refactor can't move the bridge
    below the suppression and silently starve the tournament scorers.
    """
    import inspect

    from sibyl.execution.live_trader import LiveTrader

    src = inspect.getsource(LiveTrader._settle_expired)
    bridge_pos = src.find("_write_validator_outcome_row(")
    side_known_pos = src.find("side_known = bool(")
    publish_pos = src.find("_settlement_bus.publish(")

    assert bridge_pos != -1, "validator-outcome bridge call not found in _settle_expired"
    assert side_known_pos != -1, "side_known suppression logic not found"
    assert publish_pos != -1, "settlement bus publish not found"
    # The inline bridge must precede BOTH the side_known gate and the publish.
    assert bridge_pos < side_known_pos, "validator bridge must run before side_known suppression"
    assert bridge_pos < publish_pos, "validator bridge must run before the bus publish"
