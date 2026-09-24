"""The model emits a SURVIVAL function where the contract needs a CELL probability.

Written to fail first. The scorer defect (PR #2289) had an exact twin one layer up: the
model computes a metric-canonical `P(high > t)` — a survival function, correctly monotone
and PAVA-coherent — and then applies the contract's direction with the TICKER LETTER:

    model.py:586   if contract_type == "daily_high" and direction == "B":
    model.py:587       probability = 1.0 - probability   # YES = high <= threshold

Against the venue's real grammar (docs/VENUE_FACTS.md, fetched 2026-09-18) that gives:

    greater  T77     emits P(Y > 77)        correct
    less     T70     emits P(Y > 70)        the COMPLEMENT of P(Y < 70)
    between  B76.5   emits P(Y <= 76.5)     not P(76 <= Y <= 77) at all — wrong SHAPE

Measured consequence on the production ledger: the per-contract probabilities within one
event sum to a median of 3.459 (min 1.602, max 4.600), 0 of 315 events within 0.02 of 1.0.
That is not a broken model — it is a coherent survival function stored where cell masses
were expected, then flipped by a letter that carries no direction.
"""

from __future__ import annotations

import pytest

from sibyl.domains.weather.model import WeatherPredictionModel
from sibyl.domains.weather.parser import WeatherContractParser

EVENT = "KXHIGHCHI-26SEP18"
FORECAST_F = 95.0  # a confident, correct hot forecast


# The full ladder for the event, exactly as the venue lists it. The trader registers this
# before its predict loop; without it the model cannot place a contract in the partition
# and correctly refuses to price it.
LADDER = [70.0, 70.5, 72.5, 74.5, 76.5, 77.0]


@pytest.fixture
def model() -> WeatherPredictionModel:
    from sibyl.domains.weather import ladder_cache

    ladder_cache.clear()
    ladder_cache.register("CHI", "2026-09-18", "daily_high", LADDER)
    try:
        yield WeatherPredictionModel()
    finally:
        ladder_cache.clear()


def test_the_model_refuses_when_the_event_ladder_is_unknown():
    """Without the ladder a contract cannot be placed in the partition.

    The canonical survival value is NOT its probability, so refusing costs a trade and
    emitting it prices a different event — which is the defect being removed.
    """
    from sibyl.domains.weather import ladder_cache

    ladder_cache.clear()
    meta = WeatherContractParser().parse(f"{EVENT}-B76.5")
    out = WeatherPredictionModel().predict_full(f"{EVENT}-B76.5", meta, forecast_high_f=FORECAST_F)
    # `_no_prediction` returns the house shape: a 0.5 placeholder, zero confidence, and a
    # `skip_reason`. Zero confidence is what keeps it out of the book — asserting on the
    # reason rather than the placeholder is what makes this test about the refusal.
    assert out.get("skip_reason") == "cell_unplaceable"
    assert out.get("confidence") == 0.0


def _prob(model: WeatherPredictionModel, ticker: str) -> float:
    meta = WeatherContractParser().parse(ticker)
    assert meta is not None, f"{ticker} did not parse — the test is not driving the model"
    out = model.predict_full(ticker, meta, forecast_high_f=FORECAST_F)
    assert out.get("probability") is not None, f"no probability for {ticker}: {out}"
    return float(out["probability"])


def test_the_bottom_tail_is_not_the_survival_function(model):
    """`T70` settles YES when the high is BELOW 70. A 95F forecast must put ~0 on it.

    The model emits its canonical `P(high > 70)`, which for a 95F forecast is ~1.0 — the
    exact complement of the contract it is pricing.
    """
    p = _prob(model, f"{EVENT}-T70")
    assert p < 0.10, (
        f"P(high < 70) for a 95F forecast should be ~0, got {p:.4f} — that is P(high > 70)"
    )


