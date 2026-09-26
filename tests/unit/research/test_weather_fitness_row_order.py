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


# ── round 1 (#2381): the gate reads its inputs in key order too ────────────────────


def _record(db: _FakeDB, predictor: dict[str, Any]) -> dict[str, Any]:
    """A challenger's persisted paired record, built as the challenger round builds it."""
    pop = wf.load_weather_fitness_rows(db, **_window())
    events, _, _ = wf._challenger_events(pop, datetime.fromisoformat(REGISTERED_AT))
    return {"events": [wf._paired_entry(predictor, key, rows)[0] for key, rows in events]}


def _persisted_reversed(matrix: dict[str, Any]) -> dict[str, Any]:
    """The same matrix persisted in the opposite order: events and every row alike."""
    return {
        "events": list(reversed(matrix["events"])),
        "b_ch": {d: list(reversed(row)) for d, row in matrix["b_ch"].items()},
    }


def test_a_matrix_persisted_in_another_order_parses_to_the_same_matrix() -> None:
    """parse_matrix sorts the events and moves every Brier WITH its event."""
    digest, _ = _theta()
    matrix = _matrix(_ledger())
    shuffled = list(range(len(matrix["events"])))
    random.Random("persisted").shuffle(shuffled)
    persisted = {
        "events": [matrix["events"][i] for i in shuffled],
        "b_ch": {d: [row[i] for i in shuffled] for d, row in matrix["b_ch"].items()},
    }
    ours, theirs = G.parse_matrix(matrix), G.parse_matrix(persisted)
    assert ours is not None and theirs is not None
    assert theirs == ours
    by_key = dict(zip((e[0] for e in matrix["events"]), matrix["b_ch"][digest], strict=True))
    assert [by_key[e[0]] for e in theirs.events] == list(theirs.b_ch[digest]), "rows aligned"


def test_a_record_persisted_in_another_order_parses_to_the_same_record() -> None:
    _, predictor = _theta()
    record = _record(_ledger(), predictor)
    persisted = {"events": list(reversed(record["events"]))}
    ours, theirs = G.parse_paired(record), G.parse_paired(persisted)
    assert ours is not None and theirs == ours
    assert [e.key for e in theirs] == sorted(e.key for e in theirs)


@pytest.mark.parametrize("reversed_part", ["record", "matrix", "both"])
def test_inputs_persisted_in_row_order_get_the_bound_and_method_of_sorted_ones(
    reversed_part,
) -> None:
    """The gate itself must not trust the producer's order: a record or matrix written in
    row order (before #2381, or by a producer bypassing _challenger_events) is judged as
    if it were sorted."""
    digest, predictor = _theta()
    ledger = _ledger()
    record, matrix = _record(ledger, predictor), _matrix(ledger)

    def bound(rec: dict[str, Any], mat: dict[str, Any]) -> G.RoundBound:
        events = G.parse_paired(rec)
        assert events is not None
        return G.round_lower_bound(
            events, G.parse_matrix(mat), digest=digest, k=1, spec=G.PAIRED_GATE_V1,
            family_tag=wp.FAMILY_TAG, round_at=AS_OF,
        )  # fmt: skip

    ours = bound(record, matrix)
    theirs = bound(
        {"events": list(reversed(record["events"]))} if reversed_part != "matrix" else record,
        _persisted_reversed(matrix) if reversed_part != "record" else matrix,
    )
    assert ours.method == "maxstat"
    assert (theirs.method, theirs.lb, theirs.passed) == (ours.method, ours.lb, ours.passed)


_CITIES = {"NY": "KXHIGHNY", "CHI": "KXHIGHCHI", "MIA": "KXHIGHMIA", "DEN": "KXHIGHDEN"}


def _multicity_ledger(n_days: int = 30, seed: int = 11) -> _FakeDB:
    """Four cities a day, one pass per day covering all four, so several events share one
    ``predicted_at``. An order keyed on anything coarser than the event key (the pass
    time, say) leaves ties that the row order breaks."""
    rng = random.Random(seed)
    db = _FakeDB(cohort=[])
    first = datetime(2026, 5, 20, 12, 0, tzinfo=UTC)
    for i in range(n_days):
        at = first + timedelta(days=i)
        day = at.date()
        tag = f"26{_MON[day.month]}{day.day:02d}"
        for city, series in _CITIES.items():
            legs = ["B67.5", "B69.5", "T70"]
            top_p = rng.uniform(0.75, 0.9)
            split = rng.uniform(0.2, 0.8) * (1.0 - top_p)
            probs = [top_p, split, 1.0 - top_p - split]
            rng.shuffle(probs)
            top = legs[probs.index(top_p)]
            yes = top if rng.random() < 0.4 else rng.choice([x for x in legs if x != top])
            event = f"WX:DAILY_HIGH:{day.isoformat()}:{city}"
            for leg, p in zip(legs, probs, strict=True):
                mid = rng.randint(20, 50)
                ticker = f"{series}-{tag}-{leg}"
                db.cohort.append(_row(ticker, p, event=event, at=at, bid=mid - 1, ask=mid + 1))
                db.captures[ticker] = ["yes" if leg == yes else "no"]
    return db


def test_events_sharing_a_pass_time_are_still_in_key_order_with_one_bound() -> None:
    """A tie on predicted_at must not be broken by the row order. (Sorting by pass time
    survived the one-city ledger above, where every pass time is unique.)"""
    digest, predictor = _theta()
    ledger = _multicity_ledger()
    bounds, orders = set(), set()
    for how in ["as returned", *ORDERS, "shuffle-c"]:
        db = ledger if how == "as returned" else _reordered(ledger, how)
        record = G.parse_paired(_record(db, predictor))
        pop = wf.load_weather_fitness_rows(db, **_window())
        keys = [k for k, _ in wf._challenger_events(pop, datetime.fromisoformat(REGISTERED_AT))[0]]
        assert keys == sorted(keys)
        assert record is not None
        orders.add(tuple(keys))
        bounds.add(
            G.round_lower_bound(
                record, None, digest=digest, k=1, spec=G.PAIRED_GATE_V1,
                family_tag=wp.FAMILY_TAG, round_at=AS_OF,
            ).lb
        )  # fmt: skip
    assert len(orders) == 1 and len(bounds) == 1


def test_a_record_and_a_matrix_from_two_loads_keep_the_max_statistic() -> None:
    """The matrix and each challenger's record are SEPARATE loads of the ledger. When the
    two came back in different row orders, the parity check (element by element) failed
    and the gate fell back to Bonferroni over K, a materially lower bound. K = 2 here."""
    digest, predictor = _theta()
    other = wp.canonical_predictor(0.5, 0.0)
    family = {digest: predictor, wp.predictor_digest(other): other}
    ledger = _ledger()
    matrix = wf.score_family_round(
        predictors=family, registered_at=REGISTERED_AT, as_of=AS_OF, db=ledger
    )
    assert isinstance(matrix, dict) and len(matrix["b_ch"]) == 2
    record = G.parse_paired(_record(_reordered(ledger, "reversed"), predictor))
    assert record is not None
    bound = G.round_lower_bound(
        record, G.parse_matrix(matrix), digest=digest, k=2, spec=G.PAIRED_GATE_V1,
        family_tag=wp.FAMILY_TAG, round_at=AS_OF,
    )  # fmt: skip
    assert bound.method == "maxstat", bound.detail
