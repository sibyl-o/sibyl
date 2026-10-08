"""G2's rest cell for a MISSING ladder leg (ADR-026 amendment 2026-10-07).

A leg the venue listed but nothing recorded (no bid, so the cohort skipped it and the
capture never saw it) was in no cell. NY 2026-09-30 scored 5 cells summing to 0.9223, the
family renormalised them, the identity θ got one large gain, and G2's max-stat crit on
round 1 (2026-10-05) went to 699.28: every θ failed on the artifact. The scored partition
now always closes: the mass a pass left is one rest cell, labelled from the venue's
verdicts.

The fixtures are REAL rows read on gmk (``tests/fixtures/weather_g2/PROVENANCE.md``):
round 1's 30 events, and the NY 09-30 / DEN 09-23 events.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import weather_fitness as wf
from sibyl.research import weather_paired_gate as pg
from sibyl.research import weather_predictor as wp

from .test_weather_venue_fitness import _FakeDB

FIX = Path(__file__).resolve().parents[2] / "fixtures" / "weather_g2"
ROUND1_AT = "2026-10-05T06:44:27.793532+00:00"
#: The latest registration on round 1's roster: every event is forward of every θ.
REGISTERED = "2026-09-28T06:51:13.433403+00:00"
NY = "WX:DAILY_HIGH:2026-09-30:NY"
DEN = "WX:DAILY_HIGH:2026-09-23:DEN"
IDENTITY = wp.predictor_digest(wp.canonical_predictor(1.0, 0.0))


def _round1() -> dict[str, Any]:
    return json.loads((FIX / "round1_20261005.json").read_text())


def _two_events() -> dict[str, Any]:
    return json.loads((FIX / "real_events_20261007.json").read_text())


def _db(events: dict[str, dict[str, Any]], verdict: dict[str, str] | None = None) -> _FakeDB:
    """A fake database answering the scorer's three statements with these rows; a leg's
    label is its FINALIZED result, or ``verdict``'s override."""
    cohort: list[dict[str, Any]] = []
    captures: dict[str, list[str]] = {}
    for ev in events.values():
        for r in ev["rows"]:
            cohort.append({**r, "predicted_at": datetime.fromisoformat(r["predicted_at"])})
        for ticker, caps in ev["captures"].items():
            results = [res for status, res in caps if status == "finalized" and res]
            if results:
                captures[ticker] = results
    for ticker, v in (verdict or {}).items():
        captures[ticker] = [v]
    return _FakeDB(cohort=cohort, captures=captures)


def _as_round1_shape(ev: dict[str, Any]) -> dict[str, Any]:
    """A ``real_events`` entry in the round-1 fixture's shape."""
    caps: dict[str, list[list[str]]] = {}
    for c in ev["captures"]:
        caps.setdefault(c["ticker"], []).append([c["status"], c["result"]])
    rows = [{k: v for k, v in r.items() if k != "settled_at"} for r in ev["scored_pass"]]
    return {"rows": rows, "captures": caps}


def _event_rows(db: _FakeDB, key: str) -> list[wf.FitnessRow]:
    pop = _load(db)
    return [r for r in pop.rows if r.event_key == key]


def _load(db: _FakeDB) -> wf.FitnessPopulation:
    end = datetime.fromisoformat(ROUND1_AT)
    return wf.load_weather_fitness_rows(db, window_start=end.replace(year=2025), window_end=end)


def _family() -> dict[str, dict[str, Any]]:
    predictors = (wp.canonical_predictor(a, b) for a, b in wp.FAMILY_THETAS_V1)
    return {wp.predictor_digest(p): p for p in predictors}


def _matrix(db: _FakeDB) -> dict[str, Any]:
    m = wf.score_family_round(
        predictors=_family(), registered_at=REGISTERED, as_of=ROUND1_AT, window_days=7, db=db
    )
    assert isinstance(m, dict), m
    return m


def _maxstat(matrix: dict[str, Any]) -> tuple[dict[str, float | None], float]:
    fm = pg._dated_matrix(pg.parse_matrix(matrix))
    assert fm is not None
    keys = [e[0] for e in fm.events]
    spec = pg.PAIRED_GATE_V1
    idx = pg.bootstrap_indices(
        pg.bootstrap_seed(wp.FAMILY_TAG, ROUND1_AT, keys, spec), len(keys), spec.n_boot
    )
    bounds, crit, _live = pg.maxstat_bounds(fm, idx, spec)
    return bounds, crit


# ── the fixtures are the captured rows ───────────────────────────────────────────────


def test_the_fixtures_are_the_captured_rows():
    r1 = json.loads((FIX / "round1_20261005.json").read_text())
    two = json.loads((FIX / "real_events_20261007.json").read_text())
    assert (
        hashlib.sha256(json.dumps(r1, sort_keys=True).encode()).hexdigest()
        == "7e43e47134cacd5d2cbd6e7e6557e6f562a1b163279c90e74c3efb38fdeb6f4b"
    )
    assert (
        hashlib.sha256(json.dumps(two, sort_keys=True).encode()).hexdigest()
        == "9ceb64233794a4ffcb55b08b02c7b088be8d55c4f8d76df1b449210a008c2790"
    )
    assert len(r1["events"]) == 30 and r1["round_at"] == ROUND1_AT


