"""Weather tournament fitness scored on the venue's verdict, not our settler's.

The logic is driven here through a fake database. What the fake cannot see — the
SQL's own filters (record-only, quarantine, backtest, window, epoch) and the event-leg
prefix query — is pinned against real Postgres in
``tests/integration/test_remediate_weather_from_venue.py`` (the weather-fitness section),
because a double that ignores the query text cannot fail a dropped predicate.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.reality import determination_store as ds
from sibyl.research import weather_fitness as wf

AS_OF = "2026-09-24T00:00:00+00:00"
# 08:00 EDT on 2026-09-22 — before New York's 10:00 local cutoff (14:00Z).
MORNING = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
EVENT_NY = "WX:DAILY_HIGH:2026-09-22:NY"


def _row(cid, p, *, event=EVENT_NY, at=MORNING, side="yes", bid=None, ask=None):
    return {
        "contract_id": cid,
        "event_ticker": event,
        "predicted_at": at,
        "predicted_prob": p,
        "side": side,
        "quote_bid_cents": bid,
        "quote_ask_cents": ask,
    }


@dataclass
class _FakeDB:
    """Answers the three statements the scorer issues, keyed by statement IDENTITY.

    ``captures`` maps ticker -> list of usable venue_result strings (a ticker with two
    different strings is contradictory, exactly as ``_VERDICTS_FOR_TICKERS`` would
    aggregate it). ``also_captured`` are tickers with a capture row but no usable
    verdict. Filters the SQL applies are NOT reimplemented here — see module docstring.
    """

    cohort: list[dict[str, Any]]
    captures: dict[str, list[str]] = field(default_factory=dict)
    #: ticker -> the ``venue_settlement_value`` strings of its finalized ``scalar``
    #: captures (#2393), as ``final_scalar_values`` aggregates them.
    scalar_values: dict[str, list[str | None]] = field(default_factory=dict)
    also_captured: set[str] = field(default_factory=set)
    fail_verdicts: bool = False
    determined_since: dict[str, datetime] = field(default_factory=dict)
    #: ticker -> its latest capture at a REVIEW status (#2394); the verdict row says so
    reviewed_at: dict[str, datetime] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    cohort_params: tuple[Any, ...] | None = None

    def fetch_all_dicts(self, query, params=None):
        if query is wf._COHORT_SQL:
            self.calls.append("cohort")
            self.cohort_params = params
            return self.cohort
        if query is wf._EVENT_LEGS_SQL:
            self.calls.append("legs")
            (patterns,) = params
            prefixes = [p[: -len("-%")] for p in patterns]
            known = set(self.captures) | self.also_captured
            return [
                {"ticker": t}
                for t in sorted(known)
                if any(t.startswith(f"{pre}-") for pre in prefixes)
            ]
        if query is ds._VERDICTS_FOR_TICKERS:
            self.calls.append("verdicts")
            if self.fail_verdicts:
                raise RuntimeError("connection reset")
            _domain, keys = params
            # Finalized captures unless the ticker is in `determined_since` (#2325):
            # the query splits the verdicts by status and returns the first
            # determined capture time beside them (#2326).
            return [
                {
                    "ticker": t,
                    "final_verdicts": None
                    if t in self.determined_since
                    else sorted({v.lower() for v in self.captures[t]}),
                    "determined_verdicts": sorted({v.lower() for v in self.captures[t]})
                    if t in self.determined_since
                    else None,
                    "first_unfinalized_at": self.determined_since.get(t),
                    "final_scalar_values": None
                    if t in self.determined_since or t not in self.scalar_values
                    else list(dict.fromkeys(self.scalar_values[t])),
                    "last_review_at": self.reviewed_at.get(t),
                }
                for t in keys
                if t in self.captures
            ]
        raise AssertionError(f"unexpected statement: {query[:60]!r}")


def _score(db, **kw):
    return wf.score_round_for_weather_venue(
        challenger_name="weather_v2_baseline", as_of=AS_OF, db=db, **kw
    )


def _ladder(
    yes_leg: str, legs=("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5", "KXHIGHNY-26SEP22-T70")
) -> dict[str, list[str]]:
    return {t: ["yes" if t == yes_leg else "no"] for t in legs}


def _with_twin(db: _FakeDB) -> _FakeDB:
    """``db`` plus an identical copy of every 2026-09-22 row and capture on 2026-09-21.

    A round is scored only on two or more EVENTS (RSI PR-3a), so a test about one
    event's arithmetic scores it beside its twin. Two identical events score what one
    does — every hand-computed value stays the single event's — while
    ``n_observations`` is 2 and every count in the notes doubles."""
    assert all("-26SEP22-" in r["contract_id"] for r in db.cohort), "the twin shifts 09-22 only"

    def prev(ticker: str) -> str:
        return ticker.replace("-26SEP22-", "-26SEP21-")

    twin_rows = [
        {
            **r,
            "contract_id": prev(r["contract_id"]),
            "event_ticker": r["event_ticker"].replace(":2026-09-22:", ":2026-09-21:"),
            "predicted_at": r["predicted_at"] - timedelta(days=1),
        }
        for r in db.cohort
    ]
    return _FakeDB(
        cohort=db.cohort + twin_rows,
        captures={**db.captures, **{prev(t): v for t, v in db.captures.items()}},
        also_captured=db.also_captured | {prev(t) for t in db.also_captured},
        fail_verdicts=db.fail_verdicts,
        determined_since={
            **db.determined_since,
            **{prev(t): at for t, at in db.determined_since.items()},
        },
    )


def _event(
    day: int, prices: dict[str, float], yes: str, *, mids: dict[str, int] | None = None
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """One New York daily-high event on 2026-09-``day``: every leg in ``prices`` priced by
    one pre-cutoff pass and captured by the venue, ``yes`` its one YES leg. ``mids``
    quotes a leg at bid = mid - 1, ask = mid + 1 (cents)."""
    mids = mids or {}
    event, at = f"WX:DAILY_HIGH:2026-09-{day}:NY", MORNING + timedelta(days=day - 22)
    cohort = [
        _row(
            f"KXHIGHNY-26SEP{day}-{leg}",
            p,
            event=event,
            at=at,
            bid=mids[leg] - 1 if leg in mids else None,
            ask=mids[leg] + 1 if leg in mids else None,
        )
        for leg, p in prices.items()
    ]
    return cohort, {f"KXHIGHNY-26SEP{day}-{leg}": ["yes" if leg == yes else "no"] for leg in prices}


def _db_of(*events: tuple[list[dict[str, Any]], dict[str, list[str]]]) -> _FakeDB:
    db = _FakeDB(cohort=[])
    for cohort, captures in events:
        db.cohort += cohort
        db.captures.update(captures)
        # A capture map may carry the scalar captures' settlement values (#2393).
        db.scalar_values.update(getattr(captures, "scalar_values", {}))
    return db


# ── the label is the venue's ─────────────────────────────────────────────────────


def test_the_registry_scores_weather_on_the_venue_not_the_jsonl(tmp_path, monkeypatch):
    """CONTROL — fails on the jsonl scorer. The jsonl (our settler) says B69.5 YES; the
    venue says B67.5. With p=0.9 on B69.5 the jsonl reading scores it a hit (0.01),
    the venue reading a miss (0.81)."""
    from sibyl.research import tournament_registry as tr

    outcomes = tmp_path / "validator_outcomes.jsonl"
    outcomes.write_text(
        "\n".join(
            json.dumps(
                {
                    "domain": "weather",
                    "contract_id": cid,
                    "yes_prob": p,
                    "actual_outcome_yes": cid.endswith("B69.5"),
                    "settled_at": "2026-09-23T12:00:00+00:00",
                }
            )
            for cid, p in (("KXHIGHNY-26SEP22-B69.5", 0.9), ("KXHIGHNY-26SEP22-B67.5", 0.1))
        )
        + "\n"
    )
    two = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    db = _with_twin(
        _FakeDB(
            cohort=[_row("KXHIGHNY-26SEP22-B69.5", 0.9), _row("KXHIGHNY-26SEP22-B67.5", 0.1)],
            captures=_ladder("KXHIGHNY-26SEP22-B67.5", legs=two),
        )
    )
    import sibyl.db as sibyl_db

    monkeypatch.setattr(sibyl_db.SibylDatabase, "from_env", classmethod(lambda cls: db))
    tr.reset_registry()
    result = tr.get_scorer("weather")(
        {"challenger_name": "weather_v2_baseline", "outcomes_path": str(outcomes)}, AS_OF
    )
    assert result.ic == pytest.approx(1 - (0.81 + 0.81) / 2)
    assert "label=venue_determination" in result.notes


def test_a_clean_single_yes_event_scores_the_hand_computed_brier():
    """CONTROL that must pass on any correct implementation: the arithmetic itself."""
    db = _FakeDB(
        cohort=[
            _row("KXHIGHNY-26SEP22-B67.5", 0.2),
            _row("KXHIGHNY-26SEP22-B69.5", 0.7),
            _row("KXHIGHNY-26SEP22-T70", 0.1),
        ],
        captures=_ladder("KXHIGHNY-26SEP22-B69.5"),
    )
    r = _score(_with_twin(db))
    brier = (0.2**2 + 0.3**2 + 0.1**2) / 3
    assert r.ic == pytest.approx(1 - brier)
    assert r.n_observations == 2
    assert "n_events=2 n_legs=6 " in r.notes


# ── R2b: exactly one YES per event ───────────────────────────────────────────────


def test_an_event_with_two_venue_yes_is_excluded_and_counted():
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.5), _row("KXHIGHNY-26SEP22-B69.5", 0.5)],
        captures={
            "KXHIGHNY-26SEP22-B67.5": ["yes"],
            "KXHIGHNY-26SEP22-B69.5": ["yes"],
            "KXHIGHNY-26SEP22-T70": ["no"],
        },
    )
    r = _score(db)
    assert r.ic is None
    assert "event_not_exactly_one_yes=2" in r.notes


def test_an_event_with_no_known_yes_scores_its_yes_in_the_rest_cell():
    """Every known leg NO: the ladder is a partition with exactly one YES, so it is in a
    leg nothing recorded, at the mass the pass left for it (here 0: the full penalty).
    Before the G2 rest cell (ADR-026 amendment 2026-10-07) this event was excluded, and
    the omission that cost the forecast most went unscored."""
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.5), _row("KXHIGHNY-26SEP22-B69.5", 0.5)],
        captures={"KXHIGHNY-26SEP22-B67.5": ["no"], "KXHIGHNY-26SEP22-B69.5": ["no"]},
    )
    r = _score(_with_twin(db))
    assert r.n_observations == 2
    assert r.ic == pytest.approx(1 - (0.25 + 0.25 + 1.0) / 3)
    assert "missing_leg_events=2 missing_yes_events=2 " in r.notes
    assert "event_not_exactly_one_yes" not in r.notes


def test_a_leg_the_pass_did_not_price_is_scored_at_the_mass_the_pass_left_for_it():
    """The pass priced B67.5/B69.5 at 0.1/0.2; the venue's YES was T70, which it did not
    price (in production: no fresh two-sided quote). A partition's unpriced mass is
    1 - 0.3 = 0.7, scored as one YES cell: (0.7 - 1)^2. Round 2 scored AROUND the gap
    — 1 - (0.01 + 0.04)/2 = 0.975 — and the unpriced YES leg escaped its penalty
    (round 2 panel: Gemini, OpenAI, DeepSeek)."""
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.1), _row("KXHIGHNY-26SEP22-B69.5", 0.2)],
        captures=_ladder("KXHIGHNY-26SEP22-T70"),
    )
    r = _score(_with_twin(db))
    assert r.n_observations == 2
    assert r.ic == pytest.approx(1 - (0.01 + 0.04 + 0.09) / 3)
    assert "incomplete_pass_events=2 unpriced_legs=2 incoherent_passes=0" in r.notes
    assert "unfinalized_labels=0" in r.notes, "every label here is finalized"


@pytest.mark.parametrize(
    ("priced", "expected_brier"),
    [
        # Honest: T70 priced at 0.7.
        ({"B67.5": 0.1, "B69.5": 0.2, "T70": 0.7}, (0.01 + 0.04 + 0.09) / 3),
        # T70 declined, the rest left as it was: 0.7 is still the cell's mass.
        ({"B67.5": 0.1, "B69.5": 0.2}, (0.01 + 0.04 + 0.09) / 3),
        # T70 declined AND the priced legs renormalised to 1: the cell is 0.
        ({"B67.5": 1 / 3, "B69.5": 2 / 3}, ((1 / 3) ** 2 + (2 / 3) ** 2 + 1.0) / 3),
    ],
    ids=["priced-honestly", "declined-mass-left", "declined-renormalised"],
)
def test_declining_the_yes_leg_cannot_improve_the_score(priced, expected_brier):
    """The property the rest-of-ladder cell exists for: a pricer that stops pricing the
    leg it is unsure of scores no better than pricing it. The honest pass and the
    declined-but-unrenormalised pass score the SAME; renormalising scores worse."""
    db = _FakeDB(
        cohort=[_row(f"KXHIGHNY-26SEP22-{leg}", p) for leg, p in priced.items()],
        captures=_ladder("KXHIGHNY-26SEP22-T70"),
    )
    r = _score(_with_twin(db))
    assert r.ic == pytest.approx(1 - expected_brier)
    assert r.n_observations == 2


@pytest.mark.parametrize(
    ("declined", "yes_leg"),
    [("B67.5", "T70"), ("T70", "T70")],
    ids=["declines-a-NO-leg", "declines-the-YES-leg"],
)
def test_an_omitted_leg_scores_exactly_as_the_forecast_the_pass_implies(declined, yes_leg):
    """The invariant, not "declining never raises a realized score". Declining a leg and
    renormalising the rest is scored EXACTLY as pricing that leg at 0 outright — a NO
    leg declined that way can raise the realized score, but no more than the explicit
    forecast of 0 would (round 3 panel: OpenAI, DeepSeek)."""
    full = {"B67.5": 0.1, "B69.5": 0.2, "T70": 0.7}
    kept = {leg: p for leg, p in full.items() if leg != declined}
    total = sum(kept.values())
    renormalised = {leg: p / total for leg, p in kept.items()}
    explicit = {**renormalised, declined: 0.0}

    def ic(priced):
        db = _FakeDB(
            cohort=[_row(f"KXHIGHNY-26SEP22-{leg}", p) for leg, p in priced.items()],
            captures=_ladder(f"KXHIGHNY-26SEP22-{yes_leg}"),
        )
        scored = _score(_with_twin(db)).ic
        assert scored is not None, "an unscored round would make the equality vacuous"
        return scored

    assert ic(renormalised) == pytest.approx(ic(explicit))


def test_a_pass_summing_to_exactly_one_is_not_over_committed():
    """1.0 is the boundary, not a violation: the rest cell is 0 (still a cell of each
    event) and no incoherent pass is counted."""
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.5), _row("KXHIGHNY-26SEP22-B69.5", 0.5)],
        captures=_ladder("KXHIGHNY-26SEP22-B69.5"),
    )
    r = _score(_with_twin(db))
    assert r.n_observations == 2
    assert "n_legs=6 " in r.notes, "the rest cell is still a cell of each event"
    assert "incoherent_passes=0" in r.notes


def test_a_leg_priced_only_after_the_cutoff_is_still_a_leg_of_its_event():
    """priced_legs records every leg the cohort EVER priced for the event. A leg priced
    only in a post-cutoff pass, with no capture yet, keeps the event undecided —
    conservative, and documented, so pinned (round 3 panel: GLM)."""
    late = datetime(2026, 9, 22, 18, 0, tzinfo=UTC)
    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    db = _FakeDB(
        cohort=[
            _row(legs[0], 0.2),
            _row(legs[1], 0.8),
            _row("KXHIGHNY-26SEP22-T70", 0.0, at=late),
        ],
        captures=_ladder(legs[1], legs=legs),
    )
    r = _score(db)
    assert r.ic is None
    assert "event_undecided=2" in r.notes
    assert "after_forecast_cutoff=1" in r.notes


def test_two_unpriced_legs_are_one_cell_labelled_by_the_yes_among_them():
    """A 4-leg ladder priced on two legs: the merged cell carries 1 - 0.5 and is YES
    because T70 (unpriced) is the event's YES. Proper for the coarsened ladder; the
    residual (errors BETWEEN T70 and T71 are not charged) is stated in the module."""
    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    ladder = (*legs, "KXHIGHNY-26SEP22-T70", "KXHIGHNY-26SEP22-T71")
    db = _FakeDB(
        cohort=[_row(legs[0], 0.2), _row(legs[1], 0.3)],
        captures=_ladder("KXHIGHNY-26SEP22-T70", legs=ladder),
    )
    r = _score(_with_twin(db))
    assert r.n_observations == 2
    assert r.ic == pytest.approx(1 - (0.04 + 0.09 + 0.25) / 3)
    assert "incomplete_pass_events=2 unpriced_legs=4" in r.notes


def test_an_over_committed_pass_leaves_the_cell_at_zero_and_is_counted():
    """Priced legs summing above 1 leave no mass for the rest: clamped at 0, never a
    negative probability, and reported. Not seen on production (max 1.0000)."""
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.6), _row("KXHIGHNY-26SEP22-B69.5", 0.7)],
        captures=_ladder("KXHIGHNY-26SEP22-B69.5"),
    )
    r = _score(_with_twin(db))
    assert r.n_observations == 2
    assert r.ic == pytest.approx(1 - (0.36 + 0.09 + 0.0) / 3)
    assert "incoherent_passes=2" in r.notes


def test_the_market_rest_cell_is_one_minus_the_quoted_mids():
    """The market is scored on the same rows, so it gets a rest cell too: 1 - (0.1 +
    0.2) = 0.7 when every priced leg is quoted, and none when any is not — which, on
    the event rule, leaves the whole event out of the market figure."""
    db = _FakeDB(
        cohort=[
            _row("KXHIGHNY-26SEP22-B67.5", 0.1, bid=9, ask=11),
            _row("KXHIGHNY-26SEP22-B69.5", 0.2, bid=19, ask=21),
        ],
        captures=_ladder("KXHIGHNY-26SEP22-T70"),
    )
    r = _score(_with_twin(db))
    market = (0.1**2 + 0.2**2 + (0.7 - 1) ** 2) / 3
    assert f"market_brier={market:.4f} n_quoted_events=2" in r.notes

    db2 = _FakeDB(
        cohort=[
            _row("KXHIGHNY-26SEP22-B67.5", 0.1, bid=9, ask=11),
            _row("KXHIGHNY-26SEP22-B69.5", 0.2),
        ],
        captures=_ladder("KXHIGHNY-26SEP22-T70"),
    )
    r2 = _score(_with_twin(db2))
    assert "n_quoted_events=0" in r2.notes
    assert "market_brier" not in r2.notes

    # Overround: quoted mids can sum above 1 (0.55 + 0.55). The market's rest cell must
    # not be -0.1 — and it must not be 0 either: that was a clamp, a price no quote
    # carried (measured on 9 of 9 production rest cells, 2026-09-25). No residual means
    # no market price, so both (twin) events leave the market line entirely.
    db3 = _FakeDB(
        cohort=[
            _row("KXHIGHNY-26SEP22-B67.5", 0.1, bid=50, ask=60),
            _row("KXHIGHNY-26SEP22-B69.5", 0.2, bid=50, ask=60),
        ],
        captures=_ladder("KXHIGHNY-26SEP22-T70"),
    )
    r3 = _score(_with_twin(db3))
    assert "n_quoted_events=0" in r3.notes
    assert "market_brier" not in r3.notes
    assert r3.ic == pytest.approx(r.ic), "the market's rest cell never moves the model's score"


def test_the_incomplete_pass_counts_are_per_event_and_per_leg():
    """One event missing TWO legs beside one complete event: 1 incomplete event, 2
    unpriced legs — so neither count can be a per-event or per-row tally of the
    other."""
    ny = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    ny_ladder = (*ny, "KXHIGHNY-26SEP22-T70", "KXHIGHNY-26SEP22-T71")
    ev_chi = "WX:DAILY_HIGH:2026-09-22:CHI"
    chi = ("KXHIGHCHI-26SEP22-B70.5", "KXHIGHCHI-26SEP22-T71")
    db = _FakeDB(
        cohort=[
            _row(ny[0], 0.2),
            _row(ny[1], 0.7),
            _row(chi[0], 0.6, event=ev_chi),
            _row(chi[1], 0.4, event=ev_chi),
        ],
        captures={**_ladder(ny[1], legs=ny_ladder), **_ladder(chi[0], legs=chi)},
    )
    r = _score(db)
    assert "n_events=2 n_legs=5 " in r.notes, r.notes
    assert "incomplete_pass_events=1 unpriced_legs=2" in r.notes
    assert r.n_observations == 2, "one observation per event"
    assert r.n_tickers == 5, "two NY legs + one NY rest cell + two CHI legs"


def test_control_the_same_event_priced_in_full_is_scored():
    db = _FakeDB(
        cohort=[
            _row("KXHIGHNY-26SEP22-B67.5", 0.1),
            _row("KXHIGHNY-26SEP22-B69.5", 0.2),
            _row("KXHIGHNY-26SEP22-T70", 0.7),
        ],
        captures=_ladder("KXHIGHNY-26SEP22-T70"),
    )
    r = _score(_with_twin(db))
    assert r.n_observations == 2
    # Priced in full is a partition summing to 1. (Before the G2 rest cell this read
    # 0.6: a pass leaving 0.1 with every known leg priced is a MISSING leg, now a cell.)
    assert r.ic == pytest.approx(1 - (0.01 + 0.04 + 0.09) / 3)
    assert "incomplete_pass_events=0 unpriced_legs=0" in r.notes
    assert "missing_leg_events" not in r.notes


# ── undecided / contradictory / unreadable are never defaulted to NO ─────────────


def test_an_undecided_leg_excludes_its_event_never_reads_as_no():
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.9), _row("KXHIGHNY-26SEP22-B69.5", 0.1)],
        captures={"KXHIGHNY-26SEP22-B69.5": ["yes"]},  # B67.5 not yet ruled
    )
    r = _score(db)
    assert r.ic is None
    assert "event_undecided=2" in r.notes


def test_a_contradictory_leg_excludes_its_event():
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.9), _row("KXHIGHNY-26SEP22-B69.5", 0.1)],
        captures={
            "KXHIGHNY-26SEP22-B67.5": ["yes", "no"],
            "KXHIGHNY-26SEP22-B69.5": ["no"],
            "KXHIGHNY-26SEP22-T70": ["no"],
        },
    )
    assert "event_contradictory=2" in _score(db).notes


def test_a_leg_under_outcome_review_excludes_its_event_named():
    """#2394 (R4 B6): one leg under the venue's review, the other two clean: the event is
    not labelled from its pre-review verdicts, and the exclusion is named."""
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.9), _row("KXHIGHNY-26SEP22-B69.5", 0.1)],
        captures={
            "KXHIGHNY-26SEP22-B67.5": ["yes"],
            "KXHIGHNY-26SEP22-B69.5": ["no"],
            "KXHIGHNY-26SEP22-T70": ["no"],
        },
        reviewed_at={"KXHIGHNY-26SEP22-B67.5": datetime(2026, 9, 23, 21, tzinfo=UTC)},
    )
    notes = _score(db).notes
    assert "event_under_review=2" in notes
    assert "event_contradictory" not in notes and "event_undecided" not in notes


def test_a_review_on_an_unpriced_leg_excludes_its_whole_event_and_no_other():
    """#2394 panel G6: the cohort never priced T70, but the venue lists it, and a review
    on it still excludes the event (the event's LEGS are checked, not its priced rows).
    The two unrelated events score exactly what they score without that event."""
    review_at = datetime(2026, 9, 23, 21, tzinfo=UTC)
    ev20 = _event(20, {"B67.5": 0.2, "B69.5": 0.7, "T70": 0.1}, "B69.5")
    ev21 = _event(21, {"B67.5": 0.1, "B69.5": 0.2, "T70": 0.6}, "T70")
    cohort22, captures22 = _event(22, {"B67.5": 0.6, "B69.5": 0.3}, "B67.5")
    captures22["KXHIGHNY-26SEP22-T70"] = ["no"]  # listed and ruled, never priced

    def db(reviewed: dict[str, datetime]) -> _FakeDB:
        d = _db_of(ev20, ev21, (cohort22, captures22))
        d.reviewed_at = reviewed
        return d

    control = _score(db({}))
    assert "n_events=3 " in control.notes and "event_under_review" not in control.notes
    r = _score(db({"KXHIGHNY-26SEP22-T70": review_at}))
    assert "n_events=2 " in r.notes and "event_under_review=2" in r.notes, r.notes
    alone = _score(_db_of(ev20, ev21))
    assert r.ic == pytest.approx(alone.ic) and r.n_tickers == alone.n_tickers


@pytest.mark.parametrize(
    ("sibling", "prices", "named"),
    [
        (["yes", "no"], {}, "event_contradictory=2"),
        (["scalar"], {}, "event_unreadable=2"),
        (["scalar"], {"KXHIGHNY-26SEP22-B69.5": ["0.9900"]}, "venue_fractional_settle=2"),
    ],
    ids=["contradictory", "unreadable", "fractional"],
)
def test_a_review_outranks_a_broken_sibling_leg(sibling, prices, named):
    """#2394 panel G6: one leg under review, a sibling contradictory, unreadable or (B3,
    #2393) settled at a last fair price: the event is excluded as under review (the venue
    has not finished deciding it). The CONTROL without the review names the sibling's
    state, so the order is what moved."""
    captures = {
        "KXHIGHNY-26SEP22-B67.5": ["no"],
        "KXHIGHNY-26SEP22-B69.5": sibling,
        "KXHIGHNY-26SEP22-T70": ["no"],
    }
    cohort = [_row("KXHIGHNY-26SEP22-B67.5", 0.9), _row("KXHIGHNY-26SEP22-B69.5", 0.1)]
    control = _score(_FakeDB(cohort=cohort, captures=captures, scalar_values=prices)).notes
    assert named in control and "event_under_review" not in control
    reviewed = {"KXHIGHNY-26SEP22-B67.5": datetime(2026, 9, 23, 21, tzinfo=UTC)}
    notes = _score(
        _FakeDB(cohort=cohort, captures=captures, reviewed_at=reviewed, scalar_values=prices)
    ).notes
    assert "event_under_review=2" in notes
    assert named.split("=")[0] not in notes


def test_an_unreadable_leg_excludes_its_event():
    # "scalar" is the venue's own non-binary result: its enum is yes/no/scalar/'' and has
    # no "void" (this test used one). KXHIGHMIA-26APR11 settled two cells "scalar" at the
    # last fair price; see tests/unit/r4/test_r4_weather_settlement_branches.py (B3).
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.9), _row("KXHIGHNY-26SEP22-B69.5", 0.1)],
        captures={
            "KXHIGHNY-26SEP22-B67.5": ["scalar"],
            "KXHIGHNY-26SEP22-B69.5": ["yes"],
        },
    )
    assert "event_unreadable=2" in _score(db).notes


def test_a_failed_verdict_lookup_is_unscoreable_not_empty():
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.9), _row("KXHIGHNY-26SEP22-B69.5", 0.1)],
        captures=_ladder("KXHIGHNY-26SEP22-B69.5"),
        fail_verdicts=True,
    )
    r = _score(db)
    assert r.ic is None
    assert "lookup FAILED" in r.notes


# ── the probability convention fails closed ─────────────────────────────────────


def test_a_side_no_row_fails_the_round_closed():
    db = _FakeDB(
        cohort=[
            _row("KXHIGHNY-26SEP22-B67.5", 0.9),
            _row("KXHIGHNY-26SEP22-B69.5", 0.1, side="no"),
        ],
        captures=_ladder("KXHIGHNY-26SEP22-B69.5"),
    )
    r = _score(db)
    assert r.ic is None
    assert r.notes.startswith("FAIL-CLOSED probability convention")
    assert db.calls == ["cohort"], "nothing after the convention check may run"


@pytest.mark.parametrize("p", [-0.01, 1.01, float("nan"), None, True])
def test_a_probability_outside_the_unit_interval_is_excluded(p):
    db = _FakeDB(
        cohort=[
            _row("KXHIGHNY-26SEP22-B67.5", 0.2),
            _row("KXHIGHNY-26SEP22-B69.5", 0.7),
            _row("KXHIGHNY-26SEP22-T70", p),
        ],
        captures=_ladder("KXHIGHNY-26SEP22-B69.5"),
    )
    r = _score(_with_twin(db))
    assert "bad_probability=2" in r.notes
    # An invalid price is no price: T70 joins the rest cell at 1 - 0.9, a NO cell
    # here (B69.5 is the YES), rather than silently leaving the event.
    assert r.n_observations == 2
    assert r.ic == pytest.approx(1 - (0.04 + 0.09 + 0.01) / 3)
    assert "incomplete_pass_events=2 unpriced_legs=2" in r.notes


def test_an_invalid_price_on_an_uncaptured_leg_still_counts_as_a_leg():
    """T70 is priced NaN AND the venue has no capture for it yet, so neither the
    capture fetch nor the scored pass mentions it. Without carrying every PRICED leg
    into the ladder the event would be scored on B67.5/B69.5 alone."""
    db = _FakeDB(
        cohort=[
            _row("KXHIGHNY-26SEP22-B67.5", 0.2),
            _row("KXHIGHNY-26SEP22-B69.5", 0.7),
            _row("KXHIGHNY-26SEP22-T70", float("nan")),
        ],
        captures=_ladder(
            "KXHIGHNY-26SEP22-B69.5", legs=("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
        ),
    )
    r = _score(db)
    assert r.ic is None
    assert "event_undecided=2" in r.notes


# ── no look-ahead ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("at", "kept"),
    [
        # New York is EDT (UTC-4) on 2026-09-22, so the 10:00 local cutoff is 14:00Z.
        (datetime(2026, 9, 22, 13, 59, 59, tzinfo=UTC), True),
        (datetime(2026, 9, 22, 14, 0, 0, tzinfo=UTC), False),
    ],
)
def test_the_forecast_cutoff_is_ten_local_both_sides(at, kept):
    """Two-sided: a cutoff moved LATER admits the 14:00Z pass, moved EARLIER drops the
    13:59:59Z one. Also proves the compact ``NY`` resolves to a timezone at all
    (``city_timezone`` is keyed ``NYC``; without ``normalize_city`` every NY row would
    land in ``no_station_timezone``)."""
    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    db = _FakeDB(
        cohort=[_row(legs[0], 0.2, at=at), _row(legs[1], 0.7, at=at)],
        captures=_ladder(legs[1], legs=legs),
    )
    r = _score(_with_twin(db))
    if kept:
        assert r.n_observations == 2, r.notes
    else:
        assert r.ic is None
        assert "after_forecast_cutoff=4" in r.notes


def test_a_city_with_no_station_timezone_is_excluded_not_guessed():
    db = _FakeDB(cohort=[_row("KXHIGHZZZ-26SEP22-B1.5", 0.5, event="WX:DAILY_HIGH:2026-09-22:ZZZ")])
    assert "no_station_timezone=1" in _score(db).notes


def test_an_unparseable_event_key_is_excluded():
    db = _FakeDB(cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.5, event="KXHIGHNY-26SEP22")])
    assert "unparseable_event=1" in _score(db).notes


# ── one pass per event ──────────────────────────────────────────────────────────


def test_only_the_latest_pre_cutoff_pass_of_an_event_is_scored():
    early, late = MORNING - timedelta(hours=6), MORNING
    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    db = _FakeDB(
        cohort=[
            _row(legs[0], 0.9, at=early),
            _row(legs[1], 0.1, at=early),
            _row(legs[0], 0.3, at=late),
            _row(legs[1], 0.7, at=late),
        ],
        captures=_ladder(legs[1], legs=legs),
    )
    r = _score(_with_twin(db))
    assert r.n_observations == 2
    # The LATE pass (0.3, 0.7) scores (0.09 + 0.09)/2; the early one (0.9, 0.1) would
    # score (0.81 + 0.81)/2. Each pass sums to 1: a complete ladder.
    assert r.ic == pytest.approx(1 - (0.09 + 0.09) / 2), "did not score the LATE pass"
    assert "superseded_pass=4" in r.notes


def test_a_duplicate_leg_in_one_pass_is_scored_once():
    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    db = _FakeDB(
        cohort=[_row(legs[0], 0.3), _row(legs[0], 0.3), _row(legs[1], 0.7)],
        captures=_ladder(legs[1], legs=legs),
    )
    r = _score(_with_twin(db))
    assert r.n_observations == 2
    assert "n_legs=4 " in r.notes, "two legs per event, the duplicate dropped"
    assert "duplicate_leg=2" in r.notes


def test_an_event_key_spanning_two_venue_events_is_excluded():
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.2), _row("KXHIGHNY-26SEP23-B69.5", 0.7)],
        captures=_ladder("KXHIGHNY-26SEP22-B67.5"),
    )
    assert "event_spans_venue_events=2" in _score(db).notes


# ── the notes carry the references that say whether beating the incumbent means anything ─


def test_notes_report_market_and_base_rate_brier():
    # The base rate is the event-weighted YES rate from the LABELS. A base rate computed
    # from the predictions instead must not survive. Every complete ladder's predictions
    # average 1/K, its label rate (an earlier version priced a ladder at 0.6 in total to
    # split them; since the G2 rest cell that pass has a missing leg and a 4th cell), so
    # the two events differ in K: the labels give (1/2 + 1/4) / 2 = 0.375, the pooled
    # predictions 2/6 = 1/3.
    # The market is scored per EVENT: the 09-22 event leaves B69.5 unquoted, so it is
    # out of the market figure (09-21 alone), and still in the model's score.
    db = _db_of(
        _event(22, {"B67.5": 0.3, "B69.5": 0.7}, "B69.5", mids={"B67.5": 10}),
        _event(
            21,
            {"B65.5": 0.1, "B67.5": 0.2, "B69.5": 0.6, "T70": 0.1},
            "B69.5",
            mids={"B65.5": 10, "B67.5": 20, "B69.5": 60, "T70": 10},
        ),
    )
    r = _score(db)
    market = (0.10**2 + 0.20**2 + 0.40**2 + 0.10**2) / 4
    base = 0.375
    base_rate = (
        ((base - 0) ** 2 + (base - 1) ** 2) / 2 + ((base - 0) ** 2 * 3 + (base - 1) ** 2) / 4
    ) / 2
    assert f"market_brier={market:.4f} n_quoted_events=1" in r.notes
    assert f"base_rate_brier={base_rate:.4f}" in r.notes
    assert r.n_observations == 2, "a missing quote must not drop an event from the model's score"
    assert r.ic == pytest.approx(1 - ((0.09 + 0.09) / 2 + (0.01 + 0.04 + 0.16 + 0.01) / 4) / 2)


def test_a_single_scoreable_row_is_insufficient_not_a_score():
    """One leg is not a round: Brier over n=1 is a single squared error and pred_std is
    zero by construction. The threshold is two EVENTS, pinned from below here and by
    the one six-leg event below, and from above by every two-event test in this file."""
    one = "KXHIGHNY-26SEP22-B67.5"
    # A one-leg ladder priced at 1: complete, so no rest cell joins it.
    db = _FakeDB(cohort=[_row(one, 1.0)], captures=_ladder(one, legs=(one,)))
    r = _score(db)
    assert r.ic is None
    assert "n_events=1 n_legs=1 (insufficient)" in r.notes


# ── the new epoch does not inherit the discredited rounds ─────────────────────────


def test_legacy_jsonl_rounds_do_not_set_the_weather_bar(tmp_path, monkeypatch):
    """CONTROL — fails on the old state path. The legacy file holds rounds scored on our
    settler's labels; the weather tournament must not read them as its baseline."""
    from sibyl.research.tournament import WeatherTournament

    monkeypatch.chdir(tmp_path)
    legacy = tmp_path / "data" / "research" / "tournament_state_weather.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        json.dumps(
            {
                "challengers": {
                    "weather_v2_baseline": {
                        "name": "weather_v2_baseline",
                        "parent_model_id": "weather_v2",
                    }
                },
                "rounds": [
                    {
                        "challenger_name": "weather_v2_baseline",
                        "round_at": "2026-09-21T00:00:00+00:00",
                        "ic": 0.70,
                        "n_observations": 100,
                        "n_tickers": 100,
                    }
                ],
            }
        )
    )
    t = WeatherTournament()
    assert t.state_path.name == "tournament_state_weather_venue_v3.json"
    assert t._measured_baseline_ic() is None