def test_the_top_tail_is_already_correct(model):
    """`T77` IS an exceedance, so the canonical value is right here. The control."""
    p = _prob(model, f"{EVENT}-T77")
    assert p > 0.90, f"P(high > 77) for a 95F forecast should be ~1, got {p:.4f}"


def test_an_interval_is_not_a_below_threshold_tail(model):
    """`B76.5` is [76,77]. A 95F forecast must put ~0 on it — the high is well above.

    The model computes `1 - P(high > 76.5)` = P(high <= 76.5), which is also ~0 here, so
    this case passes by COINCIDENCE for a hot forecast. It is asserted anyway because the
    mirror case below is where the shape error shows.
    """
    p = _prob(model, f"{EVENT}-B76.5")
    assert p < 0.10, f"P(76 <= high <= 77) for a 95F forecast should be ~0, got {p:.4f}"


def test_an_interval_under_a_cold_forecast_is_not_one(model):
    """A 60F forecast: `B76.5` = [76,77] must still be ~0. The 'below' reading gives ~1.

    This is where treating an interval as a tail breaks in the visible direction. The
    model computes P(high <= 76.5) which for a 60F forecast is ~1.0 — it prices a
    76-to-77-degree bracket at near certainty on a 60-degree day.
    """
    meta = WeatherContractParser().parse(f"{EVENT}-B76.5")
    out = model.predict_full(f"{EVENT}-B76.5", meta, forecast_high_f=60.0)
    p = float(out["probability"])
    assert p < 0.10, (
        f"P(76 <= high <= 77) for a 60F forecast should be ~0, got {p:.4f} — that is "
        "P(high <= 76.5), an interval priced as a tail"
    )


def test_the_event_probabilities_sum_to_one(model):
    """A partition's cells must total 1. Measured on production: median 3.459."""
    ladder = [
        f"{EVENT}-T70",
        f"{EVENT}-B70.5",
        f"{EVENT}-B72.5",
        f"{EVENT}-B74.5",
        f"{EVENT}-B76.5",
        f"{EVENT}-T77",
    ]
    total = sum(_prob(model, t) for t in ladder)
    assert total == pytest.approx(1.0, abs=0.05), (
        f"the six cells of one event must total 1, got {total:.3f}"
    )


class TestTheTradeableClampDoesNotLeakIntoTheDistribution:
    """A survival curve is not a tradeable YES probability, and must not be clamped as one.

    `enforce_monotonicity` ends with ``max(0.01, min(0.99, p))``. That floor is right for a
    binary contract's own YES price — Kelly sizing and log terms need it off 0 and 1 — and
    a price is all this function was ever given. The cut ladder now runs through it too, so
    the floor lands on S(t) values that are INPUTS to the cells rather than prices.

    The sum survives — the cells telescope regardless — which is why nothing downstream
    notices. What does not survive is where the mass sits: on a 95F forecast the clamp
    parks 0.01 on "at or below 69F". Against a settled 95F that is 0.01 * 26F ~= 0.26F of
    pure CRPS error on a headline currently ~2.3F: over a tenth of the score, generated by
    a floor whose only purpose is to keep a price off zero.
    """

    def test_a_confident_forecast_puts_no_mass_on_the_far_tail(self, model):
        cells = [
            _prob(model, f"{EVENT}-{leg}")
            for leg in ("T70", "B70.5", "B72.5", "B74.5", "B76.5", "T77")
        ]
        assert sum(cells) == pytest.approx(1.0, abs=1e-9), "the partition must still tile"
        # "at or below 69F" on a 95F forecast is not a one-in-a-hundred event.
        assert cells[0] < 1e-6, f"far-tail mass is the tradeable floor leaking in: {cells}"
        assert cells[-1] > 1.0 - 1e-6, f"top cell shaved by the floor: {cells}"

    def test_the_floor_still_applies_to_a_tradeable_binary(self):
        """The floor is not wrong — it is wrong HERE. Removing it must not remove it there."""
        out = WeatherPredictionModel.enforce_monotonicity(
            [
                {"threshold": 30, "probability": 1.0},
                {"threshold": 35, "probability": 0.0},
            ],
            contract_type="daily_high",
        )
        probs = sorted(p["probability"] for p in out)
        assert min(probs) >= 0.01, f"the tradeable floor was removed wholesale: {probs}"
        assert max(probs) <= 0.99, f"the tradeable ceiling was removed wholesale: {probs}"


