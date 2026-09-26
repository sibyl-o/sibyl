"""A re-run's weather round: the paired gate judges the LATEST record of each round.

``tournament_round.py --as-of S`` re-run over the same instant (late settlements, a
correction) records a SECOND round at ``round_at == S``: ``record_round`` appends, it does
not replace. And the round's family matrix is overwritten, so only the re-run's survives.
The paired gate's walk sorted the rounds by ``round_at`` with a STABLE sort, so the
FIRST-recorded (stale) twin was walked first, and the verdict depended on recording order.
Measured through ``record_round`` and ``_decide`` (2026-09-26), with a re-run whose gains
clear G2 but whose Briers fail climatology (G5):

- stale PASS, then the re-run: the stale record was counted, and the re-run, 0 s later, was
  SKIPPED as "not spaced" (G2 had passed it). So the correction was IGNORED, and the stale
  3-streak PROMOTED to shadow_production. The re-run alone reads climatology_floor.
- stale FAIL (G5), then a passing re-run: the stale record was judged, climatology_floor.
  The re-run alone reads paired_gate_pass.
- (A re-run that fails G2 itself stops the walk instead: streak_below_required.)

The base streak already resolves this tie last-wins (``rounds_by_at[round_at][name] = r``).
The paired gate now does the same: of several records at one ``round_at``, the
LAST-recorded, with a WARNING naming it. The verdict on a history with a re-run equals the
verdict on the history holding only the re-run.

The same PR normalises ``--as-of`` to UTC at STORAGE. It was validated by ``_utc`` but
stored raw, and ``round_at`` strings are ordered as strings, so a hand run at
``03:30-04:00`` (07:30Z) sorted OLDER than a ``06:42+00:00`` timer round.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from sibyl.research.tournament import RoundResult

from .test_weather_paired_gate import G, _decide, _good25, _key, _v3_tour

THETA = (0.5, 0.5)
# Gains 0.000..0.048: G2 passes them at the margin, but the challenger's Brier (about 0.5)
# is far above climatology's 0.16, so G5 fails (measured: the re-run alone is climatology_floor).
BAD25 = [g - 0.40 for g in _good25()]


def _rerun(t: Any, spec: Any, at: str, gains: list[float], week: int) -> None:
    """Record a RE-RUN of the round at ``at``, as the round script does on a second
    ``--as-of at``: one more RoundResult for the θ (and the baseline), and the round's
    family matrix OVERWRITTEN with the re-run's (tournament_round.py:655)."""
    keys = [_key(25 * week + j) for j in range(25)]
    row = [0.5 - g - 0.001 * week for g in gains]
    paired = {
        "baseline_brier": 0.5,
        "events": [[k, 0.5, b, 5] for k, b in zip(keys, row, strict=True)],
    }
    t.record_round(RoundResult("weather_v2_baseline", at, 0.5, 25, 125, pred_std=0.2))
    t.record_round(RoundResult(spec.name, at, 1 - sum(row) / 25, 25, 125, pred_std=0.2,
                               predictor_digest=spec.predictor_digest, paired=paired))  # fmt: skip
    t.state.family_matrices[at] = {
        "events": [[k, 0.5, 5] for k in keys],
        "b_ch": {spec.predictor_digest: row},
    }


def _verdict(t: Any, reg: Any, spec: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw))
    d = _decide(t, reg)[spec.name]
    row = next(r for r in rows if r["subject_id"] == spec.name)
    pg = row["reason_detail"].get("paired_gate") or {}
    return {"code": d.reason.code, "promoted": d.promoted,
            "streak": [s["event_set_sha256"] for s in pg.get("streak", [])]}  # fmt: skip


@pytest.mark.parametrize(
    ("stale", "rerun"),
    [("fail", "pass"), ("pass", "fail")],
    ids=["stale-fail-then-rerun-pass", "stale-pass-then-rerun-fail"],
)
def test_a_rerun_is_judged_as_if_it_were_the_only_record_of_its_round(
    tmp_path, monkeypatch, stale, rerun
):
    gains = {"pass": _good25(), "fail": BAD25}
    # History A: the stale record, then the re-run of the same round_at.
    _, t, reg, specs = _v3_tour(tmp_path / "a", monkeypatch, {THETA: _good25()},
                                override={(THETA, 2): gains[stale]})  # fmt: skip
    (spec,) = specs.values()
    newest = max(t.state.family_matrices)
    _rerun(t, spec, newest, gains[rerun], week=2)
    with_rerun = _verdict(t, reg, spec, monkeypatch)
    # History B: only the re-run's record of that round.
    _, t2, reg2, specs2 = _v3_tour(tmp_path / "b", monkeypatch, {THETA: _good25()},
                                   override={(THETA, 2): gains[rerun]})  # fmt: skip
    (spec2,) = specs2.values()
    only_rerun = _verdict(t2, reg2, spec2, monkeypatch)
    assert with_rerun == only_rerun
    if rerun == "fail":
        assert not with_rerun["promoted"], "a failing correction never promotes"