@pytest.mark.parametrize("old", ["v1", "v2"])
def test_rounds_in_an_older_epoch_file_do_not_set_the_bar(tmp_path, monkeypatch, old):
    """NEW STATE EPOCH (RSI PR-3a, then PR-3b). Any round in the v1 file was scored on the
    cell-mean rule, and the v2 file's rounds were judged under v2 and carry no family
    matrix. ``_measured_baseline_ic`` and ``aggregate_rounds`` average every round in the
    state, so reading either would mix them into v3's bar. Resolved through the
    registry, as the weekly round and the seed script resolve it."""
    from sibyl.research import tournament_registry as tr

    monkeypatch.chdir(tmp_path)
    v1 = tmp_path / "data" / "research" / f"tournament_state_weather_venue_{old}.json"
    v1.parent.mkdir(parents=True)
    v1.write_text(
        json.dumps(
            {
                "challengers": {
                    "weather_v2_baseline": {
                        "name": "weather_v2_baseline",
                        "parent_model_id": "weather_v2",
                    }
                },
                "rounds": [
                    {
                        "challenger_name": "weather_v2_baseline",
                        "round_at": "2026-09-21T00:00:00+00:00",
                        "ic": 0.8027,
                        "n_observations": 63,
                        "n_tickers": 63,
                    }
                ],
            }
        )
    )
    tr.reset_registry()
    try:
        t = tr.get_tournament("weather")
        assert t.state_path == Path("data/research/tournament_state_weather_venue_v3.json")
        assert t._measured_baseline_ic() is None
        assert t.state.challengers == {}, "the baseline is re-seeded into v3, not inherited"
    finally:
        tr.reset_registry()