# ── round 1, rebuilt from its real rows ──────────────────────────────────────────────


def test_round_1_crit_is_sane_with_the_rest_cell():
    # Persisted (and rebuilt through the pre-fix loader): crit 699.2812, 12 of 12 FAIL.
    # With the rest cell it was 1.9973 (frozen: round1_g2a_matrix_20261005.json); with
    # the identity-scored incumbent too (#2498, ADR-026 amendment 2026-10-08), 1.9493.
    _bounds, crit = _maxstat(_matrix(_db(_round1()["events"])))
    assert crit == pytest.approx(1.9493, abs=5e-4)


def test_round_1_under_the_rest_cell_passes():
    # 7 θ under the rest cell alone; 9 once the identity is excluded as designed (#2498).
    bounds, _crit = _maxstat(_matrix(_db(_round1()["events"])))
    delta = pg.PAIRED_GATE_V1.delta
    passing = sorted(d[:12] for d, lb in bounds.items() if lb is not None and lb > delta)
    assert passing == [
        "1cdc8ba5c14a",
        "1e314a4d55f0",
        "459dd56fdedc",
        "506eda588ff6",
        "58e1b99e8a07",
        "74a3c473293a",
        "9027e61fbd8b",
        "9890e3719f61",
        "e25364df4aa4",
    ]


def test_the_rest_cell_changes_round_1_at_ny_09_30_only():
    m = _matrix(_db(_round1()["events"]))
    cells = {key: n for key, _b, n in m["events"]}
    assert len(cells) == 30 and cells[NY] == 6  # 5 priced + the missing leg's cell
    pop = _load(_db(_round1()["events"]))
    assert pop.missing_leg_events == 1


def test_the_identity_theta_no_longer_moves_on_the_missing_leg_event():
    # Pre-fix, the identity renormalised NY's 5 cells by 1/S: gain -0.0244, its only
    # material gain, which put it in the max-stat. The rest cell removed that; the EPS
    # clip still left 2.36e-5 (a NY cell priced at 5.9985e-06 clipped up to EPS). Since
    # #2498 the incumbent is scored through the identity itself, so the gain is exactly 0.
    m = _matrix(_db(_round1()["events"]))
    i = [e[0] for e in m["events"]].index(NY)
    gain = m["events"][i][1] - m["b_ch"][IDENTITY][i]
    assert gain == 0.0


# ── NY 09-30: the missing leg's cell ─────────────────────────────────────────────────


def test_ny_09_30_gets_a_rest_cell_for_its_missing_leg():
    ev = _two_events()[NY]
    rows = _event_rows(_db({NY: _as_round1_shape(ev)}), NY)
    s = sum(r["predicted_prob"] for r in ev["scored_pass"])
    assert len(rows) == 6
    (rest,) = [r for r in rows if r.is_rest]
    assert rest.contract_id == "KXHIGHNY-26SEP30+uncaptured"
    assert rest.p_yes == pytest.approx(1.0 - s) and rest.p_yes == pytest.approx(0.0777, abs=1e-4)
    assert rest.label is False  # the venue's YES is B74.5, a priced leg
    # The mids sum to 0.995 on the half-cent grid, so the market left 0.005.
    assert rest.mid_yes == pytest.approx(0.005)


def test_no_known_yes_is_excluded_not_guessed_into_the_missing_leg():
    # The same pass with every known leg NO. Its YES may be on the leg nothing recorded,
    # or the venue may have settled EVERY cell NO (a fractional value, R4 branch B1A): a
    # leg nothing captured has no verdict to tell them apart, so the event is excluded,
    # never scored with a guessed YES.
    ev = _as_round1_shape(_two_events()[NY])
    pop = _load(_db({NY: ev}, verdict={"KXHIGHNY-26SEP30-B74.5": "no"}))
    assert not pop.rows and pop.excluded["event_not_exactly_one_yes"] == 5
    assert pop.missing_leg_events == 0


def test_two_known_yes_are_still_excluded():
    ev = _as_round1_shape(_two_events()[NY])
    db = _db({NY: ev}, verdict={"KXHIGHNY-26SEP30-T72": "yes"})  # B74.5 is YES too
    pop = _load(db)
    assert not pop.rows and pop.excluded["event_not_exactly_one_yes"] == 5


# ── controls: unchanged events ───────────────────────────────────────────────────────


