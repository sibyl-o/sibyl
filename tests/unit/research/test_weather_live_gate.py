"""RSI S2': the weather LIVE gate confirms a promoted θ on post-flip evidence only.

Before this, ``LIVE_GATE_DOMAINS`` left weather out, so every weather shadow read
``insufficient_deferred_domain`` forever: a θ that cleared RSI PR-3b's tournament gate
could never be confirmed. The gate applies the promoted θ to the ``weather_baseline``
cohort's cells recorded STRICTLY after the trial's frozen registration, paired against
the incumbent on exactly those cells, with PR-3b's own bootstrap-t lower bound.

Everything runs through the real population loader (``load_weather_fitness_rows``), the
real event filter and pairing (``_challenger_events``, ``_paired_entry``), the real
statistic (``own_bootstrap_t_lb``) and the real decision rule, on the scorer's own fake
database (``test_weather_venue_fitness._FakeDB``). Each non-control test fails at
a0876d413 (RSI PR-3b's head), where the module does not exist and weather is deferred.

The fixture events are two-leg ladders, the YES leg quoted at 80c, so for the pure
market θ (a, b) = (0, 1) every event's gain is exactly ``(1 - p_yes)^2 - 0.04``, and a
test sets each event's gain by choosing the incumbent's ``p_yes``.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.autopilot import live_confirmation as lc
from sibyl.research import weather_fitness as wf
from sibyl.research import weather_live_gate as wlg
from sibyl.research import weather_paired_gate as pg

from .test_weather_challenger import _register, _setup
from .test_weather_venue_fitness import _FakeDB

CITIES = ("NY", "CHI", "DEN", "LAX", "MIA")
#: The trial's frozen registration: the shadow_production flip.
FLIP = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
FIRST_DAY = date(2026, 10, 2)
MID_YES = 80  # cents: the market's YES mid on every fixture event
MARKET = (0.0, 1.0)  # the committed pure-market θ (FAMILY_GRID_V1's (w, s) = (1, 1))


def _p_yes_for_gain(gain: float) -> float:
    """The incumbent's P(YES) that gives the market θ exactly ``gain`` on one event."""
    return 1.0 - math.sqrt(gain + (1.0 - MID_YES / 100) ** 2)


