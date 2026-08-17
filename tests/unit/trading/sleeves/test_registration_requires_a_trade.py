"""A liveness streak is not a trading record — registration needs a FILL.

THE CONTRADICTION THIS CLOSES. The plan's step 3 says: *"first trade becomes a
prerequisite for campaign registration — never again commit a 30-day window to
an arm that has not traded."* But `green_session_streak` counts a coded
`no_trade` day as green, and correctly so: an arm that evaluated its rule and
declined has produced a real observation. Five such days in a row therefore
gave a streak of 5 from an arm that has **never placed an order** — which is
precisely the state 9 of 11 campaign arms were in for 40 days.

The panel put it exactly (kimi): *"Five consecutive no_trade/no_signal days,
zero orders ever. Green by construction. The gate measures liveness, then
commits a measurement window."*

So the streak and the trading record are SEPARATE questions and both must pass.
Keeping them separate rather than redefining "green" is deliberate: a quiet day
really is an observation, and collapsing the two would either discard that or
force a producer to trade for the sake of the gate — which is how you get 51
buys of the same contract.

The second half is what a "filled" session has to prove. OpenAI: *"A filled
record needs neither broker evidence nor compliance with the 100,000c cap."*
Anything could write `status=filled, filled_qty=1` into the log, and the gate
would believe it. A fill must name the broker order it came from and respect
the sleeve cap, or it is a claim rather than evidence.
"""

from __future__ import annotations

import pytest

from sibyl.trading.sleeves.producer import (
    REQUIRED_GREEN_SESSIONS,
    RegistrationVerdict,
    SessionOutcome,
    evaluate_registration,
)


def _filled(date_iso: str, arm: str = "a", **kw) -> SessionOutcome:
    base = dict(
        session_date=date_iso,
        arm=arm,
        status="filled",
        reason="filled",
        symbol="SPY260918C00850000",
        exchange_order_id=f"oid-{date_iso}",
        filled_qty=1,
        max_loss_cents=1200,
    )
    base.update(kw)
    return SessionOutcome(**base)  # type: ignore[arg-type]


def _quiet(date_iso: str, arm: str = "a", reason: str = "no_signal") -> SessionOutcome:
    return SessionOutcome(session_date=date_iso, arm=arm, status="no_trade", reason=reason)


WEEK = ["2026-08-17", "2026-08-18", "2026-08-19", "2026-08-20", "2026-08-21"]


# --- the contradiction ------------------------------------------------------


def test_five_QUIET_sessions_do_NOT_earn_registration() -> None:
    """The headline. An arm that never placed an order has a perfect liveness
    streak and no trading record; committing a 30-day window to it is the exact
    mistake the campaign already made nine times."""
    v = evaluate_registration([_quiet(d) for d in WEEK], arm="a", as_of="2026-08-21")
    assert v.green_streak == 5, "the streak itself is genuinely 5 — liveness is real"
    assert v.verified_fills == 0
    assert not v.may_register
    assert "NEVER PLACED AN ORDER" in v.reason


def test_ONE_real_fill_inside_a_quiet_week_is_enough() -> None:
    """A low bar, deliberately: the requirement is evidence that the arm CAN
    trade, not that it trades constantly. A selective strategy is legitimate."""
    outcomes = [_quiet(d) for d in WEEK[:4]] + [_filled(WEEK[4])]
    v = evaluate_registration(outcomes, arm="a", as_of="2026-08-21")
    assert v.green_streak == 5
    assert v.verified_fills == 1
    assert v.may_register


def test_a_fill_OUTSIDE_the_streak_still_counts_as_a_trading_record() -> None:
    """The two questions are separate. An arm that traded in July, went quiet,
    and has now produced five clean sessions HAS a trading record."""
    outcomes = [_filled("2026-07-06")] + [_quiet(d) for d in WEEK]
    v = evaluate_registration(outcomes, arm="a", as_of="2026-08-21")
    assert v.green_streak == 5
    assert v.verified_fills == 1
    assert v.may_register


def test_a_trading_record_WITHOUT_the_streak_is_not_enough_either() -> None:
    """Both, not either. An arm that filled once and then went dark fails."""
    outcomes = [_filled("2026-08-17"), _quiet("2026-08-18")]
    v = evaluate_registration(outcomes, arm="a", as_of="2026-08-21")
    assert v.green_streak == 2, "the raw count is honest; it is simply not five"
    assert v.verified_fills == 1
    assert not v.may_register


def test_a_STALE_five_session_streak_does_not_earn_registration() -> None:
    """`green_session_streak` counts from the arm's OWN last session, so five
    green sessions ending five weeks ago still return 5. That is correct as a
    measurement and wrong as a gate: registration commits a 30-day window
    STARTING NOW, so the evidence has to be about a producer that is running
    now, not one that was.

    Same defect the panel identified in the attestation string (admitted-but-
    long-stale reads identical to healthy), here on the streak.
    """
    old_week = ["2026-07-06", "2026-07-07", "2026-07-08", "2026-07-09", "2026-07-10"]
    outcomes = [_filled(d) for d in old_week]
    v = evaluate_registration(outcomes, arm="a", as_of="2026-08-21")
    assert v.green_streak == 5
    assert v.verified_fills == 5
    assert not v.may_register
    assert "STALE" in v.reason and "2026-07-10" in v.reason


