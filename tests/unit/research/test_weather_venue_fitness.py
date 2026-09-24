"""Weather tournament fitness scored on the venue's verdict, not our settler's.

The logic is driven here through a fake database. What the fake cannot see — the
SQL's own filters (record-only, quarantine, backtest, window, epoch) and the event-leg
prefix query — is pinned against real Postgres in
``tests/integration/test_remediate_weather_from_venue.py`` (the weather-fitness section),
because a double that ignores the query text cannot fail a dropped predicate.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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
    also_captured: set[str] = field(default_factory=set)
    fail_verdicts: bool = False
    calls: list[str] = field(default_factory=list)

    def fetch_all_dicts(self, query, params=None):
        if query is wf._COHORT_SQL:
            self.calls.append("cohort")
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
            return [
                {"ticker": t, "verdicts": sorted({v.lower() for v in self.captures[t]})}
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
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B69.5", 0.9), _row("KXHIGHNY-26SEP22-B67.5", 0.1)],
        captures=_ladder("KXHIGHNY-26SEP22-B67.5"),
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
    r = _score(db)
    brier = (0.2**2 + 0.3**2 + 0.1**2) / 3
    assert r.ic == pytest.approx(1 - brier)
    assert r.n_observations == 3
    assert "n_events=1" in r.notes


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


def test_an_event_with_no_venue_yes_is_excluded():
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.5), _row("KXHIGHNY-26SEP22-B69.5", 0.5)],
        captures={"KXHIGHNY-26SEP22-B67.5": ["no"], "KXHIGHNY-26SEP22-B69.5": ["no"]},
    )
    assert "event_not_exactly_one_yes=2" in _score(db).notes


def test_the_yes_leg_counts_even_when_the_cohort_never_recorded_it():
    """The partition is the venue's WHOLE ladder. Our two NO legs are scoreable because
    the captured-but-unrecorded T70 carries the event's one YES."""
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.1), _row("KXHIGHNY-26SEP22-B69.5", 0.2)],
        captures=_ladder("KXHIGHNY-26SEP22-T70"),
    )
    r = _score(db)
    assert r.n_observations == 2
    assert r.ic == pytest.approx(1 - (0.01 + 0.04) / 2)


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


def test_an_unreadable_leg_excludes_its_event():
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.9), _row("KXHIGHNY-26SEP22-B69.5", 0.1)],
        captures={
            "KXHIGHNY-26SEP22-B67.5": ["void"],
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
    r = _score(db)
    assert r.n_observations == 2
    assert "bad_probability=1" in r.notes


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
        captures=_ladder(legs[1]),
    )
    r = _score(db)
    if kept:
        assert r.n_observations == 2, r.notes
    else:
        assert r.ic is None
        assert "after_forecast_cutoff=2" in r.notes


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
            _row(legs[1], 0.9, at=early),
            _row(legs[0], 0.2, at=late),
            _row(legs[1], 0.7, at=late),
        ],
        captures=_ladder(legs[1]),
    )
    r = _score(db)
    assert r.n_observations == 2
    assert r.ic == pytest.approx(1 - (0.04 + 0.09) / 2), "scored the EARLY pass"
    assert "superseded_pass=2" in r.notes


def test_a_duplicate_leg_in_one_pass_is_scored_once():
    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5")
    db = _FakeDB(
        cohort=[_row(legs[0], 0.2), _row(legs[0], 0.2), _row(legs[1], 0.7)],
        captures=_ladder(legs[1]),
    )
    r = _score(db)
    assert r.n_observations == 2
    assert "duplicate_leg=1" in r.notes


def test_an_event_key_spanning_two_venue_events_is_excluded():
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.2), _row("KXHIGHNY-26SEP23-B69.5", 0.7)],
        captures=_ladder("KXHIGHNY-26SEP22-B67.5"),
    )
    assert "event_spans_venue_events=2" in _score(db).notes


# ── the notes carry the references that say whether beating the incumbent means anything ─


def test_notes_report_market_and_base_rate_brier():
    # The predictions deliberately do NOT average to the label rate (0.6/3 = 0.2 vs
    # 1/3): the first version used 0.2/0.7/0.1, whose mean IS 1/3, and a base rate
    # computed from the predictions instead of the labels survived the sweep.
    db = _FakeDB(
        cohort=[
            _row("KXHIGHNY-26SEP22-B67.5", 0.2, bid=9, ask=11),
            _row("KXHIGHNY-26SEP22-B69.5", 0.3, bid=88, ask=92),
            _row("KXHIGHNY-26SEP22-T70", 0.1),  # no quote: excluded from the market figure only
        ],
        captures=_ladder("KXHIGHNY-26SEP22-B69.5"),
    )
    r = _score(db)
    market = (0.10**2 + 0.10**2) / 2
    base = 1 / 3
    base_rate = ((base - 0) ** 2 * 2 + (base - 1) ** 2) / 3
    assert f"market_brier={market:.4f} n_quoted=2" in r.notes
    assert f"base_rate_brier={base_rate:.4f}" in r.notes
    assert r.n_observations == 3, "a missing quote must not drop the row from the model's score"


def test_a_single_scoreable_row_is_insufficient_not_a_score():
    """One leg is not a round: Brier over n=1 is a single squared error and pred_std is
    zero by construction. The threshold is 2, pinned from below here and from above by
    every two-row test in this file."""
    db = _FakeDB(
        cohort=[_row("KXHIGHNY-26SEP22-B67.5", 0.2), _row("KXHIGHNY-26SEP22-B69.5", None)],
        captures=_ladder("KXHIGHNY-26SEP22-B69.5"),
    )
    r = _score(db)
    assert r.ic is None
    assert "n=1 (insufficient)" in r.notes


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
    assert t.state_path.name == "tournament_state_weather_venue_v1.json"
    assert t._measured_baseline_ic() is None
