"""The sizing invariant that destroyed two sleeves, made unrepresentable.

2026-07-08..17 the dx engine sized orders against the SHARED ~$97.8k broker
equity instead of each sleeve's $10k measurement base, while `max_position_pct
= 8.0` was parsed as a fraction meaning 800% of equity. Effective per-position
ceiling: $978,147 on a $97,815 account — ten times the whole account, ~98x the
sleeve base. `butterfly` and `gamma_scalp` reached NAVs of −$23,107 and
−$28,409 against a $10,000 base in eight days.

Two rules follow, and both are tested here rather than trusted to config:

  1. The sleeve base is the sizing authority. Broker equity may only REDUCE
     the permitted size, never raise it. A sleeve cannot borrow the account's
     size just because the account is large.
  2. Max loss is asserted against the sleeve base IN THE ORDER PATH, before
     submit — because config parsing will be wrong again some day, and the
     order path is the last place that can refuse.
"""

from __future__ import annotations

import pytest

from sibyl.trading.sleeves.producer import (
    SIZING_CAP_PCT,
    SleeveSizingError,
    assert_max_loss_within_sleeve,
    max_order_notional_cents,
)

SLEEVE = 1_000_000  # $10,000 — the pre-registered micro base
ACCOUNT = 9_781_474  # $97,814.74 — the real shared paper account


def test_sizing_uses_the_sleeve_base_not_the_account() -> None:
    """The 2026-07 blowup in one assertion."""
    got = max_order_notional_cents(sleeve_base_cents=SLEEVE, broker_equity_cents=ACCOUNT)
    assert got == int(SLEEVE * SIZING_CAP_PCT)
    assert got < SLEEVE, "a single position may never consume the whole sleeve"


def test_a_large_account_cannot_raise_the_permitted_size() -> None:
    """Broker equity is allowed to shrink the cap, never to grow it.

    With the old code an account 9.8x the sleeve produced an order cap 98x the
    sleeve. Here the account is irrelevant while it exceeds the base.
    """
    small = max_order_notional_cents(sleeve_base_cents=SLEEVE, broker_equity_cents=ACCOUNT)
    huge = max_order_notional_cents(sleeve_base_cents=SLEEVE, broker_equity_cents=ACCOUNT * 1000)
    assert small == huge


def test_a_drawn_down_account_DOES_reduce_the_permitted_size() -> None:
    """The asymmetry is deliberate: sizing against a base the account can no
    longer fund is fictional in the other direction."""
    drawn = 400_000  # account below the sleeve base
    got = max_order_notional_cents(sleeve_base_cents=SLEEVE, broker_equity_cents=drawn)
    assert got == int(drawn * SIZING_CAP_PCT)
    assert got < int(SLEEVE * SIZING_CAP_PCT)


@pytest.mark.parametrize("bad", [0, -1, -1_000_000])
def test_a_non_positive_base_is_refused_not_clamped(bad: int) -> None:
    """A non-positive base is exactly the state that froze control_1n. Sizing
    against it must raise, never silently produce 0 (which would look like a
    legitimate no-trade)."""
    with pytest.raises(SleeveSizingError, match="non-positive"):
        max_order_notional_cents(sleeve_base_cents=bad, broker_equity_cents=ACCOUNT)


def test_max_loss_within_the_sleeve_passes() -> None:
    assert_max_loss_within_sleeve(max_loss_cents=50_000, sleeve_base_cents=SLEEVE)


def test_max_loss_exceeding_the_cap_is_REFUSED_in_the_order_path() -> None:
    """The last line of defence. Even if config parsing is wrong again, an
    order whose computable max loss exceeds the sleeve cap never reaches the
    broker."""
    over = int(SLEEVE * SIZING_CAP_PCT) + 1
    with pytest.raises(SleeveSizingError, match="max loss"):
        assert_max_loss_within_sleeve(max_loss_cents=over, sleeve_base_cents=SLEEVE)


def test_the_2026_07_order_would_now_be_refused() -> None:
    """Regression pin on the actual incident, not a synthetic case.

    The old effective per-position ceiling was 8.0 x account = 78,251,792c.
    Any order sized anywhere near it must be refused against a $10k sleeve.
    """
    historical_ceiling = int(ACCOUNT * 8.0)
    with pytest.raises(SleeveSizingError, match="max loss"):
        assert_max_loss_within_sleeve(max_loss_cents=historical_ceiling, sleeve_base_cents=SLEEVE)


def test_a_float_notional_is_refused() -> None:
    """Money is integer cents. A float here is the same class of defect as the
    dollars-as-float settlement bug: it truncates silently."""
    with pytest.raises(SleeveSizingError, match="integer"):
        assert_max_loss_within_sleeve(max_loss_cents=500.5, sleeve_base_cents=SLEEVE)  # type: ignore[arg-type]