def _events(
    gains: list[float],
    *,
    n_dates: int | None = None,
    at: datetime | None = None,
    first_day: date = FIRST_DAY,
) -> _FakeDB:
    """One two-leg event per gain: city-major over consecutive target dates from
    ``FIRST_DAY`` (5 cities a date, so ``len(gains)`` events span ceil(n/5) dates), or
    over exactly ``n_dates`` dates when given. Each pass is at 12:00Z on its target date,
    before every fixture city's forecast cutoff, unless ``at`` pins them all."""
    db = _FakeDB(cohort=[])
    per_date = len(CITIES)
    for i, gain in enumerate(gains):
        d_idx = (i % n_dates) if n_dates else (i // per_date)
        c_idx = (i // n_dates) if n_dates else (i % per_date)
        city = CITIES[c_idx]
        day = first_day + timedelta(days=d_idx)
        event = f"WX:DAILY_HIGH:{day.isoformat()}:{city}"
        stamp = at or datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC)
        prefix = f"KXHIGH{city}-26{day.strftime('%b').upper()}{day.day:02d}"
        p = _p_yes_for_gain(gain)
        for leg, prob, mid, verdict in (
            ("B60.5", p, MID_YES, "yes"),
            ("T61", 1.0 - p, 100 - MID_YES, "no"),
        ):
            cid = f"{prefix}-{leg}"
            db.cohort.append(
                {
                    "contract_id": cid,
                    "event_ticker": event,
                    "predicted_at": stamp,
                    "predicted_prob": prob,
                    "side": "yes",
                    "quote_bid_cents": mid - 1,
                    "quote_ask_cents": mid + 1,
                }
            )
            db.captures[cid] = [verdict]
    return db


@pytest.fixture
def market_theta(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, int, Any]:
    """The pure-market θ, registered through the family's one door and promoted to
    shadow_production: (name, registry version, registry)."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, *MARKET)
    reg.promote(spec.name, "shadow_production")
    return spec.name, int(reg.get(spec.name).version), reg


def _compare(db: _FakeDB, theta: tuple[str, int, Any], *, min_n: int = 60, **kw: Any) -> Any:
    name, version, reg = theta
    args: dict[str, Any] = {
        "challenger_id": name,
        "challenger_version": version,
        "incumbent_id": "weather_v2",
        "incumbent_version": 2,
        "registered_at": FLIP,
        "as_of": FLIP + timedelta(days=40),
        "min_n": min_n,
        "registry": reg,
    }
    args.update(kw)
    return wlg.weather_live_comparison(db, **args)


def _decide(pc: Any, *, min_n: int = 60) -> lc.LiveConfirmation:
    cfg = lc.LiveGateConfig(min_n=min_n, superiority_n=min_n, epsilon_degradation=0.02, margin=0.02)
    return lc.decide_live_confirmation(pc, cfg)


# ── the verdicts ──────────────────────────────────────────────────────────────────


def test_a_theta_that_beats_the_incumbent_confirms_superiority(market_theta) -> None:
    import numpy as np

    from sibyl.research import weather_predictor as wp

    gains = [0.20 + 0.01 * (i % 10) for i in range(60)]
    pc = _compare(_events(gains), market_theta)
    assert pc.n_matched == 60 and pc.verdict_inputs["n_dates"] == 12
    assert pc.delta_ci_low is not None and pc.delta_ci_low > 0.02
    assert pc.sufficient and not pc.low_sample
    # PR-3b's statistic, recomputed here from its own parts: the seed rule over the
    # event set, PAIRED_GATE_V1's n_boot, and the tail alpha. Any drift in what the gate
    # feeds it moves the bound.
    spec = pg.PAIRED_GATE_V1
    keys = [
        f"WX:DAILY_HIGH:{(FIRST_DAY + timedelta(days=i // 5)).isoformat()}:{CITIES[i % 5]}"
        for i in range(60)
    ]
    seed = pg.bootstrap_seed(wp.FAMILY_TAG, FLIP.isoformat(), keys, spec)
    measured = [(1.0 - _p_yes_for_gain(g)) ** 2 - 0.04 for g in gains]
    expected = pg.own_bootstrap_t_lb(
        np.asarray(measured), pg.bootstrap_indices(seed, 60, spec.n_boot), spec.alpha
    )
    assert pc.verdict_inputs["seed"] == seed
    assert pc.delta_ci_low == pytest.approx(expected, abs=1e-12)
    lc_ = _decide(pc)
    assert lc_.verdict == lc.PASS_SUPERIORITY and lc_.passed


def test_a_bound_that_is_not_finite_never_passes_and_serializes(market_theta) -> None:
    """RSI PR-3b's bound is -inf on a resample too degenerate to bound (the C1 vector at
    10 events). It must not reach the verdict as a number, nor the JSON audit trail as
    -Infinity (Postgres jsonb refuses it)."""
    import json

    gains = [0.025] * 9 + [0.0]
    pc = _compare(_events(gains, n_dates=10), market_theta, min_n=2)
    assert pc.delta_ci_low is None and not pc.sufficient
    json.dumps(pc.to_dict(), allow_nan=False)
    assert _decide(pc, min_n=2).verdict == lc.INSUFFICIENT


def test_a_theta_that_does_not_beat_the_incumbent_is_refused(market_theta) -> None:
    gains = [0.01 * ((i % 5) - 2) for i in range(60)]  # mean 0: a tie
    lc_ = _decide(_compare(_events(gains), market_theta))
    assert lc_.verdict == lc.FAIL_SUPERIORITY and not lc_.passed


def test_the_c1_shape_does_not_confirm_superiority(market_theta) -> None:
    """RSI PR-3b round 2's C1 (a degenerate-replicate fail-open), at the gate's size:
    mean 0.0225 above the 0.02 margin, but the bound is not. Fixed at this base
    (a0876d413, 'a degenerate replicate is scored by sign, never dropped')."""
    gains = [0.025] * 54 + [0.0] * 6
    pc = _compare(_events(gains), market_theta)
    assert pc.mean_delta == pytest.approx(0.0225)
    assert pc.delta_ci_low is not None and pc.delta_ci_low <= 0.02
    assert _decide(pc).verdict == lc.FAIL_SUPERIORITY


def test_fewer_than_min_n_events_is_insufficient_never_fail(market_theta) -> None:
    gains = [0.25] * 30 + [0.0] * 29  # 59 events, a clear loser's bound or not
    lc_ = _decide(_compare(_events(gains), market_theta))
    assert lc_.verdict == lc.INSUFFICIENT and not lc_.passed


@pytest.mark.parametrize(("n_dates", "expected"), [(6, lc.INSUFFICIENT), (7, lc.PASS_SUPERIORITY)])
def test_the_target_date_floor(market_theta, n_dates: int, expected: str) -> None:
    """PAIRED_GATE_V1.min_dates = 7, isolated from the event floor by a trial frozen
    at min_n = 10: 30 events over 6 dates hold; 35 over 7 decide."""
    n = 5 * n_dates
    gains = [0.20 + 0.01 * (i % 7) for i in range(n)]
    pc = _compare(_events(gains, n_dates=n_dates), market_theta, min_n=10)
    assert pc.verdict_inputs["n_dates"] == n_dates
    assert _decide(pc, min_n=10).verdict == expected


def test_it_is_deterministic(market_theta) -> None:
    gains = [0.20 + 0.01 * (i % 10) for i in range(60)]
    assert (
        _compare(_events(gains), market_theta).to_dict()
        == _compare(_events(gains), market_theta).to_dict()
    )


# ── the window: strictly after the flip ─────────────────────────────────────────


def test_events_predicted_at_or_before_the_flip_never_count(market_theta) -> None:
    """An event predicted AT the registration instant is excluded too (the tournament's
    round admits it); one predicted before it is excluded as the round excludes it."""
    after = _events([0.25] * 5)
    at = _events([0.0] * 5, at=FLIP, first_day=date(2026, 10, 10))
    before = _events([0.0] * 5, at=FLIP - timedelta(hours=1), first_day=date(2026, 10, 11))
    merged = _FakeDB(
        cohort=after.cohort + at.cohort + before.cohort,
        captures={**after.captures, **at.captures, **before.captures},
    )
    pc = _compare(merged, market_theta, min_n=2)
    assert pc.n_matched == 5
    assert pc.verdict_inputs["excluded_at_registration"] == 5
    assert pc.verdict_inputs["excluded_pre_registration"] == 5
    assert pc.mean_delta == pytest.approx(0.25)


# ── which θ: refused unless the running code serves the registered one ───────────


def test_a_challenger_outside_the_family_is_refused(market_theta) -> None:
    name, version, reg = market_theta
    out = _compare(_events([0.25] * 60), ("weather_v9_not_family", version, reg))
    assert isinstance(out, str) and "is not a weather_logit_blend_v1 registry row" in out


def test_a_digest_the_committed_family_does_not_reproduce_is_refused(
    market_theta, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The running code no longer reproduces the registered θ (the family's outputs
    moved): no committed predictor has the row's digest, so nothing is served."""
    from sibyl.research import weather_predictor as wp

    monkeypatch.setattr(wp, "family_predictors", lambda registry: {})
    out = _compare(_events([0.25] * 60), market_theta)
    assert isinstance(out, str) and out.startswith("FAIL-CLOSED digest")