def test_a_streak_ending_YESTERDAY_is_still_current() -> None:
    """The gate runs in the morning before the day's session — one business day
    of lag is normal operation, not staleness."""
    v = evaluate_registration(
        [_filled(d) for d in WEEK], arm="a", as_of="2026-08-24"
    )  # Mon after Fri 08-21
    assert v.may_register, v.reason


# --- what a "filled" session must PROVE -------------------------------------


def test_a_fill_with_no_BROKER_ORDER_ID_is_not_verified() -> None:
    """openai: a filled record needed no broker evidence. Anything could write
    `status=filled, filled_qty=1`. Without the exchange order id there is
    nothing to reconcile against, so it is a claim, not evidence."""
    outcomes = [_quiet(d) for d in WEEK[:4]] + [_filled(WEEK[4], exchange_order_id="")]
    v = evaluate_registration(outcomes, arm="a", as_of="2026-08-21")
    assert v.green_streak == 5, "it is still a green SESSION — the producer ran"
    assert v.verified_fills == 0, "but it is not a verified FILL"
    assert not v.may_register


def test_a_fill_EXCEEDING_the_sleeve_cap_is_not_verified() -> None:
    """openai: nor did a filled record have to respect the 100,000c cap. A fill
    that breached it is evidence of a sizing failure, not of a working
    producer, and must never be what unlocks a measurement window."""
    outcomes = [_quiet(d) for d in WEEK[:4]] + [_filled(WEEK[4], max_loss_cents=100_001)]
    v = evaluate_registration(outcomes, arm="a", as_of="2026-08-21")
    assert v.verified_fills == 0
    assert not v.may_register
    assert "cap" in v.reason


def test_a_fill_exactly_AT_the_cap_is_verified() -> None:
    """The boundary is inclusive — the cap is the largest PERMITTED loss."""
    outcomes = [_quiet(d) for d in WEEK[:4]] + [_filled(WEEK[4], max_loss_cents=100_000)]
    v = evaluate_registration(outcomes, arm="a", as_of="2026-08-21").verified_fills
    assert outcomes and v == 1


def test_a_fill_with_ZERO_max_loss_is_not_verified() -> None:
    """A defined-risk structure has a positive worst case. Zero means nobody
    computed it, and an uncomputed max loss cannot be checked against the cap —
    which is the whole point of recording it."""
    outcomes = [_quiet(d) for d in WEEK[:4]] + [_filled(WEEK[4], max_loss_cents=0)]
    assert evaluate_registration(outcomes, arm="a", as_of="2026-08-21").verified_fills == 0


def test_fills_from_ANOTHER_arm_do_not_count() -> None:
    """Same partition argument as the streak: this arm's trading record is
    this arm's."""
    outcomes = [_quiet(d, arm="alpha") for d in WEEK] + [_filled("2026-08-19", arm="beta")]
    v = evaluate_registration(outcomes, arm="alpha", as_of="2026-08-21")
    assert v.verified_fills == 0
    assert not v.may_register


def test_a_FUTURE_fill_does_not_count() -> None:
    """Consistent with the streak's as_of cap — a fill that has not happened is
    not a trading record."""
    outcomes = [_quiet(d) for d in WEEK] + [_filled("2099-01-01")]
    assert evaluate_registration(outcomes, arm="a", as_of="2026-08-21").verified_fills == 0


# --- the verdict object -----------------------------------------------------


def test_the_verdict_ships_the_values_it_was_derived_from() -> None:
    """The doctor/probe.py convention: a reader must be able to disagree with a
    verdict without re-running it."""
    v = evaluate_registration([_quiet(d) for d in WEEK], arm="a", as_of="2026-08-21")
    assert isinstance(v, RegistrationVerdict)
    assert v.arm == "a"
    assert v.as_of == "2026-08-21"
    assert v.required_streak == REQUIRED_GREEN_SESSIONS
    assert v.reason  # never an empty explanation


def test_an_arm_with_NO_sessions_at_all_is_refused() -> None:
    v = evaluate_registration([], arm="a", as_of="2026-08-21")
    assert v.green_streak == 0 and v.verified_fills == 0 and not v.may_register


def test_the_2026_07_fleet_state_is_refused() -> None:
    """Regression pin on the real thing: nine arms, perfect uptime by the
    dashboards' account, zero orders ever."""
    v = evaluate_registration(
        [_quiet(d, reason="no_signal") for d in WEEK], arm="iron_condor", as_of="2026-08-21"
    )
    assert not v.may_register


@pytest.mark.parametrize("n", [1, 2, 3, 4])
def test_fewer_than_five_sessions_is_refused_even_with_a_fill(n: int) -> None:
    outcomes = [_filled(d) for d in WEEK[:n]]
    v = evaluate_registration(outcomes, arm="a", as_of=WEEK[n - 1])
    assert v.green_streak == n
    assert v.verified_fills == n
    assert not v.may_register