def test_state_path_goldens_only_weather_moves(tmp_path, monkeypatch):
    """Goldens for every domain's state file, from ``default_state_path`` AND from the
    registry's instances: weather moves to the v3 epoch, and no other domain moves."""
    from sibyl.research import tournament_registry as tr
    from sibyl.research.tournament import default_state_path

    golden = {
        "equities": "data/research/tournament_state.json",
        "crypto": "data/research/tournament_state_crypto.json",
        "nfl": "data/research/tournament_state_nfl.json",
        "mlb": "data/research/tournament_state_mlb.json",
        "nhl": "data/research/tournament_state_nhl.json",
        "weather": "data/research/tournament_state_weather_venue_v3.json",
        "economics": "data/research/tournament_state_economics.json",
        "futures": "data/research/tournament_state_futures.json",
        "commodity": "data/research/tournament_state_commodity.json",
        "options": "data/research/tournament_state_options.json",
        "options_python": "data/research/tournament_state_options_python.json",
    }
    assert set(golden) >= tr.SUPPORTED_DOMAINS
    assert {d: str(default_state_path(d)) for d in golden} == golden
    monkeypatch.chdir(tmp_path)
    tr.reset_registry()
    try:
        resolved = {d: str(tr.get_tournament(d).state_path) for d in sorted(tr.SUPPORTED_DOMAINS)}
    finally:
        tr.reset_registry()
    assert resolved == {d: golden[d] for d in tr.SUPPORTED_DOMAINS}