def test_den_09_23_keeps_its_known_unpriced_rest_cell_unchanged():
    # CONTROL (passes before and after): T83 is captured but unpriced, so the existing
    # rest cell already holds it.
    ev = _two_events()[DEN]
    rows = _event_rows(_db({DEN: _as_round1_shape(ev)}), DEN)
    s = sum(r["predicted_prob"] for r in ev["scored_pass"])
    assert [(r.contract_id, r.is_rest, r.label) for r in rows] == [
        ("KXHIGHDEN-26SEP23-B76.5", False, False),
        ("KXHIGHDEN-26SEP23-B78.5", False, False),
        ("KXHIGHDEN-26SEP23-B80.5", False, False),
        ("KXHIGHDEN-26SEP23-B82.5", False, False),
        ("KXHIGHDEN-26SEP23-T76", False, True),
        ("KXHIGHDEN-26SEP23-T83", True, False),
    ]
    assert rows[-1].p_yes == pytest.approx(1.0 - s)


def _complete(probs: dict[str, float], yes: str) -> dict[str, Any]:
    """A NY 09-30 ladder priced in full by one pre-cutoff pass, every leg captured."""
    rows = [
        {
            "contract_id": f"KXHIGHNY-26SEP30-{leg}",
            "event_ticker": NY,
            "predicted_at": "2026-09-30T13:06:15.328607+00:00",
            "predicted_prob": p,
            "side": "yes",
            "quote_bid_cents": 10,
            "quote_ask_cents": 12,
        }
        for leg, p in probs.items()
    ]
    caps = {
        f"KXHIGHNY-26SEP30-{leg}": [["finalized", "yes" if leg == yes else "no"]] for leg in probs
    }
    return {"rows": rows, "captures": caps}


def test_a_complete_event_is_scored_exactly_as_before():
    # CONTROL: S = 1 exactly, every leg known and priced: no rest cell, cells as priced.
    ev = _complete({"B72.5": 0.25, "B74.5": 0.25, "B76.5": 0.25, "T72": 0.125, "T79": 0.125}, "T72")
    rows = _event_rows(_db({NY: ev}), NY)
    assert [(r.p_yes, r.label, r.is_rest) for r in rows] == [
        (0.25, False, False),
        (0.25, False, False),
        (0.25, False, False),
        (0.125, True, False),
        (0.125, False, False),
    ]


@pytest.mark.parametrize(("gap", "has_rest"), [(5e-10, False), (5e-9, True)])
def test_the_missing_mass_tolerance(gap, has_rest):
    ev = _complete({"B72.5": 0.5, "T72": 0.5 - gap}, "T72")
    rows = _event_rows(_db({NY: ev}), NY)
    assert any(r.is_rest for r in rows) is has_rest


def test_the_missing_mass_tolerance_is_one_in_a_billion():
    # Measured 2026-10-07 on gmk: the 19 complete post-epoch events leave exactly 0.
    assert wf.MISSING_LEG_MASS_TOL == 1e-9


def test_an_over_committed_complete_pass_gets_no_rest_cell():
    # S > 1 with every leg priced and one known YES: no missing mass, scored as before.
    ev = _complete({"B72.5": 0.6, "T72": 0.5}, "T72")
    rows = _event_rows(_db({NY: ev}), NY)
    assert len(rows) == 2 and not any(r.is_rest for r in rows)


def test_an_over_committed_pass_with_no_known_yes_is_excluded():
    ev = _complete({"B72.5": 0.6, "T72": 0.5}, "none")
    pop = _load(_db({NY: ev}))
    assert not pop.rows and pop.excluded["event_not_exactly_one_yes"] == 2


# ── the round's notes, and what must not move ────────────────────────────────────────


def test_the_round_notes_count_the_missing_leg_events():
    r = wf.score_round_for_weather_venue(
        challenger_name="weather_v2_baseline",
        as_of=ROUND1_AT,
        window_days=7,
        db=_db(_round1()["events"]),
    )
    assert "missing_leg_events=1 unfinalized_labels=" in r.notes


def test_the_paired_gate_spec_and_bar_v3_digests_are_unchanged():
    # The rest cell changes the scorer's INPUTS. The spec's digest is inside bar v3's, and
    # the v1.1.1 scorecard pins bar v3 (check_v111_weather.PINNED_BAR_DIGEST): a new
    # digest would orphan the bar and reset M1-M4.
    from sibyl.research.tournament import WEATHER_PROMOTION_BAR_V3, paired_gate_spec

    assert pg.PAIRED_GATE_V1.digest() == "5df25b41a17be1b2"
    spec = paired_gate_spec(WEATHER_PROMOTION_BAR_V3)
    assert spec is not None and spec.digest() == "5df25b41a17be1b2"
    assert WEATHER_PROMOTION_BAR_V3.digest() == "046a5e7c3cbda2db"


def test_a_known_unpriced_leg_with_no_known_yes_is_excluded_as_before():
    # DEN 09-23 with every known leg NO: no verdict says where its YES is, so the event
    # is excluded exactly as before the rest cell (its unpriced T83 is a KNOWN leg).
    ev = _as_round1_shape(_two_events()[DEN])
    pop = _load(_db({DEN: ev}, verdict={"KXHIGHDEN-26SEP23-T76": "no"}))
    assert not pop.rows and pop.excluded["event_not_exactly_one_yes"] == 5
    assert (pop.incomplete_pass_events, pop.missing_leg_events) == (0, 0)