def test_the_duplicate_round_at_is_named_in_a_warning(tmp_path, monkeypatch, caplog):
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {THETA: _good25()})
    (spec,) = specs.values()
    newest = max(t.state.family_matrices)
    _rerun(t, spec, newest, _good25(), week=2)
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        _verdict(t, reg, spec, monkeypatch)
    warned = [r.getMessage() for r in caplog.records
              if r.levelno == logging.WARNING and newest in r.getMessage()]  # fmt: skip
    assert len(warned) == 1 and spec.name in warned[0], [r.getMessage() for r in caplog.records]


def test_no_duplicate_no_warning_control(tmp_path, monkeypatch, caplog):
    _, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {THETA: _good25()})
    (spec,) = specs.values()
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        v = _verdict(t, reg, spec, monkeypatch)
    assert v["code"] == G.PAIRED_GATE_PASS and v["promoted"]
    assert not [
        r for r in caplog.records if "round_at" in r.getMessage() and r.levelno == logging.WARNING
    ]


# ── --as-of is stored as UTC ────────────────────────────────────────────────────────

AS_OF_UTC = "2026-09-24T00:00:00+00:00"  # test_weather_venue_fitness.AS_OF
AS_OF_EDT = "2026-09-23T20:00:00-04:00"  # the same instant


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("2026-10-12T06:42:05.123456+00:00", "2026-10-12T03:30:00-04:00"),  # 07:30Z is later
        ("2026-10-12T06:42:05+00:00", "2026-10-12T06:42:05.000001+00:00"),
        ("2026-10-12T06:42:05", "2026-10-12T08:42:06+02:00"),  # naive is UTC; 06:42:06Z
    ],
)
def test_as_of_is_stored_so_that_string_order_is_time_order(older, newer):
    from .test_weather_challenger import _round_script

    script = _round_script()
    a, b = script._as_of_utc(older), script._as_of_utc(newer)
    assert a < b, (a, b)
    assert a.endswith("+00:00") and b.endswith("+00:00")


def test_as_of_utc_matches_the_timer_format():
    from datetime import UTC, datetime

    from .test_weather_challenger import _round_script

    script = _round_script()
    now = datetime(2026, 10, 12, 6, 42, 5, 123456, tzinfo=UTC)
    assert script._as_of_utc(now.isoformat()) == now.isoformat()


def test_the_weekly_main_stores_an_offset_as_of_as_utc(tmp_path, monkeypatch):
    """Through the real weekly path: an --as-of given at -04:00 lands in the state (the
    round's matrix key and the θ's round_at) as the UTC isoformat of the same instant."""
    import sys
    from unittest.mock import MagicMock

    from sibyl.models.registry import ModelRegistry
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research import weather_predictor as wp
    from sibyl.research.tournament import ChallengerSpec

    from .test_weather_challenger import BASE, EV_A, EV_B, REG, _round_script, _scorer
    from .test_weather_venue_fitness import AS_OF, _db_of

    assert AS_OF == AS_OF_UTC
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr._FACTORIES["weather"]()
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    reg = ModelRegistry(backend="json")
    spec = wp.register_weather_challenger(
        t, reg, a=0.5, b=0.5, models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )  # fmt: skip
    monkeypatch.setattr(
        sys, "argv",
        ["tournament_round.py", "--domain", "weather", "--all-active", "--as-of", AS_OF_EDT],
    )  # fmt: skip
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert _round_script().main() == 0
    monkeypatch.setattr(tr, "_INSTANCES", {})
    state = tr.get_tournament("weather").state
    assert set(state.family_matrices) == {AS_OF_UTC}
    theta_ats = {r["round_at"] for r in state.rounds if r["challenger_name"] == spec.name}
    assert theta_ats == {AS_OF_UTC}


def test_as_of_utc_refuses_an_unparsed_stamp():
    """main() rejects a bad --as-of at parse time. The helper also refuses, so a caller
    that skips that check can never store an unparsed stamp as a round_at."""
    from .test_weather_challenger import _round_script

    with pytest.raises(ValueError, match="not an ISO-8601 timestamp"):
        _round_script()._as_of_utc("2026-13-45")