# ── round-1 survivors (2026-09-24): each of these edits passed the whole suite ────


@pytest.mark.parametrize(
    ("waited", "scored"),
    [(timedelta(hours=23), False), (timedelta(hours=24), True)],
    ids=["within-the-cap-not-a-label", "at-the-cap-a-label"],
)
def test_a_determined_only_leg_is_a_label_only_once_a_settler_could_take_it(waited, scored):
    """The ONE finality policy (#2325), as of the window end: a leg whose verdict the
    venue has only DETERMINED is not a label until 24h after its first capture —
    scoring it sooner would label with a verdict the settler is still waiting on."""
    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    as_of = datetime.fromisoformat(AS_OF)
    db = _FakeDB(
        cohort=[_row(legs[0], 0.2), _row(legs[1], 0.7)],
        captures=_ladder(legs[1], legs=legs),
        determined_since={legs[0]: as_of - waited},
    )
    r = _score(_with_twin(db))
    if scored:
        assert r.n_observations == 2
        # Visible when used: the round says how many labels came through the fallback
        # (one per event here).
        assert "unfinalized_labels=2" in r.notes, r.notes
    else:
        assert r.ic is None
        assert "event_undecided=4" in r.notes


def test_an_undecided_leg_the_cohort_never_priced_excludes_its_event():
    """A captured T71 the venue has not ruled on. The old check asked only whether the
    COHORT's rows were decided, so a partition with an unruled leg could still read as
    exactly-one-YES. Every leg of the ladder must be decided."""
    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5", "KXHIGHNY-26SEP22-T70")
    db = _FakeDB(
        cohort=[_row(legs[0], 0.1), _row(legs[1], 0.8), _row(legs[2], 0.1)],
        captures=_ladder(legs[1], legs=legs),
        also_captured={"KXHIGHNY-26SEP22-T71"},
    )
    r = _score(db)
    assert r.ic is None
    assert "event_undecided=3" in r.notes


