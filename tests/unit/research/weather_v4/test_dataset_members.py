"""The falsifier's market reading and its two members, against the prereg's own numbers.

FALSIFIER_PREREG rev 3: §1 (t_c), §2 (a leg's mid, by case; de-vig), §3 (edges, M1, M2, the toy
ladder). The real event is KXHIGHCHI-26MAY05 (TRAIN′), whose candles around its 15:00Z cutoff
are in fixtures/event_KXHIGHCHI-26MAY05.json.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.research.weather_v4 import dataset as ds
from sibyl.research.weather_v4 import members as mb

FIX = Path(__file__).parent / "fixtures" / "event_KXHIGHCHI-26MAY05.json"
CUTOFF = int(datetime(2026, 5, 5, 15, tzinfo=UTC).timestamp())


def _legs() -> list[ds.Leg]:
    doc = json.loads(FIX.read_text())
    return ds.order_legs(
        [ds.leg_from_records(x["market"], x["candles"]["body"]) for x in doc["legs"]]
    )


# ---------------------------------------------------------------- §2: cents, mids


def test_cents_reads_both_endpoints_dollar_strings() -> None:
    assert ds.cents("0.7200") == 72
    assert ds.cents("1.0000") == 100
    assert ds.cents("0.0000") == 0
    assert ds.cents(None) is None


@pytest.mark.parametrize(
    ("bid", "ask", "mid"),
    [
        (69, 72, 70.5),  # two-sided
        (1, 99, 50.0),  # two-sided at its widest
        (0, 1, 0.5),  # near-certain NO: ask/2
        (0, 3, 1.5),  # the NO band's edge
        (None, 2, 1.0),  # an absent bid is the same as 0
        (98, 100, 99.0),  # near-certain YES: (bid + 100)/2
        (97, None, 98.5),  # the YES band's edge, ask absent
    ],
)
def test_a_quotable_leg(bid, ask, mid) -> None:
    assert ds.leg_mid(bid, ask) == mid


@pytest.mark.parametrize(
    ("bid", "ask"),
    [
        (0, 100),  # neither side
        (None, None),
        (0, 4),  # one side, outside the NO band
        (96, 100),  # one side, outside the YES band
        (50, 50),  # locked
        (60, 40),  # crossed
    ],
)
def test_an_unquotable_leg(bid, ask) -> None:
    assert ds.leg_mid(bid, ask) is None


# ---------------------------------------------------------------- §3 edges, §1 t_c, on the real event


def test_the_six_legs_tile_the_line_at_half_integers() -> None:
    legs = _legs()
    assert [leg.ticker.rsplit("-", 1)[1] for leg in legs] == [
        "T58",
        "B58.5",
        "B60.5",
        "B62.5",
        "B64.5",
        "T65",
    ]
    assert ds.partition_edges(legs) == [57.5, 59.5, 61.5, 63.5, 65.5]


def test_a_gap_or_overlap_is_not_a_partition() -> None:
    legs = _legs()
    assert ds.partition_edges(legs[:3] + legs[4:]) is None  # B62.5 missing: a gap
    assert ds.partition_edges(legs[1:]) is None  # no lower tail


def test_t_c_is_the_latest_common_candle_at_or_before_the_cutoff() -> None:
    legs = _legs()
    assert ds.common_t_c(legs, CUTOFF) == CUTOFF  # the 16Z candle is after the cutoff
    assert ds.common_t_c(legs, CUTOFF - 1) == CUTOFF - 3600


def test_the_real_event_devigs_to_the_venue_quotes() -> None:
    legs = _legs()
    mids = [ds.leg_mid(*leg.quotes[CUTOFF]) for leg in legs]
    assert mids == [0.5, 0.5, 70.5, 23.5, 3.5, 1.5]
    assert ds.devig(mids) == pytest.approx([0.005, 0.005, 0.705, 0.235, 0.035, 0.015])


# ---------------------------------------------------------------- §3 the toy ladder (the prereg's first unit test)

TOY_Q = [0.05, 0.10, 0.30, 0.35, 0.15, 0.05]
TOY_E = [70.5, 72.5, 74.5, 76.5, 78.5]


def test_toy_knots_and_median() -> None:
    xs, fs = mb.cdf_knots(TOY_Q, TOY_E)
    assert xs == [67.5, 70.5, 72.5, 74.5, 76.5, 78.5, 81.5]
    assert fs == pytest.approx([0, 0.05, 0.15, 0.45, 0.80, 0.95, 1])
    assert mb.median(TOY_Q, TOY_E) == pytest.approx(74.7857, abs=1e-4)


def test_toy_shift() -> None:
    p = mb.shifted_cells(TOY_Q, TOY_E, 1.0)
    assert p == pytest.approx(
        [0.033333, 0.066667, 0.200000, 0.325000, 0.250000, 0.125000], abs=1e-6
    )


def test_toy_shift_then_floor() -> None:
    p = mb.m2_probs(TOY_Q, TOY_E, 1.0, floor_f=73.2, tenths=True)
    assert p == pytest.approx([0, 0.068966, 0.206897, 0.336207, 0.258621, 0.129310], abs=1e-6)


def test_m1_dead_cells_and_margins() -> None:
    # 73.2 kills the low tail (73.2 >= 70.5 + 1.0) but not cell 2 (needs 73.5).
    assert mb.dead_cells(TOY_E, 73.2, tenths=True) == [True, False, False, False, False, False]
    # Whole degC: m = 2.0, so the low tail needs 72.5: 73.2 still kills it, 72.4 does not.
    assert mb.dead_cells(TOY_E, 73.2, tenths=False) == [True, False, False, False, False, False]
    assert mb.dead_cells(TOY_E, 72.4, tenths=False) == [False] * 6
    # At exactly upper edge + m the cell is dead (>=); just below it is not.
    assert mb.dead_cells(TOY_E, 73.5, tenths=True)[1] is True
    assert mb.dead_cells(TOY_E, 73.499, tenths=True)[1] is False
    # The greater-than tail is never dead.
    assert mb.dead_cells(TOY_E, 500.0, tenths=True)[-1] is False


def test_m1_is_m2_at_zero_shift() -> None:
    assert mb.m1_probs(TOY_Q, TOY_E, 73.2, True) == pytest.approx(
        mb.m2_probs(TOY_Q, TOY_E, 0.0, 73.2, True)
    )
    assert mb.m1_probs(TOY_Q, TOY_E, None, True) == pytest.approx(TOY_Q)  # no floor: the market


def test_a_shift_past_the_support_lands_in_the_tails() -> None:
    p = mb.shifted_cells(TOY_Q, TOY_E, 50.0)
    assert p[-1] == pytest.approx(1.0) and math.fsum(p) == pytest.approx(1.0)
    p = mb.shifted_cells(TOY_Q, TOY_E, -50.0)
    assert p[0] == pytest.approx(1.0)


def test_event_brier_is_the_mean_over_six_cells() -> None:
    assert mb.brier([0, 0, 1, 0, 0, 0], 2) == 0.0
    assert mb.brier([1 / 6] * 6, 0) == pytest.approx(((5 / 6) ** 2 + 5 * (1 / 6) ** 2) / 6)