def _predict_with_survival(model, monkeypatch, table: dict[float, float]) -> dict:
    """Drive `predict_full` for `B72.5` (cuts 71.5 / 73.5) with the survival values given."""

    def _pooled(self, **kw):
        # The strike's own survival value (model.py, the W-c seam) is overwritten by the
        # cell path; None is the real function's "not registered" answer. The two CUTS are
        # strict: a KeyError means the seam is not the one the cell reads.
        if kw["threshold"] == 72.5:
            return None
        return table[kw["threshold"]]

    monkeypatch.setattr(WeatherPredictionModel, "_coherent_ladder_probability", _pooled)
    ticker = f"{EVENT}-B72.5"
    meta = WeatherContractParser().parse(ticker)
    assert meta is not None
    return model.predict_full(ticker, meta, forecast_high_f=FORECAST_F)


@pytest.mark.parametrize(
    ("s_lo", "s_hi"),
    [
        pytest.param(1.2, 1.1, id="both-above-one"),
        pytest.param(1.3, 0.9, id="one-above-one"),
        pytest.param(-0.05, -0.2, id="both-below-zero"),
        # The only violator is `s_hi`: without this case, a guard that checked `s_lo`
        # alone passed every other parametrization (panel, round 4).
        pytest.param(0.9, -0.1, id="only-s-hi-below-zero"),
    ],
)
def test_a_survival_outside_zero_one_refuses(model, monkeypatch, s_lo, s_hi):
    """`S(71.5)=1.2, S(73.5)=1.1` is non-increasing and finite, so the older guards pass it,
    and `s_lo - s_hi` publishes a plausible 0.1 for a cell whose inputs are not
    probabilities. `clamp=False` removed ALL bounds on the pooled ladder, not just the
    [0.01, 0.99] floor — and NOTHING upstream clamps: `_canonical_probability` returns a
    raw convex blend (CDF, XGBoost, Bayesian), bounded only while every component is."""
    out = _predict_with_survival(model, monkeypatch, {71.5: s_lo, 73.5: s_hi})
    assert out.get("skip_reason") == "survival_out_of_range", out
    assert out.get("should_trade") is False


def test_a_pair_that_is_not_probabilities_is_reported_as_such(model, monkeypatch):
    """Range before monotonicity: `S(71.5)=0.5, S(73.5)=1.2` is BOTH rising and out of
    range, and ordering two numbers that are not probabilities says nothing about the
    curve. The reason recorded must name the more basic defect."""
    out = _predict_with_survival(model, monkeypatch, {71.5: 0.5, 73.5: 1.2})
    assert out.get("skip_reason") == "survival_out_of_range", out


@pytest.mark.parametrize(
    ("s_lo", "s_hi", "cell"),
    [
        # Within the monotone guard's 1e-9 tolerance: a tie, not a defect — `max(0, .)`
        # absorbs exactly this and nothing more.
        pytest.param(0.5, 0.5 + 5e-10, 0.0, id="float-dust-is-a-zero-cell"),
        pytest.param(1.0, 0.0, 1.0, id="all-mass-in-one-cell"),
        pytest.param(0.0, 0.0, 0.0, id="empty-cell-at-the-floor"),
    ],
)
def test_the_legal_edges_of_the_survival_pair(model, monkeypatch, s_lo, s_hi, cell):
    out = _predict_with_survival(model, monkeypatch, {71.5: s_lo, 73.5: s_hi})
    assert out.get("skip_reason") is None, out
    assert out["probability"] == cell, out