def test_the_cutoff_is_each_stations_own_ten_oclock():
    """Denver is MDT (UTC-6) on 2026-09-22: its cutoff is 16:00Z, New York's 14:00Z.
    A 15:59:59Z pass is a forecast in Denver and a leak in New York, so computing
    every city's cutoff in one zone cannot pass this."""
    ev = "WX:DAILY_HIGH:2026-09-22:DEN"
    legs = ("KXHIGHDEN-26SEP22-B81.5", "KXHIGHDEN-26SEP22-B83.5")
    kept = datetime(2026, 9, 22, 15, 59, 59, tzinfo=UTC)
    dropped = datetime(2026, 9, 22, 16, 0, 0, tzinfo=UTC)
    for at, expect_kept in ((kept, True), (dropped, False)):
        db = _FakeDB(
            cohort=[_row(legs[0], 0.2, event=ev, at=at), _row(legs[1], 0.7, event=ev, at=at)],
            captures=_ladder(legs[1], legs=legs),
        )
        r = _score(_with_twin(db))
        if expect_kept:
            assert r.n_observations == 2, r.notes
        else:
            assert "after_forecast_cutoff=4" in r.notes


def test_a_daily_low_key_is_refused_not_scored_under_a_high_cutoff():
    """A low falls near dawn, so a 10:00 cutoff would admit it already observed."""
    db = _FakeDB(cohort=[_row("KXLOWNY-26SEP22-B55.5", 0.5, event="WX:DAILY_LOW:2026-09-22:NY")])
    assert "unparseable_event=1" in _score(db).notes


