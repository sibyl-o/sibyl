"""The settle journal's WIN/LOSS label reads the position's P&L, never the market's outcome (#2767)."""

import pytest

from sibyl.execution.live_trader import settlement_label


@pytest.mark.parametrize(
    ("pnl_cents", "label"),
    [(350, "WIN"), (-350, "LOSS"), (0, "FLAT"), (1, "WIN"), (-1, "LOSS")],
)
def test_label_follows_pnl_sign(pnl_cents: int, label: str) -> None:
    assert settlement_label(pnl_cents) == label


def test_losing_no_position_on_a_yes_settle_is_a_loss() -> None:
    # The 2026-11-19 journal: a NO on KXHIGHNY-26NOV18-B64.5, market settled YES, -350c.
    assert settlement_label(-350) == "LOSS"