def test_a_family_row_under_a_name_its_digest_does_not_derive_is_refused(market_theta) -> None:
    """A hand-edited row: the family tag and a committed digest, under another name. A
    θ's name derives from its digest, so this row is not the θ it claims to be."""
    import dataclasses

    name, _version, reg = market_theta
    impostor = dataclasses.replace(reg.get(name), model_id="weather_blend_impostor")
    reg.register(impostor)
    out = _compare(_events([0.25] * 60), ("weather_blend_impostor", 1, reg))
    assert isinstance(out, str) and out.startswith("FAIL-CLOSED predictor digest mismatch")


def test_a_retired_theta_is_refused(market_theta) -> None:
    name, _version, reg = market_theta
    reg.promote(name, "deprecated")
    out = _compare(_events([0.25] * 60), market_theta)
    assert isinstance(out, str) and out.startswith("RETIRED")


def test_the_incumbent_must_be_the_familys_parent(market_theta) -> None:
    out = _compare(_events([0.25] * 60), market_theta, incumbent_id="weather_v1")
    assert isinstance(out, str) and "is not the family's parent 'weather_v2'" in out


# ── the population: the tournament's, by construction ───────────────────────────


def test_the_population_equals_the_tournaments_round(market_theta) -> None:
    """The gate's events and per-event (incumbent Brier, θ Brier) are exactly the
    challenger round's ``paired`` records for the same window and registration."""
    from sibyl.research import weather_predictor as wp

    name, _version, reg = market_theta
    gains = [0.20 + 0.01 * (i % 10) for i in range(20)]
    db = _events(gains)
    as_of = FLIP + timedelta(days=40)
    predictor = wp.canonical_predictor(*MARKET)
    rnd = wf.score_round_for_weather_challenger(
        challenger_name=name,
        predictor=predictor,
        predictor_digest=wp.predictor_digest(predictor),
        registered_at=FLIP.isoformat(),
        as_of=as_of.isoformat(),
        window_days=40,
        db=db,
    )
    pc = _compare(db, market_theta, as_of=as_of, min_n=2)
    round_pairs = {e[0]: (e[1], e[2]) for e in rnd.paired["events"]}
    assert pc.n_matched == len(round_pairs) == 20
    gate_gain = {k: b - c for k, (b, c) in round_pairs.items()}
    assert pc.mean_delta == pytest.approx(sum(gate_gain.values()) / 20)
    assert pc.verdict_inputs["event_set_sha256"] == pg.event_set_sha256(list(round_pairs))