def test_the_window_is_the_one_asked_for():
    db = _FakeDB(cohort=[])
    r = _score(db, window_days=7)
    as_of = datetime.fromisoformat(AS_OF)
    assert db.cohort_params[1] == as_of - timedelta(days=7)
    assert db.cohort_params[2] == as_of
    assert f"window=[{(as_of - timedelta(days=7)).isoformat()}," in r.notes


@pytest.mark.parametrize(
    ("bid", "ask"),
    [(60, 40), (-1, 10), (90, 101)],
    ids=["crossed", "negative-bid", "ask-over-100"],
)
def test_an_impossible_quote_is_left_out_of_the_market_figure(bid, ask):
    """The market Brier is a published reference; an impossible quote must not become a
    probability in it. The model's own score is unaffected. On the event rule the
    09-22 event, one of whose legs has no usable quote, leaves the market figure
    whole; the fully quoted 09-21 event is the figure: (0.1^2 + 0.3^2) / 2."""
    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    db = _db_of(
        (
            [_row(legs[0], 0.3, bid=9, ask=11), _row(legs[1], 0.7, bid=bid, ask=ask)],
            _ladder(legs[1], legs=legs),
        ),
        _event(21, {"B67.5": 0.3, "B69.5": 0.7}, "B69.5", mids={"B67.5": 10, "B69.5": 70}),
    )
    r = _score(db)
    assert r.n_observations == 2
    assert r.ic == pytest.approx(1 - (0.09 + 0.09) / 2)
    assert f"market_brier={(0.10**2 + 0.30**2) / 2:.4f} n_quoted_events=1" in r.notes


@pytest.mark.parametrize(
    ("bid", "ask", "mid"),
    [(45, 55, 0.5), (0, 0, 0.0), (100, 100, 1.0), (19, 21, 0.2), (37, 38, 0.375)],
    ids=["even", "floor", "ceiling", "tenth", "half-cent"],
)
def test_the_yes_mid_is_exact(bid, ask, mid):
    """EXACT, with no tolerance: `(bid + ask) / 200` on the half-cent grid.
    `(b + a) / 200.0 + 1e-6` passed every test before this one (#2334 r3, DeepSeek),
    and PR-3a's rest-cell residual is taken on that grid, so the mid must BE the grid
    value. Compared with ==, never approx."""
    assert wf._yes_mid(bid, ask) == mid


@pytest.mark.parametrize(
    ("bid", "ask"),
    [(55, 45), (-1, 10), (10, 101), (None, 50), (50, None)],
    ids=["crossed", "negative", "over-100", "no-bid", "no-ask"],
)
def test_an_invalid_quote_has_no_mid(bid, ask):
    assert wf._yes_mid(bid, ask) is None