def test_an_in_range_survival_pair_still_prices(model, monkeypatch):
    """The control, through the same seam: legal endpoints give the plain difference. It
    passes on the unguarded code too, which is what proves the harness reaches the cell."""
    out = _predict_with_survival(model, monkeypatch, {71.5: 0.7, 73.5: 0.4})
    assert out.get("skip_reason") is None, out
    assert out["probability"] == pytest.approx(0.3, abs=1e-12)


def test_a_non_finite_survival_refuses(model, monkeypatch):
    """The sibling guard, never pinned by name: NaN passes every `<`/`<=` comparison as
    False, so it would slip through the monotone check and the range check alike."""
    out = _predict_with_survival(model, monkeypatch, {71.5: float("nan"), 73.5: 0.4})
    assert out.get("skip_reason") == "non_finite_survival", out


# --- contract_geometry: which event a temperature contract settles on -----------------


def _meta(ticker: str, geometry: str | None = None):
    """Parsed metadata, stamped with a geometry the way a threshold venue's scanner does."""
    import dataclasses

    meta = WeatherContractParser().parse(ticker)
    assert meta is not None
    if geometry is None:
        return meta
    return dataclasses.replace(meta, extra={**meta.extra, "contract_geometry": geometry})


def test_an_unknown_geometry_refuses(model):
    """A typo or a new venue must not fall through to either reading silently."""
    meta = _meta(f"{EVENT}-T70", "exceedance")
    out = model.predict_full(f"{EVENT}-T70", meta, forecast_high_f=FORECAST_F)
    assert out.get("skip_reason") == "unknown_contract_geometry", out


def test_threshold_geometry_prices_without_a_ladder():
    """A threshold venue has no partition to register, so the ladder must not be needed —
    and the SAME contract without the stamp (a Kalshi partition, the default) still refuses."""
    from sibyl.domains.weather import ladder_cache

    ladder_cache.clear()
    model = WeatherPredictionModel()
    kw = {"forecast_high_f": FORECAST_F}
    unstamped = model.predict_full(f"{EVENT}-T70", _meta(f"{EVENT}-T70"), **kw)
    assert unstamped.get("skip_reason") == "cell_unplaceable", unstamped
    out = model.predict_full(f"{EVENT}-T70", _meta(f"{EVENT}-T70", "threshold"), **kw)
    assert out.get("skip_reason") is None, out
    # P(high > 70) on a 95F forecast.
    assert out["probability"] > 0.95, out


def test_threshold_geometry_is_not_a_cell(model):
    """With the ladder registered, the two geometries must price DIFFERENT events for the
    interior-looking `T70` bottom leg: the partition reads it as the `less` tail
    (P(high <= 69) ~ 0 at 95F), the threshold venue as P(high > 70) ~ 1."""
    kw = {"forecast_high_f": FORECAST_F}
    cell = model.predict_full(f"{EVENT}-T70", _meta(f"{EVENT}-T70"), **kw)["probability"]
    threshold = model.predict_full(f"{EVENT}-T70", _meta(f"{EVENT}-T70", "threshold"), **kw)
    assert cell < 0.05 and threshold["probability"] > 0.95, (cell, threshold)


def test_threshold_values_are_the_normal_survival_and_are_not_floored(tmp_path):
    """Pins the numbers, not just the side: a 99/1 rounding of the curve, or the old
    [0.01, 0.99] floor, passed every direction and monotonicity test (panel, round 4).

    The golden comparison against origin/main matched bit-for-bit where main's clamp did not
    bind (T80 = 0.283855 at a 78F forecast) and differed only where it did (T90: 0.000303 vs
    0.01). Both are asserted here against the closed form the CDF path computes.
    """
    import math

    from sibyl.domains.weather import ladder_cache

    ladder_cache.clear()
    model = WeatherPredictionModel(model_dir=str(tmp_path / "none"))  # CDF path only
    for strike in (80, 90):
        ticker = f"KXHIGH-26SEP20-NYC-T{strike}"
        out = model.predict_full(ticker, _meta(ticker, "threshold"), forecast_high_f=78.0)
        assert out.get("skip_reason") is None, out
        z = (strike - out["corrected_temp"]) / out["sigma"]
        survival = 0.5 * math.erfc(z / math.sqrt(2.0))
        assert out["probability"] == pytest.approx(survival, abs=1e-12), (strike, out)
        if strike == 90:
            assert 0.0 < out["probability"] < 0.01, f"the tail was floored: {out['probability']}"


