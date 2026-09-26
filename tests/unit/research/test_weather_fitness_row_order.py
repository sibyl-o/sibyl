"""The weather gates score a SET of events, never the order the ledger returned them in.

``_COHORT_SQL`` has no ORDER BY, and the paired gate bootstraps positionally: the seed
hashes the SORTED event keys (``bootstrap_seed``), but its indices land on the gains in
the order ``_challenger_events`` built them. Before the fix that was the rows' first
appearance, so one ledger returned in two row orders got one seed and two bounds. On
the fixture below (measured on the unfixed tree, ``f050b4c94``), θ ``a=0.851697, b=0``
bounds at 0.02000544 (PASS) as returned, 0.01999464 (FAIL) reversed, 0.01998798 (FAIL)
and 0.02005369 (PASS) in two shuffles, on both the max-stat and the Bonferroni path.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sibyl.research import weather_fitness as wf
from sibyl.research import weather_paired_gate as G
from sibyl.research import weather_predictor as wp

from .test_weather_venue_fitness import AS_OF, _FakeDB, _row

REGISTERED_AT = "2026-05-01T00:00:00+00:00"
_MON = {5: "MAY", 6: "JUN", 7: "JUL", 8: "AUG", 9: "SEP"}
#: θ whose bound sits within 1e-4 of delta on this ledger (found by bisection on the
#: unfixed tree, where the four orders below cross 0.02 at a = 0.8517362 as returned,
#: 0.8516583 reversed, 0.8516114 and 0.8520811 shuffled).
THETA_AT_THE_MARGIN = (0.851697, 0.0)


def _ledger(n: int = 120, seed: int = 3) -> _FakeDB:
    """``n`` New York daily-high events on consecutive days, each a complete three-leg
    ladder. The incumbent puts 0.75-0.90 on a leg that wins 40% of the time, so a θ that
    flattens it gains on most events. Every leg is quoted at a 20-50c mid.

    The probabilities and mids are drawn CONTINUOUSLY on purpose. With a few discrete
    values the gains repeat, and a reordering can leave the bootstrap quantile on the
    same value by coincidence: one shuffle of the first version of this fixture did,
    and passed on the unfixed tree."""
    rng = random.Random(seed)
    db = _FakeDB(cohort=[])
    first = datetime(2026, 5, 20, 12, 0, tzinfo=UTC)
    for i in range(n):
        at = first + timedelta(days=i)
        day = at.date()
        tag = f"26{_MON[day.month]}{day.day:02d}"
        legs = ["B67.5", "B69.5", "T70"]
        top_p = rng.uniform(0.75, 0.9)
        split = rng.uniform(0.2, 0.8) * (1.0 - top_p)
        probs = [top_p, split, 1.0 - top_p - split]
        rng.shuffle(probs)
        top = legs[probs.index(top_p)]
        yes = top if rng.random() < 0.4 else rng.choice([leg for leg in legs if leg != top])
        event = f"WX:DAILY_HIGH:{day.isoformat()}:NY"
        for leg, p in zip(legs, probs, strict=True):
            mid = rng.randint(20, 50)
            ticker = f"KXHIGHNY-{tag}-{leg}"
            db.cohort.append(_row(ticker, p, event=event, at=at, bid=mid - 1, ask=mid + 1))
            db.captures[ticker] = ["yes" if leg == yes else "no"]
    return db


def _reordered(db: _FakeDB, how: str) -> _FakeDB:
    """The same ledger, its rows returned in another order."""
    rows = list(db.cohort)
    if how == "reversed":
        rows.reverse()
    else:
        random.Random(how).shuffle(rows)
    return _FakeDB(cohort=rows, captures=dict(db.captures))


ORDERS = ["reversed", "shuffle-a", "shuffle-b"]


def _theta() -> tuple[str, dict[str, Any]]:
    predictor = wp.canonical_predictor(*THETA_AT_THE_MARGIN)
    return wp.predictor_digest(predictor), predictor


def _matrix(db: _FakeDB) -> dict[str, Any]:
    digest, predictor = _theta()
    matrix = wf.score_family_round(
        predictors={digest: predictor}, registered_at=REGISTERED_AT, as_of=AS_OF, db=db
    )
    assert isinstance(matrix, dict), matrix
    return matrix


def _bound(db: _FakeDB, *, via_matrix: bool) -> G.RoundBound:
    digest, _ = _theta()
    parsed = G.parse_matrix(_matrix(db))
    assert parsed is not None
    events = tuple(
        G.PairedEvent(key, base, ch, n_cells)
        for (key, base, n_cells), ch in zip(parsed.events, parsed.b_ch[digest], strict=True)
    )
    return G.round_lower_bound(
        events,
        parsed if via_matrix else None,
        digest=digest,
        k=1,
        spec=G.PAIRED_GATE_V1,
        family_tag=wp.FAMILY_TAG,
        round_at=AS_OF,
    )


@pytest.mark.parametrize("via_matrix", [True, False], ids=["maxstat", "bonferroni"])
@pytest.mark.parametrize("order", ORDERS)
def test_the_same_ledger_in_another_row_order_gets_the_same_bound(order, via_matrix) -> None:
    """THE RED: at the margin, the verdict flipped with the row order."""
    ledger = _ledger()
    ours = _bound(ledger, via_matrix=via_matrix)
    theirs = _bound(_reordered(ledger, order), via_matrix=via_matrix)
    assert ours.lb is not None and abs(ours.lb - G.PAIRED_GATE_V1.delta) < 5e-4, (
        "the fixture must sit at the margin, or this cannot catch a flipped verdict"
    )
    assert (theirs.lb, theirs.passed, theirs.method) == (ours.lb, ours.passed, ours.method)


@pytest.mark.parametrize("order", ORDERS)
def test_the_family_matrix_is_the_same_for_any_row_order(order) -> None:
    ledger = _ledger()
    ours = _matrix(ledger)
    assert _matrix(_reordered(ledger, order)) == ours
    assert [e[0] for e in ours["events"]] == sorted(e[0] for e in ours["events"])


def _window() -> dict[str, datetime]:
    return {
        "window_start": datetime(2026, 5, 1, tzinfo=UTC),
        "window_end": datetime.fromisoformat(AS_OF),
    }


@pytest.mark.parametrize("order", ORDERS)
def test_a_challengers_paired_record_is_the_same_for_any_row_order(order) -> None:
    """The Bonferroni path and the parity check read the challenger's OWN paired record,
    built from the same ``_challenger_events``."""
    _, predictor = _theta()
    registered = datetime.fromisoformat(REGISTERED_AT)

    def record(db: _FakeDB) -> list[list[Any]]:
        pop = wf.load_weather_fitness_rows(db, **_window())
        events, _, _ = wf._challenger_events(pop, registered)
        return [wf._paired_entry(predictor, key, rows)[0] for key, rows in events]

    ledger = _ledger()
    assert record(_reordered(ledger, order)) == record(ledger)


def test_control_the_event_set_digest_and_seed_were_already_order_free() -> None:
    """CONTROL (passes before and after the fix): the seed hashes the SORTED keys, so
    only the positions the indices land on moved. The fix changes no digest."""
    registered = datetime.fromisoformat(REGISTERED_AT)

    def keys(db: _FakeDB) -> list[str]:
        pop = wf.load_weather_fitness_rows(db, **_window())
        return [key for key, _ in wf._challenger_events(pop, registered)[0]]

    ledger = _ledger()
    ours, theirs = keys(ledger), keys(_reordered(ledger, "reversed"))
    assert G.event_set_sha256(ours) == G.event_set_sha256(theirs)
    seed = G.bootstrap_seed(wp.FAMILY_TAG, AS_OF, ours, G.PAIRED_GATE_V1)
    assert G.bootstrap_seed(wp.FAMILY_TAG, AS_OF, theirs, G.PAIRED_GATE_V1) == seed