@pytest.mark.parametrize(
    ("spec", "scored"),
    [
        ({"challenger_name": "weather_v2_baseline"}, True),
        # An explicit role wins over the name, in both directions.
        ({"challenger_name": "weather_incumbent", "role": "baseline"}, True),
        ({"challenger_name": "weather_x_baseline", "role": "challenger"}, False),
        ({"challenger_name": "weather_challenger_a"}, False),
    ],
    ids=["baseline-by-suffix", "baseline-by-role", "role-overrides-suffix", "challenger"],
)
def test_only_the_baseline_is_scored(monkeypatch, spec, scored):
    """The scorer reads only the incumbent's predictions. So a challenger with no
    predictor gets no number, rather than the incumbent's number under its own name:
    that would be a measurement of a model that never ran. (A challenger WITH a
    registered predictor is scored as its transform of these rows; see
    test_weather_challenger.py.) (Round 2 of the #2321 panel said a
    challenger carrying the incumbent's ic 0.8027 would have "led" the 0.80 fallback;
    it would not have — a lead needs ic > bar + 0.003 = 0.803 — and weather has no
    static fallback since weather-venue-bar-v1; see test_weather_promotion_bar.py.)"""
    from sibyl.research import tournament_registry as tr

    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    db = _with_twin(
        _FakeDB(
            cohort=[_row(legs[0], 0.3), _row(legs[1], 0.7)],
            captures=_ladder(legs[1], legs=legs),
        )
    )
    import sibyl.db as sibyl_db

    monkeypatch.setattr(sibyl_db.SibylDatabase, "from_env", classmethod(lambda cls: db))
    tr.reset_registry()
    r = tr.get_scorer("weather")(spec, AS_OF)
    assert r.challenger_name == spec["challenger_name"]
    if scored:
        assert r.ic == pytest.approx(1 - (0.09 + 0.09) / 2)
        assert "scored=weather_baseline" in r.notes
    else:
        assert r.ic is None
        assert r.n_observations == 0
        assert r.n_tickers == 0
        assert r.notes == (
            "not scored: this weather challenger has no predictor, so it cannot run; the "
            "only predictions available are the incumbent's (register an executable "
            "challenger with weather_predictor.register_weather_challenger)"
        )
        assert db.calls == [], "an unscored challenger must not read the ledger"


# ── RSI PR-3a: each event counts once (weather-venue-bar-v2) ─────────────────────
#
# Each test in this section fails on 1c9bdcadc (the cell-mean rule, n_observations =
# cells) and passes on the event rule.

SIX = ("T62", "B62.5", "B64.5", "B66.5", "B68.5", "T69")


def _six_leg_event(day: int) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """Six legs priced 1/6 each, B64.5 the venue's YES."""
    return _event(day, dict.fromkeys(SIX, 1 / 6), "B64.5")


def test_control_two_events_of_six_legs_are_two_observations():
    """The RSI plan's CONTROL. A daily-high ladder is a partition — one outcome per
    event — so its six legs are one observation: two events are 2, not the 12 the
    cell-mean rule reported."""
    r = _score(_db_of(_six_leg_event(22), _six_leg_event(21)))
    assert r.n_observations == 2
    assert r.n_tickers == 12, "n_tickers still counts cells"
    assert "n_events=2 n_legs=12 " in r.notes
    # Five NO cells at (1/6)^2 and the YES cell at (5/6)^2, the same in both events.
    assert r.ic == pytest.approx(1 - (5 * (1 / 6) ** 2 + (5 / 6) ** 2) / 6)
    # Prediction dispersion stays over cells: one distinct price across 12 cells.
    assert r.pred_std == pytest.approx(0.0)
    assert r.pred_distinct_frac == pytest.approx(1 / 12)


def test_one_event_of_six_legs_is_unscored():
    """``n < 2`` counts EVENTS. Six legs of one event are one observation; the cell-mean
    rule scored this round with n=6."""
    r = _score(_db_of(_six_leg_event(22)))
    assert r.ic is None
    assert r.n_observations == 0
    assert "n_events=1 n_legs=6 (insufficient)" in r.notes