# ── live_confirmation end to end: pre-registration → weather branch → verdict ─────


class _LiveDb(_FakeDB):
    """The scorer's fake plus the frozen pre-registration row."""

    prereg: dict[str, Any] | None = None

    def fetch_one_dict(self, query, params=None):
        assert query is lc._PREREG_SELECT, query[:60]
        return self.prereg


def _prereg(name: str, version: int, **over: Any) -> dict[str, Any]:
    row = {
        "model_id": name,
        "model_version": version,
        "domain": "weather",
        "metric_kind": wlg.WEATHER_LIVE_METRIC_KIND,
        "min_n": 60,
        "superiority_n": 60,
        "epsilon_degradation": 0.02,
        "margin": 0.02,
        "max_mismatch_frac": 0.5,
        "incumbent_id": "weather_v2",
        "incumbent_version": 2,
        "registered_at": FLIP.isoformat(),
    }
    row.update(over)
    return row


@pytest.fixture
def halts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any]]:
    """Records every halt window asked about; answers "no halt"."""
    asked: list[tuple[Any, Any]] = []

    def _was_halted(db, *, domain, start, end, env):  # noqa: ANN001
        asked.append((start, end))
        return False

    monkeypatch.setattr(lc, "was_halted_during", _was_halted)
    return asked


def _live(db: _LiveDb, theta: tuple[str, int, Any], monkeypatch) -> lc.LiveConfirmation:
    from sibyl.research import weather_predictor as wp

    name, version, reg = theta
    monkeypatch.setattr(wp, "scoring_registry", lambda: reg)
    return lc.live_confirmation(
        db, domain="weather", challenger_id=name, challenger_version=version
    )


def test_weather_is_live_gated_with_its_own_metric() -> None:
    assert "weather" in lc.LIVE_GATE_DOMAINS
    assert lc.metric_kind_for_domain("weather") == wlg.WEATHER_LIVE_METRIC_KIND


def test_live_confirmation_confirms_a_winning_weather_shadow(
    market_theta, halts, monkeypatch
) -> None:
    gains = [0.20 + 0.01 * (i % 10) for i in range(60)]
    base = _events(gains)
    db = _LiveDb(cohort=base.cohort, captures=base.captures)
    db.prereg = _prereg(market_theta[0], market_theta[1])
    out = _live(db, market_theta, monkeypatch)
    assert out.verdict == lc.PASS_SUPERIORITY and out.passed
    assert out.n_matched == 60
    # The halt check saw the window the gate measured, starting AT the flip.
    assert len(halts) == 1 and halts[0][0] == FLIP


def test_live_confirmation_holds_on_a_halt_in_the_measured_window(
    market_theta, monkeypatch
) -> None:
    monkeypatch.setattr(lc, "was_halted_during", lambda db, **kw: True)
    base = _events([0.20 + 0.01 * (i % 10) for i in range(60)])
    db = _LiveDb(cohort=base.cohort, captures=base.captures)
    db.prereg = _prereg(market_theta[0], market_theta[1])
    out = _live(db, market_theta, monkeypatch)
    assert out.verdict == lc.INSUFFICIENT_DATA_QUALITY_HALT and not out.passed


def test_a_trial_frozen_on_another_metric_is_insufficient(market_theta, halts, monkeypatch) -> None:
    base = _events([0.25] * 60)
    db = _LiveDb(cohort=base.cohort, captures=base.captures)
    db.prereg = _prereg(market_theta[0], market_theta[1], metric_kind="rank_ic")
    out = _live(db, market_theta, monkeypatch)
    assert out.verdict == lc.INSUFFICIENT and "frozen with metric_kind='rank_ic'" in out.reason


def test_a_refused_theta_is_insufficient_with_its_reason(market_theta, halts, monkeypatch) -> None:
    base = _events([0.25] * 60)
    db = _LiveDb(cohort=base.cohort, captures=base.captures)
    db.prereg = _prereg(market_theta[0], market_theta[1], incumbent_id="weather_v1")
    out = _live(db, market_theta, monkeypatch)
    assert out.verdict == lc.INSUFFICIENT and not out.passed
    assert "is not the family's parent" in out.reason


def test_control_no_pre_registration_is_still_insufficient(
    market_theta, halts, monkeypatch
) -> None:
    """CONTROL (passes before and after): an unregistered trial never confirms."""
    db = _LiveDb(cohort=[], captures={})
    db.prereg = None
    out = _live(db, market_theta, monkeypatch)
    assert out.verdict == lc.NO_PRE_REGISTRATION and not out.passed
