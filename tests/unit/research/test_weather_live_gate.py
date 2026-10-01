"""RSI S2': the weather LIVE gate confirms a promoted θ on post-flip evidence only.

Before this, ``LIVE_GATE_DOMAINS`` left weather out, so every weather shadow read
``insufficient_deferred_domain`` forever: a θ that cleared RSI PR-3b's tournament gate
could never be confirmed. The gate applies the promoted θ to the ``weather_baseline``
cohort's cells recorded STRICTLY after the trial's frozen registration, paired against
the incumbent on exactly those cells, with PR-3b's own bootstrap-t lower bound.

Everything runs through the real population loader (``load_weather_fitness_rows``), the
real event filter and pairing (``_challenger_events``, ``_paired_entry``), the real
statistic (``own_bootstrap_t_lb``) and the real decision rule, on the scorer's own fake
database (``test_weather_venue_fitness._FakeDB``) made to honour the cohort statement's
window (:class:`_WindowedDB`): the base fake returns every row whatever window it is
asked about, so a gate that asked about the wrong window still saw its evidence (S2'
round 1: the end-to-end tests ran on an inverted window, flip 10-01 to a wall-clock
as_of of 09-26, and passed). The end-to-end tests pin the evaluation instant
(``now=AS_OF``). Each non-control test fails at a0876d413 (RSI PR-3b's head), where the
module does not exist and weather is deferred.

The fixture events are two-leg ladders, the YES leg quoted at 80c, so for the pure
market θ (a, b) = (0, 1) every event's gain is exactly ``(1 - p_yes)^2 - 0.04``, and a
test sets each event's gain by choosing the incumbent's ``p_yes``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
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
#: The evaluation instant every test measures at: 40 days after the flip.
AS_OF = FLIP + timedelta(days=40)
#: Look-1 for the 60-event, 12-date fixture: its last event settles on day 13 at 14:00Z,
#: so the 14th daily look is the first holding all 60.
LOOK1 = FLIP + timedelta(days=14)
FIRST_DAY = date(2026, 10, 2)
MID_YES = 80  # cents: the market's YES mid on every fixture event
MARKET = (0.0, 1.0)  # the committed pure-market θ (FAMILY_GRID_V1's (w, s) = (1, 1))


@dataclass
class _WindowedDB(_FakeDB):
    """The scorer's fake, answering the cohort statement over the window it is ASKED
    about, as the SQL does: rows settled in ``[window_start, window_end)`` and predicted
    at or after the scorer's epoch, for the baseline cohort's strategy only.

    And the venue's side AS OF the instant it is asked about, as the SQL does
    (``fetched_at <= as_of``): ``captured_at`` maps a ticker to its FIRST capture (the leg
    is known from then), ``verdict_at`` to the capture carrying its verdict (default: the
    first); a ticker absent from both was captured, with its verdict, before anything
    here. ``corrections`` are LATER finalized captures of a ticker, ``(result, fetched_at)``
    (a re-ask after finalization, #2396): counted from their own instant."""

    captured_at: dict[str, datetime] = field(default_factory=dict)
    verdict_at: dict[str, datetime] = field(default_factory=dict)
    corrections: dict[str, list[tuple[str, datetime]]] = field(default_factory=dict)

    def _verdicts(self, domain: str, keys: list[str], as_of: datetime | None) -> list[dict]:
        """The verdict statement's answer with each correction fetched by ``as_of`` (all of
        them when None) counted beside the ticker's own captures."""
        from sibyl.reality import determination_store as ds

        saved = self.captures
        self.captures = {
            t: list(v)
            + [r for r, at in self.corrections.get(t, []) if as_of is None or at <= as_of]
            for t, v in saved.items()
        }
        try:
            return super().fetch_all_dicts(ds._VERDICTS_FOR_TICKERS, (domain, keys))
        finally:
            self.captures = saved

    def _known(self, ticker: str, as_of: datetime) -> bool:
        return self.captured_at.get(ticker, datetime.min.replace(tzinfo=UTC)) <= as_of

    def _said(self, ticker: str, as_of: datetime) -> bool:
        at = self.verdict_at.get(ticker, self.captured_at.get(ticker))
        return (at or datetime.min.replace(tzinfo=UTC)) <= as_of

    def fetch_all_dicts(self, query, params=None):  # noqa: ANN001, ANN201
        from sibyl.reality import determination_store as ds

        if query is wf._EVENT_LEGS_SQL_AS_OF:
            patterns, as_of = params
            rows = super().fetch_all_dicts(wf._EVENT_LEGS_SQL, (patterns,))
            return [r for r in rows if self._known(r["ticker"], as_of)]
        if query is ds._VERDICTS_FOR_TICKERS_AS_OF:
            domain, keys, as_of = params
            return self._verdicts(domain, [k for k in keys if self._said(k, as_of)], as_of)
        if query is ds._VERDICTS_FOR_TICKERS:
            domain, keys = params
            return self._verdicts(domain, list(keys), None)
        rows = super().fetch_all_dicts(query, params)
        if query is wf._COHORT_SQL:
            strategy, start, end, epoch = params
            assert strategy == wf.COHORT_STRATEGY, strategy
            rows = [
                r for r in rows if start <= r["settled_at"] < end and r["predicted_at"] >= epoch
            ]
        return rows


def _p_yes_for_gain(gain: float) -> float:
    """The incumbent's P(YES) that gives the market θ exactly ``gain`` on one event."""
    return 1.0 - math.sqrt(gain + (1.0 - MID_YES / 100) ** 2)


def _merge(*dbs: _FakeDB, **kw: Any) -> _WindowedDB:
    return _WindowedDB(
        cohort=[r for db in dbs for r in db.cohort],
        captures={t: v for db in dbs for t, v in db.captures.items()},
        **kw,
    )


def _events(
    gains: list[float],
    *,
    n_dates: int | None = None,
    at: datetime | None = None,
    first_day: date = FIRST_DAY,
) -> _WindowedDB:
    """One two-leg event per gain: city-major over consecutive target dates from
    ``FIRST_DAY`` (5 cities a date, so ``len(gains)`` events span ceil(n/5) dates), or
    over exactly ``n_dates`` dates when given. Each pass is at 12:00Z on its target date,
    before every fixture city's forecast cutoff, unless ``at`` pins them all; each event
    settles at 14:00Z the day after its target date."""
    db = _WindowedDB(cohort=[])
    per_date = len(CITIES)
    for i, gain in enumerate(gains):
        d_idx = (i % n_dates) if n_dates else (i // per_date)
        c_idx = (i // n_dates) if n_dates else (i % per_date)
        city = CITIES[c_idx]
        day = first_day + timedelta(days=d_idx)
        event = f"WX:DAILY_HIGH:{day.isoformat()}:{city}"
        stamp = at or datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC)
        settled = datetime(day.year, day.month, day.day, 14, 0, tzinfo=UTC) + timedelta(days=1)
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
                    "settled_at": settled,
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
        "as_of": AS_OF,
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
    # event set, PAIRED_GATE_V1's n_boot, and the tail alpha, on the events in the gate's
    # CANONICAL order (sorted by key: the bootstrap resamples by position). Any drift in
    # what the gate feeds it, its order included, moves the bound.
    spec = pg.PAIRED_GATE_V1
    pairs = sorted(
        (
            f"WX:DAILY_HIGH:{(FIRST_DAY + timedelta(days=i // 5)).isoformat()}:{CITIES[i % 5]}",
            g,
        )
        for i, g in enumerate(gains)
    )
    keys = [k for k, _ in pairs]
    seed = pg.bootstrap_seed(wp.FAMILY_TAG, FLIP.isoformat(), keys, spec)
    measured = [(1.0 - _p_yes_for_gain(g)) ** 2 - 0.04 for _, g in pairs]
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
    pc = _compare(_events(gains, n_dates=10), market_theta, min_n=10)
    # At look-1 (all 10 events, 10 dates): look-1's own final non-pass.
    assert pc.verdict_inputs["look1_reached"] is True and pc.n_matched == 10
    assert pc.delta_ci_low is None and not pc.sufficient
    json.dumps(pc.to_dict(), allow_nan=False)
    assert _decide(pc, min_n=10).verdict == lc.INSUFFICIENT


def test_a_theta_that_does_not_beat_the_incumbent_is_refused(market_theta) -> None:
    gains = [0.01 * ((i % 5) - 2) for i in range(60)]  # mean 0: a tie
    lc_ = _decide(_compare(_events(gains), market_theta))
    assert lc_.verdict == lc.FAIL_SUPERIORITY and not lc_.passed


def _arrangements(gains: list[float]) -> list[list[float]]:
    """The same multiset of gains assigned to the fixture's events three ways: as given,
    reversed, and interleaved. Each puts different events (so different canonical bootstrap
    positions) on each value."""
    return [gains, gains[::-1], gains[1::2] + gains[::2]]


def test_the_c1_shape_is_bounded_below_its_mean(market_theta) -> None:
    """RSI PR-3b round 2's C1 (a degenerate-replicate fail-open), at the gate's size: with 6
    zeros in 60, about 18 of the 10,000 resamples are all 0.025 (zero se). Dropping them
    made the bound EQUAL the mean (0.0225); scoring them by sign keeps it clearly below.
    Asserted for every arrangement of the gains over the events.

    This pins the bound, not a verdict. A two-valued sample's bootstrap-t bound is
    QUANTIZED (each resample's t depends only on how many zeros it drew), and this
    fixture's two adjacent levels, 0.0197 and 0.0208, straddle the 0.02 margin: which one
    an arrangement lands on is position luck. (Measured with PR-3b's statistic: 40 of 40
    random arrangements, each under its own bootstrap seed, gave 0.01971; the fixture's canonical order gives 0.02078. Before the canonical order it read
    0.0197 by where its rows arrived: round 2's P5.)"""
    for gains in _arrangements([0.025] * 54 + [0.0] * 6):
        pc = _compare(_events(gains), market_theta)
        assert pc.mean_delta == pytest.approx(0.0225)
        assert pc.delta_ci_low is not None and pc.delta_ci_low < pc.mean_delta - 0.001


def test_a_mean_above_the_margin_with_a_bound_clearly_below_it_fails_in_every_order(
    market_theta,
) -> None:
    """The verdict pin the C1 shape cannot give: mean 0.0207, above the 0.02 margin, and a
    bound about 0.0172 (measured over 40 random arrangements, each under its own bootstrap
    seed), far from any quantization
    edge. FAIL_SUPERIORITY for every arrangement over the events and for two permutations of
    the cohort rows (which the canonical order makes bit-identical)."""
    base = [0.031] * 40 + [0.0] * 20
    for gains in _arrangements(base):
        db = _events(gains)
        rows = db.cohort
        for cohort in (rows, rows[::-1], rows[1::2] + rows[::2]):
            pc = _compare(
                _WindowedDB(cohort=list(cohort), captures=dict(db.captures)), market_theta
            )
            assert pc.mean_delta == pytest.approx(0.02067, abs=1e-5)
            assert pc.delta_ci_low is not None and pc.delta_ci_low < 0.019, pc.delta_ci_low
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
    # Look-1 is reached at EXACTLY the floor (>=, not >): 7 dates are a look-1, 6 are not.
    assert pc.verdict_inputs["look1_reached"] is (n_dates == 7)
    assert _decide(pc, min_n=10).verdict == expected


def test_superiority_is_strictly_above_the_margin(market_theta) -> None:
    """The frozen margin is 0.02: a bound AT it is not superiority, the next float up is."""
    import dataclasses

    pc = _compare(_events([0.20 + 0.01 * (i % 10) for i in range(60)]), market_theta)
    at_margin = dataclasses.replace(pc, delta_ci_low=0.02)
    above = dataclasses.replace(pc, delta_ci_low=math.nextafter(0.02, 1.0))
    assert _decide(at_margin).verdict == lc.FAIL_SUPERIORITY
    assert _decide(above).verdict == lc.PASS_SUPERIORITY


def test_a_theta_that_errors_on_one_event_is_not_scored_on_the_rest(
    market_theta, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipping the event θ cannot price would score θ on the events it chose to answer."""
    from sibyl.research import weather_predictor as wp

    real = wf._paired_entry
    failed: list[str] = []

    def _fails_once(predictor, key, rows):  # noqa: ANN001, ANN202
        if not failed:
            failed.append(key)
            raise wp.PredictorOutputError("θ returned no probability for this event")
        return real(predictor, key, rows)

    monkeypatch.setattr(wf, "_paired_entry", _fails_once)
    out = _compare(_events([0.20 + 0.01 * (i % 10) for i in range(61)]), market_theta)
    assert failed and isinstance(out, str) and out.startswith("FAIL-CLOSED predictor output")


def test_unquoted_events_are_left_out_never_counted_as_a_mismatch(market_theta) -> None:
    """The tournament's rule leaves out an event whose priced cell has no quote, for both
    sides alike: the gate records it, and the frozen mismatch cap never sees it."""
    good = _events([0.25] * 5)
    unquoted = _events([0.25] * 5, first_day=date(2026, 10, 20))
    for r in unquoted.cohort:
        if r["contract_id"].endswith("-B60.5"):
            r["quote_bid_cents"] = r["quote_ask_cents"] = None
    pc = _compare(_merge(good, unquoted), market_theta, min_n=2)
    assert pc.n_matched == 5 and pc.verdict_inputs["excluded_unquoted"] == 5
    assert pc.n_dropped_universe_mismatch == 0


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
    pc = _compare(_merge(after, at, before), market_theta, min_n=2)
    assert pc.n_matched == 5
    assert pc.verdict_inputs["excluded_at_registration"] == 5
    assert pc.verdict_inputs["excluded_pre_registration"] == 5
    assert pc.mean_delta == pytest.approx(0.25)


def test_the_cohort_is_read_over_the_trials_window_only(market_theta) -> None:
    """``[registered_at, as_of)`` by ``settled_at``: an event that settles after the
    evaluation instant is not evidence yet, however it was predicted."""
    inside = _events([0.25] * 5)
    late = _events([0.0] * 5, first_day=AS_OF.date())  # settles the day after AS_OF
    db = _merge(inside, late)
    pc = _compare(db, market_theta, min_n=2)
    # One target date: look-1 is never reached, so the last daily look (AS_OF, the 40th)
    # is the one reported, and it is the last one the cohort was asked about.
    assert pc.verdict_inputs["look1_reached"] is False
    assert pc.verdict_inputs["window"] == [FLIP.isoformat(), AS_OF.isoformat()]
    assert db.cohort_params == (wf.COHORT_STRATEGY, FLIP, AS_OF, wf.WEATHER_FITNESS_EPOCH_UTC)
    assert pc.n_matched == 5 and pc.mean_delta == pytest.approx(0.25)


@pytest.mark.parametrize(("age_h", "n"), [(1, 0), (25, 60)])
def test_a_label_determined_but_not_final_waits_its_24_hours(market_theta, age_h, n) -> None:
    """The settler's finality policy, on the evaluation instant's clock: a venue result
    captured only as DETERMINED counts once it is 24 h old at ``as_of``, not before."""
    base = _events([0.20 + 0.01 * (i % 10) for i in range(60)])
    since = {t: AS_OF - timedelta(hours=age_h) for t in base.captures}
    pc = _compare(_merge(base, determined_since=since), market_theta)
    assert pc.n_matched == n


# ── one look decides: look-1 (no optional stopping) ─────────────────────────────


WINNERS = [0.20 + 0.01 * (i % 10) for i in range(60)]
TIE = [0.01 * ((i % 5) - 2) for i in range(60)]  # mean 0


def test_look1_is_the_first_daily_look_holding_both_floors(market_theta) -> None:
    pc = _compare(_events(WINNERS), market_theta)
    vi = pc.verdict_inputs
    assert vi["look1_reached"] is True and vi["look_grid_index"] == 14
    assert vi["window"] == [FLIP.isoformat(), LOOK1.isoformat()]
    assert vi["as_of"] == AS_OF.isoformat() and pc.n_matched == 60


@pytest.mark.parametrize(
    ("first", "later", "verdict"),
    [(TIE, WINNERS, lc.FAIL_SUPERIORITY), (WINNERS, TIE, lc.PASS_SUPERIORITY)],
    ids=["a-look1-fail-stays-failed", "a-look1-pass-stays-passed"],
)
def test_evidence_after_look1_never_redecides(market_theta, first, later, verdict) -> None:
    """Sixty more events after look-1, which alone would decide the other way: the
    verdict is still look-1's, on look-1's 60 events."""
    after = _events(later, first_day=date(2026, 10, 16))  # settle by 10-28, before AS_OF
    pc = _compare(_merge(_events(first), after), market_theta)
    assert pc.n_matched == 60 and pc.verdict_inputs["window"][1] == LOOK1.isoformat()
    assert _decide(pc).verdict == verdict
    # CONTROL: the later 60 alone ARE a look-1, and decide the other way.
    alone = _compare(after, market_theta)
    assert _decide(alone).verdict != verdict and alone.n_matched == 60


@pytest.mark.parametrize(
    ("as_of", "reached", "n"),
    [(LOOK1 - timedelta(hours=4), False, 55), (LOOK1, True, 60)],
    ids=["between-two-looks", "at-look-1"],
)
def test_sixty_events_between_two_daily_looks_are_not_yet_look1(
    market_theta, as_of: datetime, reached: bool, n: int
) -> None:
    """At 20:00Z on day 13 the window [flip, as_of) already holds all 60 events (the
    last settled at 14:00Z), but the latest daily look (day 13, 00:00Z) holds 55: not
    look-1 yet. The next look is."""
    pc = _compare(_events(WINNERS), market_theta, as_of=as_of)
    assert pc.verdict_inputs["look1_reached"] is reached and pc.n_matched == n
    assert _decide(pc).verdict == (lc.PASS_SUPERIORITY if reached else lc.INSUFFICIENT)


def test_before_the_first_daily_look_there_is_nothing_to_measure(market_theta) -> None:
    out = _compare(_events(WINNERS), market_theta, as_of=FLIP + timedelta(hours=23))
    assert isinstance(out, str) and out.startswith("look-1 not reached")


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


def test_a_retired_theta_is_reproduced_on_request(market_theta) -> None:
    """PR-B round 2 (item 4): the scorecard's M4 replays the ARCHIVED look-1 whatever the
    θ's status is now. A reproduction read skips ONLY the retirement refusal, and it is
    the same comparison as before the retirement."""
    name, _version, reg = market_theta
    events = _events([0.25] * 60)
    before = _compare(events, market_theta)
    assert not isinstance(before, str), before
    reg.promote(name, "deprecated")
    assert _compare(events, market_theta).startswith("RETIRED")  # the gate's own read
    after = _compare(events, market_theta, for_reproduction=True)
    assert not isinstance(after, str), after
    assert after.verdict_inputs == before.verdict_inputs


def test_the_live_gate_can_never_ask_for_a_reproduction() -> None:
    """tau (item 4): ``for_reproduction`` is the scorecard's read-only replay. No call in
    src/ may pass it, or splat keywords into the comparison (a splat could carry it)."""
    import ast
    from pathlib import Path

    root = Path(wlg.__file__).resolve().parents[3]

    def calls(path: Path) -> list[ast.Call]:
        found = []
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                if name == "weather_live_comparison":
                    found.append(node)
        return found

    offenders, n_src = [], 0
    for path in (root / "src").rglob("*.py"):
        for node in calls(path):
            n_src += 1
            if any(k.arg is None or k.arg == "for_reproduction" for k in node.keywords):
                offenders.append(f"{path.relative_to(root)}:{node.lineno}")
    assert n_src >= 1, "the live gate's call was not found: the scan proves nothing"
    assert offenders == []
    # CONTROL: the scorecard's probe does pass it, so the scan can see the keyword.
    (probe,) = calls(root / "scripts" / "check_v111_weather.py")
    assert any(k.arg == "for_reproduction" for k in probe.keywords)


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
    predictor = wp.canonical_predictor(*MARKET)
    rnd = wf.score_round_for_weather_challenger(
        challenger_name=name,
        predictor=predictor,
        predictor_digest=wp.predictor_digest(predictor),
        registered_at=FLIP.isoformat(),
        as_of=AS_OF.isoformat(),
        window_days=40,
        db=db,
    )
    pc = _compare(db, market_theta, min_n=2)
    round_pairs = {e[0]: (e[1], e[2]) for e in rnd.paired["events"]}
    assert pc.n_matched == len(round_pairs) == 20
    gate_gain = {k: b - c for k, (b, c) in round_pairs.items()}
    assert pc.mean_delta == pytest.approx(sum(gate_gain.values()) / 20)
    assert pc.verdict_inputs["event_set_sha256"] == pg.event_set_sha256(list(round_pairs))


def test_with_a_rest_cell_the_population_still_equals_the_round(market_theta) -> None:
    """Each event also has a leg the venue captured and the cohort never priced, so the
    tournament builds a REST cell for it. The gate scores the same cells: the same
    events and the same mean gain, to the last bit."""
    from sibyl.research import weather_predictor as wp

    name, _version, _reg = market_theta
    db = _WindowedDB(cohort=[])
    for i in range(20):
        day = FIRST_DAY + timedelta(days=i // 5)
        city = CITIES[i % 5]
        prefix = f"KXHIGH{city}-26{day.strftime('%b').upper()}{day.day:02d}"
        stamp = datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC)
        p = 0.3 + 0.02 * (i % 5)
        for leg, prob, mid, verdict in (("B60.5", p, 70, "yes"), ("T61", 0.9 - p, 20, "no")):
            db.cohort.append(
                {
                    "contract_id": f"{prefix}-{leg}",
                    "event_ticker": f"WX:DAILY_HIGH:{day.isoformat()}:{city}",
                    "predicted_at": stamp,
                    "predicted_prob": prob,
                    "side": "yes",
                    "quote_bid_cents": mid - 1,
                    "quote_ask_cents": mid + 1,
                    "settled_at": stamp + timedelta(days=1),
                }
            )
            db.captures[f"{prefix}-{leg}"] = [verdict]
        db.captures[f"{prefix}-B58.5"] = ["no"]  # captured, never priced: the rest cell
    predictor = wp.canonical_predictor(*MARKET)
    rnd = wf.score_round_for_weather_challenger(
        challenger_name=name,
        predictor=predictor,
        predictor_digest=wp.predictor_digest(predictor),
        registered_at=FLIP.isoformat(),
        as_of=AS_OF.isoformat(),
        window_days=40,
        db=db,
    )
    pc = _compare(db, market_theta, min_n=2)
    pairs = {e[0]: (e[1], e[2]) for e in rnd.paired["events"]}
    assert pc.n_matched == len(pairs) == 20
    assert pc.mean_delta == pytest.approx(sum(b - c for b, c in pairs.values()) / 20, abs=1e-12)


# ── live_confirmation end to end: pre-registration → weather branch → verdict ─────


class _LiveDb(_WindowedDB):
    """The windowed fake plus the frozen pre-registration row."""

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
def halts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Records every halt check asked (domain, window, env); answers "no halt"."""
    asked: list[dict[str, Any]] = []

    def _was_halted(db, *, domain, start, end, env, strict=False):  # noqa: ANN001
        asked.append({"domain": domain, "start": start, "end": end, "env": env, "strict": strict})
        return False

    monkeypatch.setattr(lc, "was_halted_during", _was_halted)
    return asked


def _live(db: _LiveDb, theta: tuple[str, int, Any], monkeypatch, **kw: Any) -> lc.LiveConfirmation:
    """``live_confirmation`` for the θ, evaluated at ``AS_OF`` unless ``now`` is given."""
    from sibyl.research import weather_predictor as wp

    name, version, reg = theta
    monkeypatch.setattr(wp, "scoring_registry", lambda: reg)
    return lc.live_confirmation(
        db, domain="weather", challenger_id=name, challenger_version=version,
        **{"now": AS_OF, **kw},
    )  # fmt: skip


def _live_db(base: _FakeDB, theta: tuple[str, int, Any], **over: Any) -> _LiveDb:
    db = _LiveDb(cohort=base.cohort, captures=base.captures, determined_since=base.determined_since)
    db.prereg = _prereg(theta[0], theta[1], **over)
    return db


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
    # The halt check was asked about weather's own halts, in the measured env, over
    # exactly the window the verdict was decided on: from the flip to LOOK-1 (the 14th
    # daily look, the first holding all 60 events), not to the evaluation instant.
    # ...and STRICTLY: a single-look decision is final, so an unreadable halt history must
    # not read as "no halt".
    assert halts == [
        {"domain": "weather", "start": FLIP, "end": LOOK1, "env": "paper", "strict": True}
    ]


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


def test_live_confirmation_refuses_a_tie(market_theta, halts, monkeypatch) -> None:
    """A θ with n >= min_n that does not beat the incumbent is FAIL, end to end."""
    db = _live_db(_events([0.01 * ((i % 5) - 2) for i in range(60)]), market_theta)
    out = _live(db, market_theta, monkeypatch)
    assert out.verdict == lc.FAIL_SUPERIORITY and not out.passed and out.n_matched == 60


def test_a_fault_in_the_weather_read_is_insufficient_never_a_pass(
    market_theta, halts, monkeypatch
) -> None:
    """The gate lets an unexpected fault raise; the branch turns it into INSUFFICIENT."""

    def _boom(*_a: Any, **_k: Any) -> float:
        raise RuntimeError("bootstrap exploded")

    monkeypatch.setattr(pg, "own_bootstrap_t_lb", _boom)
    winners = [0.20 + 0.01 * (i % 10) for i in range(60)]
    with pytest.raises(RuntimeError, match="bootstrap exploded"):
        _compare(_events(winners), market_theta)
    out = _live(_live_db(_events(winners), market_theta), market_theta, monkeypatch)
    assert out.verdict == lc.INSUFFICIENT and not out.passed
    assert "weather live read raised: RuntimeError: bootstrap exploded" in out.reason


@pytest.mark.parametrize("offset_h", [0, -48])
def test_winners_predicted_at_or_before_the_flip_never_reach_the_verdict(
    market_theta, halts, monkeypatch, offset_h: int
) -> None:
    """60 winning events, every one predicted AT the flip or two days before it, settled
    after it: none is post-flip evidence."""
    winners = [0.20 + 0.01 * (i % 10) for i in range(60)]
    base = _events(winners, at=FLIP + timedelta(hours=offset_h))
    out = _live(_live_db(base, market_theta), market_theta, monkeypatch)
    assert out.verdict == lc.INSUFFICIENT and not out.passed and out.n_matched == 0


@pytest.mark.parametrize(("age_h", "verdict"), [(1, lc.INSUFFICIENT), (25, lc.PASS_SUPERIORITY)])
def test_live_confirmation_waits_for_final_labels(
    market_theta, halts, monkeypatch, age_h: int, verdict: str
) -> None:
    """The evaluation instant is the finality clock: labels DETERMINED 1 h before it do
    not score yet; 25 h before it they do."""
    base = _events([0.20 + 0.01 * (i % 10) for i in range(60)])
    since = {t: AS_OF - timedelta(hours=age_h) for t in base.captures}
    out = _live(
        _live_db(_merge(base, determined_since=since), market_theta), market_theta, monkeypatch
    )
    assert out.verdict == verdict


@pytest.mark.parametrize(
    ("live", "n_events", "n_dates", "verdict"),
    [
        # A lax live config cannot pass what the frozen 60/60/0.02 holds (35 events)...
        ((10, 10, 0.0), 35, 7, lc.INSUFFICIENT),
        # ...and a strict one cannot hold what the frozen bar passes.
        ((999, 999, 0.5), 60, 12, lc.PASS_SUPERIORITY),
    ],
)
def test_the_frozen_bar_decides_never_the_live_config(
    market_theta,
    halts,
    monkeypatch,
    live: tuple[int, int, float],
    n_events: int,
    n_dates: int,
    verdict: str,
) -> None:
    min_n, superiority_n, margin = live
    config = lc.LiveGateConfig(
        min_n=min_n, superiority_n=superiority_n, epsilon_degradation=0.02, margin=margin
    )
    base = _events([0.20 + 0.01 * (i % 7) for i in range(n_events)], n_dates=n_dates)
    out = _live(_live_db(base, market_theta), market_theta, monkeypatch, config=config)
    assert out.n_matched == n_events and out.verdict == verdict


@pytest.mark.parametrize("superiority_n", [100, 40], ids=["above-min-n", "below-min-n"])
@pytest.mark.parametrize("gains", [TIE, WINNERS], ids=["tie", "winners"])
def test_a_single_look_trial_not_frozen_at_superiority_is_refused(
    market_theta, halts, monkeypatch, gains: list[float], superiority_n: int
) -> None:
    """Round-2 verify P6: with a frozen superiority_n above min_n, look-1 would be judged
    on non-inferiority, so a TIE would be a final PASS. Refused (INSUFFICIENT, naming
    both numbers) and never decided, whatever the evidence. Below min_n (round-3 N16) the
    trial was frozen on a bar look-1 never uses: refused the same way."""
    db = _live_db(_events(gains), market_theta, superiority_n=superiority_n)
    out = _live(db, market_theta, monkeypatch)
    assert out.verdict == lc.INSUFFICIENT and not out.passed
    assert f"superiority_n={superiority_n}" in out.reason and "min_n=60" in out.reason


def test_an_unparseable_registration_is_insufficient_never_a_judgement(
    market_theta, halts, monkeypatch
) -> None:
    """No flip instant, no post-flip window: a refusal with its reason, never FAIL (which
    would retire a paper_active θ) and never a window reaching back before the flip."""
    winners = _events([0.20 + 0.01 * (i % 10) for i in range(60)], at=FLIP - timedelta(days=2))
    db = _live_db(winners, market_theta, registered_at="not-a-timestamp")
    out = _live(db, market_theta, monkeypatch)
    assert out.verdict == lc.INSUFFICIENT and not out.passed
    assert "'not-a-timestamp' is unparseable" in out.reason


def test_live_confirmation_keeps_a_look1_fail_after_later_winners(
    market_theta, halts, monkeypatch
) -> None:
    """End to end: FAIL at look-1, then sixty winners. Asked 40 days after the flip, the
    verdict is still look-1's FAIL."""
    later = _events(WINNERS, first_day=date(2026, 10, 16))
    out = _live(_live_db(_merge(_events(TIE), later), market_theta), market_theta, monkeypatch)
    assert out.verdict == lc.FAIL_SUPERIORITY and out.n_matched == 60


@pytest.mark.parametrize(
    ("halt_at", "verdict"),
    [
        (FLIP + timedelta(days=10), lc.INSUFFICIENT_DATA_QUALITY_HALT),
        (FLIP + timedelta(days=20), lc.PASS_SUPERIORITY),
    ],
    ids=["halt-inside-look1", "halt-after-look1"],
)
def test_only_a_halt_inside_look1s_window_taints_it(
    market_theta, monkeypatch, halt_at: datetime, verdict: str
) -> None:
    monkeypatch.setattr(
        lc,
        "was_halted_during",
        lambda db, *, domain, start, end, env, strict=False: start <= halt_at < end,
    )
    out = _live(_live_db(_events(WINNERS), market_theta), market_theta, monkeypatch)
    assert out.verdict == verdict


def _canary_on_the_real_gate(
    market_theta,
    monkeypatch,
    tmp_path: Path,
    store: Any,
    *,
    halt_at: datetime | None = None,
    db: _LiveDb | None = None,
    real_halt_read: bool = False,
    now: datetime = AS_OF,
) -> dict[str, Any]:
    """One canary pass for the θ as a weather shadow at ``now = AS_OF``, its live verdict
    from the REAL gate (``live_confirmation`` on ``db``; 60 winners by default, look-1 at
    LOOK1), with the canary's own clock forwarded. The halt read is patched to a halt at
    ``halt_at`` (or none), unless ``real_halt_read``: then the REAL ``was_halted_during``
    reads ``db``. The registry file persists across passes in one test.

    ``store`` is the canary's decision store (RSI S3a-2a): the modelled PostgreSQL of
    ``tests/unit/autopilot/test_single_look_canary.py``, holding ``live_gate_decisions`` and
    answering the θ's pre-registration from the gate's own frozen row."""
    from sibyl.autopilot import retrain_loop as rl
    from sibyl.models.registry import ModelRegistry
    from sibyl.research import tournament as tournament_mod
    from sibyl.research import weather_predictor as wp

    from ..autopilot.test_canary_mandatory_no_live_gate import _beats, _cfg, _entry

    name, version, theta_reg = market_theta
    reg = ModelRegistry(path=tmp_path / "canary_registry.json", backend="json")
    if reg.get("weather_v2") is None:
        reg.register(_entry("weather_v2", "weather", 2, tmp_path, status="production"))
        reg.register(
            _entry(name, "weather", version, tmp_path, status="shadow_production", age_weeks=5)
        )
    if not real_halt_read:
        monkeypatch.setattr(
            lc,
            "was_halted_during",
            lambda db, *, domain, start, end, env, strict=False: (
                halt_at is not None and start <= halt_at < end
            ),
        )
    monkeypatch.setattr(wp, "scoring_registry", lambda: theta_reg)
    # Edge A's Layer-0 read: never the checkout's state file. And no real page.
    monkeypatch.setattr(tournament_mod, "WEATHER_VENUE_STATE_PATH", tmp_path / "no_state.json")
    monkeypatch.setattr("sibyl.autopilot.single_look_canary._notify", lambda *a, **kw: True)
    live_db = db if db is not None else _live_db(_events(WINNERS), market_theta)
    store.clock = now
    store.prereg[("weather", name, int(version))] = dict(live_db.prereg or {})
    return rl.canary_check(
        "weather",
        _cfg(tmp_path, "mandatory"),
        reg,
        now=now,
        db=store,
        metric_lookup=_beats(name),
        live_confirmation_fn=lambda **kw: lc.live_confirmation(live_db, **kw),
    )


def _store() -> Any:
    from ..autopilot.test_single_look_canary import _Db

    return _Db(AS_OF)


@pytest.mark.parametrize(
    ("halt_at", "outcome", "reason_code"),
    [
        (FLIP + timedelta(days=10), "INSUFFICIENT", "halted_in_look1_window"),
        (FLIP + timedelta(days=20), "PASS", lc.PASS_SUPERIORITY),
    ],
    ids=["halt-inside-look1", "control-halt-after-look1"],
)
def test_the_canary_records_the_real_look1_with_its_halt_scope(
    market_theta, monkeypatch, tmp_path: Path, halt_at: datetime, outcome: str, reason_code: str
) -> None:
    """Gate to canary to the decision store, end to end: a halt inside look-1's window is
    recorded as look-1's FINAL INSUFFICIENT; one after it has no effect on the record."""
    store = _store()
    result = _canary_on_the_real_gate(market_theta, monkeypatch, tmp_path, store, halt_at=halt_at)
    assert result["shadow"]["decision"] == "hold", result
    (row,) = store.store.values()
    assert (row["outcome"], row["reason_code"]) == (outcome, reason_code)
    assert row["window_end"] == LOOK1.isoformat()


def test_dropping_the_halt_after_the_record_cannot_redecide_end_to_end(
    market_theta, monkeypatch, tmp_path: Path
) -> None:
    """The halt evidence disappears after the canary recorded the tainted look-1: the real
    gate now reads PASS, and the first record still stands."""
    store = _store()
    _canary_on_the_real_gate(
        market_theta, monkeypatch, tmp_path, store, halt_at=FLIP + timedelta(days=10)
    )
    r2 = _canary_on_the_real_gate(market_theta, monkeypatch, tmp_path, store, halt_at=None)
    assert store.attempts == ["INSUFFICIENT", "PASS"]
    (row,) = store.store.values()
    assert (row["outcome"], row["reason_code"]) == ("INSUFFICIENT", "halted_in_look1_window")
    assert r2["shadow"]["look1_drift"]["recompute"]["outcome"] == "PASS", r2


# ── round-2 verify: row order (C2), act once (C3), a strict halt read (C4) ─────────


@pytest.mark.parametrize("order", ["reversed", "interleaved"])
def test_the_bound_does_not_depend_on_the_databases_row_order(market_theta, order: str) -> None:
    """C2 (P4/P5): the cohort statement has no ORDER BY and the bootstrap resamples by
    POSITION, so the same ledger in another row order used to give another bound, and at
    the margin another verdict. Events and their rows are now put in a canonical order:
    the bound is bit-identical. "interleaved" also splits each event's legs apart."""
    a = _events(WINNERS)
    rows = list(reversed(a.cohort)) if order == "reversed" else a.cohort[1::2] + a.cohort[::2]
    b = _WindowedDB(cohort=rows, captures=dict(a.captures))
    pa, pb = _compare(a, market_theta), _compare(b, market_theta)
    for k in ("event_set_sha256", "seed", "window", "n_events"):
        assert pa.verdict_inputs[k] == pb.verdict_inputs[k], k
    assert pa.delta_ci_low == pb.delta_ci_low and pa.mean_delta == pb.mean_delta
    assert _decide(pa).verdict == _decide(pb).verdict == lc.PASS_SUPERIORITY


def test_a_halted_first_record_is_never_revoked_by_a_later_read_end_to_end(
    market_theta, monkeypatch, tmp_path: Path
) -> None:
    """C3 (P1): a TIE whose look-1 was halted is recorded INSUFFICIENT. The next run's halt
    read no longer sees the halt, so the recompute reads FAIL: the first record stands (the
    drift is reported), no revoke."""
    db = _live_db(_events(TIE), market_theta)
    store = _store()
    r1 = _canary_on_the_real_gate(
        market_theta, monkeypatch, tmp_path, store, halt_at=FLIP + timedelta(days=10), db=db
    )
    r2 = _canary_on_the_real_gate(market_theta, monkeypatch, tmp_path, store, db=db)
    assert r1["shadow"]["decision"] == "hold"
    assert store.attempts == ["INSUFFICIENT", "FAIL"]
    assert r2["shadow"]["decision"] == "hold", r2
    assert r2["shadow"]["look1_drift"]["recompute"]["outcome"] == "FAIL", r2
    (row,) = store.store.values()
    assert (row["outcome"], row["reason_code"]) == ("INSUFFICIENT", "halted_in_look1_window")


def test_a_pass_first_record_is_never_revoked_after_a_retroactive_edit_end_to_end(
    market_theta, monkeypatch, tmp_path: Path
) -> None:
    """C3 (P3): look-1 PASSes and is recorded. A retroactive quarantine of 30 in-window
    events then moves look-1 onto a later, losing sample, and the recompute reads FAIL:
    the first record stands, no revoke. The drift is reported (and M4 sees it)."""
    modest = [0.03 + 0.01 * (i % 5) for i in range(60)]
    head = _events(modest)
    post = _events([-0.035 + 0.005 * (i % 3) for i in range(60)], first_day=date(2026, 10, 16))
    store = _store()
    r1 = _canary_on_the_real_gate(
        market_theta, monkeypatch, tmp_path, store, db=_live_db(_merge(head, post), market_theta)
    )
    events_in_order = list(dict.fromkeys(r["event_ticker"] for r in head.cohort))
    gone = set(events_in_order[:30])
    edited = _live_db(_merge(head, post), market_theta)
    edited.cohort = [r for r in edited.cohort if r["event_ticker"] not in gone]
    r2 = _canary_on_the_real_gate(market_theta, monkeypatch, tmp_path, store, db=edited)
    assert r1["shadow"]["decision"] == "hold"
    assert store.attempts == ["PASS", "FAIL"]
    assert r2["shadow"]["decision"] == "hold", r2
    assert r2["shadow"]["look1_drift"]["recompute"]["outcome"] == "FAIL", r2
    (row,) = store.store.values()
    assert row["outcome"] == "PASS"


class _HaltDb(_LiveDb):
    """_LiveDb that also answers the REAL was_halted_during's sibyl_events query: one halt
    inside look-1's window ("row"), a query error ("raise"), a halt row with no readable
    span ("no-span": no expires_at), a payload that is not a JSON object ("non-object"),
    or an empty trail."""

    halt_mode = "none"

    def fetch_all_dicts(self, query, params=None):  # noqa: ANN001, ANN201
        if "FROM sibyl_events" in query:
            if self.halt_mode == "raise":
                raise RuntimeError("canceling statement due to statement timeout")
            t0 = FLIP + timedelta(days=10)
            if self.halt_mode == "row":
                return [
                    {
                        "payload": {
                            "env": "paper",
                            "halted_at": t0.isoformat(),
                            "expires_at": (t0 + timedelta(hours=2)).isoformat(),
                        },
                        "created_at": t0,
                    }
                ]
            if self.halt_mode == "no-span":
                return [
                    {"payload": {"env": "paper", "halted_at": t0.isoformat()}, "created_at": t0}
                ]
            if self.halt_mode == "non-object":
                return [{"payload": '["paper", "halted"]', "created_at": t0}]
            return []
        return super().fetch_all_dicts(query, params)


@pytest.mark.parametrize("halt_mode", ["raise", "no-span", "non-object"])
def test_an_unreadable_halt_history_is_a_read_fault_never_a_decision(
    market_theta, monkeypatch, halt_mode: str
) -> None:
    """C4 (P2), at the gate: the REAL halt read, its query erroring, or (round 3) a halt row
    it cannot interpret. Strictly, none is "no halt": INSUFFICIENT with the read fault,
    carrying NO comparison (so no look-1). Before round 4 a row with no readable span read
    as "no halt", and a non-object payload raised AttributeError out of the gate."""
    base = _events(TIE)
    db = _HaltDb(cohort=base.cohort, captures=base.captures)
    db.prereg = _prereg(market_theta[0], market_theta[1])
    db.halt_mode = halt_mode
    out = _live(db, market_theta, monkeypatch)
    assert out.verdict == lc.INSUFFICIENT and not out.passed
    assert "halt history unreadable" in out.reason and out.paired == {}


@pytest.mark.parametrize("halt_mode", ["no-span", "non-object"])
def test_a_halt_row_the_read_cannot_interpret_never_decides_end_to_end(
    market_theta, monkeypatch, tmp_path: Path, halt_mode: str
) -> None:
    """Round-3 verify, through the canary: a TIE's look-1 with an uninterpretable halt row
    in its window. "no-span" used to read as "no halt", so the FAIL was recorded as the
    first record and revoked the θ; now it is a read fault: nothing recorded, nothing done,
    retried next run. Run inside ``LOOK1_MAX_WAIT`` of the flip: past it, an ABSENT
    record with no look-1 retires the θ as ``look1_never_arrived`` (F1's escape)."""
    base = _events(TIE)
    db = _HaltDb(cohort=base.cohort, captures=base.captures)
    db.prereg = _prereg(market_theta[0], market_theta[1])
    db.halt_mode = halt_mode
    store = _store()
    within = FLIP + timedelta(days=20)
    result = _canary_on_the_real_gate(
        market_theta, monkeypatch, tmp_path, store, db=db, real_halt_read=True, now=within
    )
    assert result["shadow"]["decision"] == "hold", result
    assert store.attempts == []
    # CONTROL: the same TIE with a readable, empty halt trail is decided (a FAIL, revoked).
    db.halt_mode = "none"
    control = _canary_on_the_real_gate(
        market_theta, monkeypatch, tmp_path, store, db=db, real_halt_read=True, now=within
    )
    assert control["shadow"]["decision"] == "revoked", control
    assert store.attempts == ["FAIL"]


def test_a_mixed_case_weather_call_still_reads_its_halts_strictly(
    market_theta, halts, monkeypatch
) -> None:
    """Round-3 verify N14: the strict read follows the NORMALISED domain, so a caller
    passing "Weather" gets the single-look read, not the fail-open one."""
    from sibyl.research import weather_predictor as wp

    name, version, reg = market_theta
    monkeypatch.setattr(wp, "scoring_registry", lambda: reg)
    out = lc.live_confirmation(
        _live_db(_events(TIE), market_theta),
        domain="Weather",
        challenger_id=name,
        challenger_version=version,
        now=AS_OF,
    )
    assert out.verdict == lc.FAIL_SUPERIORITY  # the weather branch decided it
    assert [(h["domain"], h["strict"]) for h in halts] == [("weather", True)]


def test_a_transient_halt_read_error_never_revokes_end_to_end(
    market_theta, monkeypatch, tmp_path: Path
) -> None:
    """C4 (P2), through the canary: run 1 reads the halt and records look-1 as halted; run
    2's halt query errors. Fail-open, that read "no halt" and the TIE's FAIL revoked the θ.
    Strict, it is a read fault: nothing recorded, nothing done, retried next run."""
    base = _events(TIE)
    db = _HaltDb(cohort=base.cohort, captures=base.captures)
    db.prereg = _prereg(market_theta[0], market_theta[1])
    store = _store()
    db.halt_mode = "row"
    r1 = _canary_on_the_real_gate(
        market_theta, monkeypatch, tmp_path, store, db=db, real_halt_read=True
    )
    db.halt_mode = "raise"
    r2 = _canary_on_the_real_gate(
        market_theta, monkeypatch, tmp_path, store, db=db, real_halt_read=True
    )
    assert r1["shadow"]["decision"] == "hold"
    (row,) = store.store.values()
    assert row["reason_code"] == "halted_in_look1_window"
    assert store.attempts == ["INSUFFICIENT"]  # run 2 had no look-1 to record
    assert r2["shadow"]["decision"] == "hold", r2


def test_control_no_pre_registration_is_still_insufficient(
    market_theta, halts, monkeypatch
) -> None:
    """CONTROL (passes before and after): an unregistered trial never confirms."""
    db = _LiveDb(cohort=[], captures={})
    db.prereg = None
    out = _live(db, market_theta, monkeypatch)
    assert out.verdict == lc.NO_PRE_REGISTRATION and not out.passed


# ═══ Look-1 AS OF the look (tau, 2026-09-30, from #2395's verify) ════════════════════
#
# #2395 captures a market's legs up to 10 days after it closes. A recompute that read a
# capture made after the look would admit an event UNDECIDED at the look and move
# look-1's event set: drift under ADR-026 M4(d). Each look reads the venue as of its own
# instant, so the first record, every later recompute and M4's reproduction agree.

#: A 61st event inside look-1's window: target 10-01 (priced after the flip), settled
#: 10-02 14:00Z. Look-1 stays the 14th daily look with or without it (56 < 60 at the 13th).
LATE_DAY = date(2026, 10, 1)


def _late_event() -> _WindowedDB:
    return _events([0.25], first_day=LATE_DAY)


def _with_late(captured: datetime | None) -> _WindowedDB:
    """The 60 winners plus the late event, its legs captured at ``captured`` (None: never
    captured)."""
    late = _late_event()
    db = _merge(_events(WINNERS), late)
    for t in late.captures:
        if captured is None:
            del db.captures[t]
        else:
            db.captured_at[t] = captured
    return db


@pytest.mark.parametrize(
    ("captured", "counted"),
    [
        (LOOK1 - timedelta(hours=1), True),  # CONTROL: captured before the look
        (LOOK1, True),  # AT the look: the bound is inclusive
        (LOOK1 + timedelta(microseconds=1), False),  # the next instant: not said by then
        (LOOK1 + timedelta(days=3), False),  # #2395's late leg
    ],
    ids=["before", "at-the-look", "one-microsecond-after", "days-after"],
)
def test_look1_reads_the_venue_as_of_the_look(market_theta, captured, counted) -> None:
    unsaid = _compare(_with_late(None), market_theta)
    got = _compare(_with_late(captured), market_theta)
    assert got.verdict_inputs["window"] == [FLIP.isoformat(), LOOK1.isoformat()]
    assert got.verdict_inputs["look1_reached"] is True
    assert got.verdict_inputs["n_events"] == (61 if counted else 60)
    same = got.verdict_inputs["event_set_sha256"] == unsaid.verdict_inputs["event_set_sha256"]
    assert same is (not counted)


def _check_v111() -> Any:
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[3] / "scripts" / "check_v111_weather.py"
    spec = importlib.util.spec_from_file_location("check_v111_weather_as_of", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_m4_reproduces_a_first_record_made_before_the_late_capture(market_theta) -> None:
    """ADR-026 M4(d): the canary records look-1 the morning after the look, before the
    late leg exists; M4's reproduction runs after it was captured and still matches."""
    name, version, reg = market_theta
    first = _compare(_with_late(None), market_theta, as_of=LOOK1 + timedelta(hours=2))
    trial = {"model_version": version, "incumbent_id": "weather_v2", "incumbent_version": 2,
             "registered_at": FLIP, "min_n": 60}  # fmt: skip
    redo = _check_v111()._recompute(_with_late(LOOK1 + timedelta(days=3)), name, trial, reg, AS_OF)
    assert redo == {
        "window": first.verdict_inputs["window"],
        "event_set_sha256": first.verdict_inputs["event_set_sha256"],
        "look1_reached": True,
    }


def test_a_late_capture_after_the_first_record_is_no_drift_end_to_end(
    market_theta, monkeypatch, tmp_path: Path
) -> None:
    """Gate to canary: the first record is made before the late leg exists; days later the
    leg is captured, and the next run's recompute agrees with the record (no drift)."""
    store = _store()
    db = _live_db(_with_late(None), market_theta)
    _canary_on_the_real_gate(
        market_theta, monkeypatch, tmp_path, store, db=db, now=LOOK1 + timedelta(hours=2)
    )
    late = _late_event()
    db.captures.update(late.captures)
    db.captured_at.update({t: LOOK1 + timedelta(days=3) for t in late.captures})
    r2 = _canary_on_the_real_gate(market_theta, monkeypatch, tmp_path, store, db=db, now=AS_OF)
    assert store.attempts == ["PASS", "PASS"]  # the second run recomputed look-1
    assert "look1_drift" not in r2["shadow"], r2["shadow"]
    (row,) = store.store.values()
    assert row["outcome"] == "PASS"


def test_a_venue_leg_first_captured_after_the_look_never_moves_look1(market_theta) -> None:
    """The LEGS are read as of the look too. A leg the cohort never priced, first captured
    after the look, was no part of its event then; admitting it with its verdict excluded
    would turn a decided event undecided and drop it from look-1."""
    base = _compare(_events(WINNERS), market_theta)
    db = _events(WINNERS)
    extra = db.cohort[0]["contract_id"].rsplit("-", 1)[0] + "-T58"
    db.captures[extra] = ["no"]
    db.captured_at[extra] = LOOK1 + timedelta(days=3)
    got = _compare(db, market_theta)
    # the WINDOW too: with the leg admitted, the event drops out at the 14th look and comes
    # back once its verdict lands, so look-1 slides to that later look with the SAME events
    assert got.verdict_inputs["window"] == base.verdict_inputs["window"]
    assert got.verdict_inputs["n_events"] == 60
    assert got.verdict_inputs["event_set_sha256"] == base.verdict_inputs["event_set_sha256"]


def test_a_leg_seen_open_before_the_look_and_settled_after_it_never_moves_look1(
    market_theta,
) -> None:
    """#2395's own case: the leg's first capture (the market still open, no verdict) is
    before the look, its verdict after. The legs statement knows the leg; only the VERDICT
    bound keeps its verdict out, so the event stays undecided at the look, as it was."""
    unsaid = _compare(_with_late(None), market_theta)
    late = _late_event()
    db = _merge(_events(WINNERS), late)
    for t in late.captures:
        db.captured_at[t] = LOOK1 - timedelta(days=1)
        db.verdict_at[t] = LOOK1 + timedelta(days=3)
    got = _compare(db, market_theta)
    assert got.verdict_inputs["window"] == [FLIP.isoformat(), LOOK1.isoformat()]
    assert got.verdict_inputs["n_events"] == 60
    assert got.verdict_inputs["event_set_sha256"] == unsaid.verdict_inputs["event_set_sha256"]


class _WallClock(datetime):
    """``datetime`` with ``now()`` pinned to ``at``: a reader that used the wall clock
    would see the recompute instant, not the look."""

    at = LOOK1

    @classmethod
    def now(cls, tz=None):  # noqa: ANN001, ANN206
        return cls.at if tz is None else cls.at.astimezone(tz)


def test_the_24h_wait_is_measured_to_the_look_never_the_wall_clock(
    market_theta, monkeypatch
) -> None:
    """Kimi's condition, verified by tau: ``settleable(..., now=window_end)`` anchors the
    24 h wait for a DETERMINED (not finalized) verdict to the look instant. A capture 12 h
    before the look is not settleable AT the look, and a recompute two days later, with
    the wall clock there, must say the same: the same window, events and verdict."""
    late = _late_event()
    db = _merge(_events(WINNERS), late)
    for t in late.captures:
        db.captured_at[t] = LOOK1 - timedelta(hours=12)
        db.determined_since[t] = LOOK1 - timedelta(hours=12)
    unsaid = _compare(_with_late(None), market_theta)
    runs = []
    for wall in (LOOK1 + timedelta(hours=1), LOOK1 + timedelta(hours=48)):
        monkeypatch.setattr(wf, "datetime", type("_Pinned", (_WallClock,), {"at": wall}))
        runs.append(_compare(db, market_theta, as_of=wall))
    for pc in runs:
        assert pc.verdict_inputs["window"] == [FLIP.isoformat(), LOOK1.isoformat()]
        assert pc.verdict_inputs["n_events"] == 60
        assert pc.verdict_inputs["event_set_sha256"] == unsaid.verdict_inputs["event_set_sha256"]
    assert _decide(runs[0]).verdict == _decide(runs[1]).verdict


# ═══ #2396 (R4 B8): a finalized market re-asked later, and look-1 ═══════════════════


@pytest.mark.parametrize(
    ("corrected_at", "moves"),
    [
        (LOOK1 - timedelta(hours=1), True),  # CONTROL: said before the look, it counts there
        (LOOK1 + timedelta(microseconds=1), False),
        (LOOK1 + timedelta(days=3), False),  # a weekly re-ask, days after the look
    ],
    ids=["before-the-look", "one-microsecond-after", "days-after"],
)
def test_a_post_finalization_correction_after_the_look_never_moves_look1(
    market_theta, corrected_at, moves
) -> None:
    """The re-ask (#2396) can capture a finalized market's result CHANGED by the venue:
    two finalized captures that disagree, so the ticker reads contradictory and its event
    drops out. Captured AFTER the look, the look's as-of bound keeps it out of look-1's
    event set; captured before, it is part of what the venue had said by then."""
    base = _compare(_events(WINNERS), market_theta)
    db = _events(WINNERS)
    db.corrections[db.cohort[0]["contract_id"]] = [("no", corrected_at)]
    got = _compare(db, market_theta)
    same = got.verdict_inputs["event_set_sha256"] == base.verdict_inputs["event_set_sha256"]
    assert same is (not moves)
    if not moves:
        assert got.verdict_inputs["window"] == base.verdict_inputs["window"]
        assert got.verdict_inputs["n_events"] == 60