def _uniform_error_event(
    day: int, legs: tuple[str, ...], err: float
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """Every cell errs by ``err``: the YES leg (the first) priced ``1 - err``, each NO leg
    ``err``. Uniform per-cell error forces the prices to sum above 1; with every leg
    priced there is no rest cell, and nothing else in the scorer reads the sum."""
    return _event(day, {leg: 1 - err if leg == legs[0] else err for leg in legs}, legs[0])


def test_a_six_cell_and_a_five_cell_event_weigh_the_same():
    """Equal weight. Every cell of the 6-cell event errs by 0.2 (squared 0.04), every cell
    of the 5-cell event by 0.1 (0.01): each event contributes its mean cell Brier at
    weight 1/2, so B = (0.04 + 0.01) / 2 = 0.025. The cell mean weighted the 6-cell event
    6/11: (6*0.04 + 5*0.01) / 11 = 0.026364. Swapping the two errors moves the cell mean
    to (6*0.01 + 5*0.04) / 11 = 0.023636 and must not move B. (A fully priced 5-leg
    ladder is five cells, as is a 6-leg ladder with two legs in its rest cell.)"""
    five = SIX[:5]
    a = _score(_db_of(_uniform_error_event(22, SIX, 0.2), _uniform_error_event(21, five, 0.1)))
    b = _score(_db_of(_uniform_error_event(22, SIX, 0.1), _uniform_error_event(21, five, 0.2)))
    assert a.ic == pytest.approx(1 - 0.025)
    assert b.ic == pytest.approx(1 - 0.025)
    assert "n_events=2 n_legs=11 " in a.notes


def test_the_event_rule_is_pinned_for_model_market_and_base_rate():
    """Scale pin on a production-shaped fixture where the cell mean and the event rule
    differ. 09-22: a six-leg ladder priced in full, YES B64.5. 09-21: the same ladder
    priced on B64.5 and B66.5 only, so its other four legs are one rest cell (3 cells),
    YES B66.5.

    Model   09-22: .05 .15 [.40] .25 .10 .05 -> .0025+.0225+.36+.0625+.01+.0025 = .46 / 6
            09-21: .30 [.50] rest .20        -> .09+.25+.04 = .38 / 3
            B = (.46/6 + .38/3) / 2 = .1016667         (cell mean .84/9 = .0933333)
    Market  09-22: .05 .10 [.60] .15 .05 .05 -> .0025+.01+.16+.0225+.0025+.0025 = .20 / 6
            09-21: .20 [.60] rest .20        -> .04+.16+.04 = .24 / 3
            B = (.20/6 + .24/3) / 2 = .0566667 -> 0.0567  (cell mean .44/9 -> 0.0489)
    Base    the event-weighted YES rate (1/6 + 1/3) / 2 = .25:
            09-22: (5 * .0625 + .5625) / 6 = .1458333; 09-21: (2 * .0625 + .5625) / 3 = .2291667
            B = .1875 -> 0.1875  (the cell YES rate 2/9: 0.1728 on the cell mean, 0.1883 on B)
    """
    full = {"T62": 0.05, "B62.5": 0.15, "B64.5": 0.40, "B66.5": 0.25, "B68.5": 0.10, "T69": 0.05}
    full_mids = {"T62": 5, "B62.5": 10, "B64.5": 60, "B66.5": 15, "B68.5": 5, "T69": 5}
    part_cohort, _ = _event(
        21, {"B64.5": 0.30, "B66.5": 0.50}, "B66.5", mids={"B64.5": 20, "B66.5": 60}
    )
    ladder_21 = _ladder(
        "KXHIGHNY-26SEP21-B66.5", legs=tuple(f"KXHIGHNY-26SEP21-{leg}" for leg in SIX)
    )
    r = _score(_db_of(_event(22, full, "B64.5", mids=full_mids), (part_cohort, ladder_21)))
    assert r.ic == pytest.approx(1 - (0.46 / 6 + 0.38 / 3) / 2)
    assert " brier=0.1017 " in r.notes
    assert " market_brier=0.0567 n_quoted_events=2 " in r.notes
    assert " base_rate_brier=0.1875 " in r.notes
    assert r.n_observations == 2
    assert "n_events=2 n_legs=9 " in r.notes
    assert "incomplete_pass_events=1 unpriced_legs=4" in r.notes
    # pred_std is dispersion OVER CELLS, the 9 values priced (the rest cell is 1 - .80).
    # The independent sweep's W23 changed its denominator to n_events and survived: every
    # other fixture has zero dispersion, where any denominator gives 0.
    cells = [0.05, 0.15, 0.40, 0.25, 0.10, 0.05, 0.30, 0.50, 0.20]
    mean = sum(cells) / len(cells)
    assert r.pred_std == pytest.approx(math.sqrt(sum((q - mean) ** 2 for q in cells) / 9))


def test_a_rest_cell_the_market_leaves_no_mass_for_is_not_a_quote():
    """Touch mids over-round, so an incomplete event's priced mids often sum to >= 1
    (measured 2026-09-25 01:56Z: 9 of 9 rest cells, 1.000-1.065). The old clamp scored
    the market's rest cell at exactly 0 — a price no quote carried (sibyl-0c, RSI PR-4
    design). With no residual mass the market has no price for the rest cell, so the
    event is not fully quoted and leaves the market line; the complete event's
    market Brier is (.0025+.01+.16+.0225+.0025+.0025)/6 = .0333. The same event quoted to
    leave a residual (.20, above) stays in — that case is the control."""
    full = {"T62": 0.05, "B62.5": 0.15, "B64.5": 0.40, "B66.5": 0.25, "B68.5": 0.10, "T69": 0.05}
    full_mids = {"T62": 5, "B62.5": 10, "B64.5": 60, "B66.5": 15, "B68.5": 5, "T69": 5}
    over_rounded, _ = _event(
        21, {"B64.5": 0.30, "B66.5": 0.50}, "B66.5", mids={"B64.5": 45, "B66.5": 58}
    )
    ladder_21 = _ladder(
        "KXHIGHNY-26SEP21-B66.5", legs=tuple(f"KXHIGHNY-26SEP21-{leg}" for leg in SIX)
    )
    r = _score(_db_of(_event(22, full, "B64.5", mids=full_mids), (over_rounded, ladder_21)))
    assert " market_brier=0.0333 n_quoted_events=1 " in r.notes
    assert r.n_observations == 2, "the model is still scored on both events"


@pytest.mark.parametrize(
    ("quotes", "in_market"),
    [
        # 0.45 + 0.55 is exactly 1, in float too: no residual, so no market price.
        ({"B64.5": (45, 45), "B66.5": (55, 55)}, False),
        # 0.01 + 0.29 + 0.70 is exactly 1 in cents but 0.9999999999999999 as a float sum.
        # The 1.1e-16 "residual" is noise, not a price (panel PR-3a r1, OpenAI).
        ({"B62.5": (1, 1), "B64.5": (29, 29), "B66.5": (70, 70)}, False),
        # CONTROL, the other side of the boundary: the smallest residual a quote can
        # leave is half a cent (0.45 + (54 + 55) / 200 = 0.995), and it IS a price.
        ({"B64.5": (45, 45), "B66.5": (54, 55)}, True),
    ],
    ids=["exactly-one", "exactly-one-float-noise", "half-cent-residual"],
)
def test_the_market_residual_is_taken_on_the_half_cent_grid(quotes, in_market):
    """The market's rest cell is priced only when the quoted mids leave mass, measured on
    the half-cent grid every mid lies on (``(bid + ask) / 200``), not in float."""
    full = {"T62": 0.05, "B62.5": 0.15, "B64.5": 0.40, "B66.5": 0.25, "B68.5": 0.10, "T69": 0.05}
    full_mids = {"T62": 5, "B62.5": 10, "B64.5": 60, "B66.5": 15, "B68.5": 5, "T69": 5}
    at, event = MORNING - timedelta(days=1), "WX:DAILY_HIGH:2026-09-21:NY"
    incomplete = [
        _row(f"KXHIGHNY-26SEP21-{leg}", 0.2, event=event, at=at, bid=b, ask=a)
        for leg, (b, a) in quotes.items()
    ]
    ladder_21 = _ladder(
        "KXHIGHNY-26SEP21-B66.5", legs=tuple(f"KXHIGHNY-26SEP21-{leg}" for leg in SIX)
    )
    r = _score(_db_of(_event(22, full, "B64.5", mids=full_mids), (incomplete, ladder_21)))
    assert r.n_observations == 2
    if not in_market:
        assert " market_brier=0.0333 n_quoted_events=1 " in r.notes
        return
    # The complete 09-22 event's 0.2/6, beside the 09-21 event's three cells: B64.5 at
    # 0.45 (NO), B66.5 at 0.545 (YES) and the rest cell at 0.005 (NO).
    event_21 = (0.45**2 + (0.545 - 1) ** 2 + 0.005**2) / 3
    assert f" market_brier={(0.2 / 6 + event_21) / 2:.4f} n_quoted_events=2 " in r.notes


@pytest.mark.parametrize(
    ("quotes", "rest"),
    [
        ([(45, 45), (54, 55)], 0.005),  # the smallest residual a quote can leave
        ([(19, 21), (29, 31)], 0.5),
        ([(45, 45), (55, 55)], None),  # exactly 1
        ([(1, 1), (29, 29), (70, 70)], None),  # exactly 1; 0.9999999999999999 as a float sum
        ([(50, 60), (50, 60)], None),  # over-rounded
        ([(45, 45), None], None),  # one priced leg unquoted: no market price at all
    ],
    ids=["half-cent", "half", "exactly-one", "float-noise", "overround", "unquoted-leg"],
)
def test_the_market_rest_price_is_the_exact_half_cent_residual(quotes, rest):
    """The rest cell's market PRICE itself, not a Brier rounded to 4 decimals: a price
    one tenth of a cent off (0.004 for 0.005) moves the round's market_brier by ~1.5e-6
    and survived the notes-level test (panel #2334 r2, OpenAI; verify: a real survivor)."""
    mids = [None if q is None else wf._yes_mid(*q) for q in quotes]
    rows = [{"predicted_prob": 0.2, "predicted_at": MORNING} for _ in quotes]
    cell = wf._rest_of_ladder(
        "WX:DAILY_HIGH:2026-09-22:NY",
        rows,
        mids,
        {"KXHIGHNY-26SEP22-T70"},
        {"KXHIGHNY-26SEP22-T70": False},
        wf.FitnessPopulation(),
    )
    assert cell.mid_yes == rest


def test_a_reviewed_event_leaves_the_paired_population_and_nothing_else_moves():
    """#2394 round 2 P2 (OpenAI-5): G6 with QUOTES. Three fully priced, fully quoted
    events; the CONTROL scores all three, paired with the market. A review on one leg of
    the 2026-09-22 event removes exactly that event from the paired population, and the
    model and market metrics equal the unrelated-events-only population's."""
    import re

    review_at = datetime(2026, 9, 23, 21, tzinfo=UTC)
    prices = {"B67.5": 0.2, "B69.5": 0.7, "T70": 0.1}
    mids = {"B67.5": 15, "B69.5": 70, "T70": 15}
    ev20 = _event(20, prices, "B69.5", mids=mids)
    ev21 = _event(21, prices, "T70", mids=mids)
    ev22 = _event(22, prices, "B67.5", mids=mids)

    def notes(db):
        n = _score(db).notes
        return n, dict(re.findall(r"(\w+)=([\w.]+)", n))

    control, c = notes(_db_of(ev20, ev21, ev22))
    assert c["n_events"] == "3" and c["n_quoted_events"] == "3", control
    db = _db_of(ev20, ev21, ev22)
    db.reviewed_at = {"KXHIGHNY-26SEP22-B69.5": review_at}
    reviewed, r = notes(db)
    alone, a = notes(_db_of(ev20, ev21))
    assert r["event_under_review"] == "3"  # the event's three priced rows
    assert (
        (r["n_events"], r["n_quoted_events"]) == ("2", "2") == (a["n_events"], a["n_quoted_events"])
    )
    for k in ("brier", "market_brier", "base_rate_brier", "pred_std"):
        assert r[k] == a[k], (k, reviewed, alone)