@pytest.mark.parametrize("bad", [1.3, -0.2, float("nan")])
def test_threshold_geometry_refuses_a_probability_outside_zero_one(monkeypatch, bad):
    """The partition path refuses a bad survival pair; the threshold path returned the
    canonical value unchecked. Nothing upstream clamps it (see above), so an XGBoost or
    Bayesian component outside [0, 1] would be published with a real confidence."""
    from sibyl.domains.weather import ladder_cache

    ladder_cache.clear()
    monkeypatch.setattr(
        WeatherPredictionModel, "_canonical_probability", lambda self, **_: (bad, None)
    )
    out = WeatherPredictionModel().predict_full(
        f"{EVENT}-T70", _meta(f"{EVENT}-T70", "threshold"), forecast_high_f=FORECAST_F
    )
    assert out.get("skip_reason") == "probability_out_of_range", out


# --- The model ATTESTS which event its probability is of (prob_convention, PR-1) ------
#
# The alpha_event_ledger labels a row 'p_yes' only when the producing model declares its
# `probability` is P(YES) of THIS contract. For weather that is exactly the partition
# cell-mass path: the value is the mass of the venue-placed cell, which is the event the
# contract settles on. Every other path leaves the attestation absent, so its rows land
# 'unknown' and a scoring consumer refuses them.


def test_a_placed_partition_cell_attests_p_yes(model):
    meta = WeatherContractParser().parse(f"{EVENT}-B76.5")
    out = model.predict_full(f"{EVENT}-B76.5", meta, forecast_high_f=FORECAST_F)
    assert out.get("skip_reason") is None, out
    assert out.get("yes_prob_attested_by") == "weather.partition_cell_mass", out


@pytest.mark.parametrize("ticker", [f"{EVENT}-T70", f"{EVENT}-T77", f"{EVENT}-B72.5"])
def test_every_leg_of_the_partition_attests(model, ticker):
    out = model.predict_full(ticker, WeatherContractParser().parse(ticker), forecast_high_f=80.0)
    assert out.get("yes_prob_attested_by") == "weather.partition_cell_mass", (ticker, out)


def test_an_unplaceable_cell_does_not_attest():
    from sibyl.domains.weather import ladder_cache

    ladder_cache.clear()
    meta = WeatherContractParser().parse(f"{EVENT}-B76.5")
    out = WeatherPredictionModel().predict_full(f"{EVENT}-B76.5", meta, forecast_high_f=FORECAST_F)
    assert out.get("skip_reason") == "cell_unplaceable"
    assert "yes_prob_attested_by" not in out, out


def test_threshold_geometry_does_not_attest(model):
    """The threshold path's own docstring: "The caller asserts the venue settles on that
    event; the model cannot check it." A model cannot attest what it cannot check."""
    kw = {"forecast_high_f": FORECAST_F}
    out = model.predict_full(f"{EVENT}-T70", _meta(f"{EVENT}-T70", "threshold"), **kw)
    assert out.get("skip_reason") is None, out
    assert "yes_prob_attested_by" not in out, out


def test_an_unknown_geometry_does_not_attest(model):
    out = model.predict_full(
        f"{EVENT}-T70", _meta(f"{EVENT}-T70", "exceedance"), forecast_high_f=FORECAST_F
    )
    assert "yes_prob_attested_by" not in out, out
