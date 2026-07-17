"""Tests for scripts/triage_v17_cohort.py (v17 cohort viability triage, Phase 1).

``scripts/`` is deliberately NOT on ``sys.path`` under the full pytest suite
(see tests/unit/scripts/test_seed_equities_challenger.py), so the module is
loaded by path via importlib. The loader re-exports the module's public names
into this test module's namespace, so test bodies reference them directly and
the header does not need editing as later tasks add names.
"""

# Names are re-exported into this module's namespace at import time by the
# globals().update() loader below; ruff cannot see that dynamic injection, so
# F821 (undefined name) is a false positive file-wide. A real typo still fails
# loudly as NameError at test runtime.
# ruff: noqa: F821
from __future__ import annotations

import importlib.util
import math
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd


def _load_scripts_module(name: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # Register before exec so @dataclass (with `from __future__ import
    # annotations`) can resolve its own module via sys.modules.
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_triage = _load_scripts_module("triage_v17_cohort")
globals().update({k: v for k, v in vars(_triage).items() if not k.startswith("_")})


def test_enumerate_cohort(tmp_path: Path):
    # Production config uses [[predictors]]; hand-written fixtures may use [[member]].
    for key in ("predictors", "member"):
        t = tmp_path / f"{key}.toml"
        t.write_text(
            f'[[{key}]]\nmodel_id="crypto_tft_v17"\narchitecture="tft"\n'
            f'[[{key}]]\nmodel_id="crypto_mamba_v17"\narchitecture="mamba"\n'
        )
        assert enumerate_cohort(t) == [
            CohortMember("crypto_tft_v17", "tft"),
            CohortMember("crypto_mamba_v17", "mamba"),
        ]


def test_enumerate_cohort_reads_production_config():
    # Regression guard: the real config declares 5 members under [[predictors]];
    # a wrong top-level key would silently yield an empty cohort (empty live triage).
    cfg = Path(__file__).resolve().parents[3] / "configs" / "paper_crypto_v17_cohort.toml"
    members = enumerate_cohort(cfg)
    assert [m.model_id for m in members] == [
        "crypto_tft_v17",
        "crypto_mamba_v17",
        "crypto_itransformer_v17",
        "crypto_kan_v17",
        "crypto_wavenet_v17",
    ]


def _synth_prices(n=400, spot=60_000.0):
    rng = np.random.default_rng(0)
    steps = rng.normal(0, spot * 0.001, n).cumsum()
    close = spot + steps - steps[-1]
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-07-01", periods=n, freq="h", tz="UTC"),
            "open": close,
            "high": close * 1.001,
            "low": close * 0.999,
            "close": close,
            "volume": 1000.0,
        }
    )
    df.attrs["asset"] = "BTC"
    return df


def test_boundary_metadata_shape():
    m = boundary_metadata("BTC", 54_000.0)
    assert m.contract_type == "price_above"
    assert m.extra["strike"] == 54_000.0 and m.extra["direction"] == "above"


def test_sequence_for_clean_tracks_strike():
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    prices, ex, as_of = (
        _synth_prices(),
        CryptoFeatureExtractor(interval="1h"),
        datetime(2026, 7, 17, tzinfo=UTC),
    )
    near = sequence_for(
        ProbePoint(57_000.0, 1.0, "in_dist", "clean"),
        prices,
        extractor=ex,
        feature_cols=None,
        lookback=64,
        as_of=as_of,
    )
    far = sequence_for(
        ProbePoint(40_000.0, 1.0, "in_dist", "clean"),
        prices,
        extractor=ex,
        feature_cols=None,
        lookback=64,
        as_of=as_of,
    )
    assert near is not None and near.ndim == 2 and near.shape[0] == 64
    assert not np.array_equal(near, far)  # strike is a real input


def test_sequence_for_interleaved_differs_from_clean():
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    prices, ex, as_of = (
        _synth_prices(),
        CryptoFeatureExtractor(interval="1h"),
        datetime(2026, 7, 17, tzinfo=UTC),
    )
    clean = sequence_for(
        ProbePoint(57_000.0, 1.0, "in_dist", "clean"),
        prices,
        extractor=ex,
        feature_cols=None,
        lookback=64,
        as_of=as_of,
    )
    inter = sequence_for(
        ProbePoint(57_000.0, 1.0, "in_dist", "interleaved"),
        prices,
        extractor=ex,
        feature_cols=None,
        lookback=64,
        as_of=as_of,
    )
    assert clean is not None and inter is not None
    # Meaningful (equal_nan): an EARLIER timestep MUST differ, else interleaving
    # did nothing. Plain array_equal on the full arrays is vacuous here — the
    # ~69% NaN features make NaN!=NaN report "unequal" even for identical inputs.
    assert not np.array_equal(clean[0], inter[0], equal_nan=True)
    # equal_nan=True: real feature vectors from a synthetic OHLCV-only price
    # frame (no funding/OI/macro/social context) are ~69% NaN (supplementary
    # features unavailable) — confirmed via characterization (see task-2
    # report) that clean[-1] and inter[-1] are bit-identical including NaN
    # positions; plain np.array_equal treats NaN != NaN and would false-fail.
    assert np.array_equal(clean[-1], inter[-1], equal_nan=True)  # same final-timestep strike


def test_grid_has_both_constructions_and_separated_ood():
    g = build_probe_grid(60_000.0, GridConfig())
    cons = {p.construction for p in g}
    regs = {p.regime for p in g}
    assert cons == {"clean", "interleaved"}
    assert regs == {"in_dist", "ood_strike", "ood_tte"}
    clean_in = [p for p in g if p.construction == "clean" and p.regime == "in_dist"]
    assert len({round(p.strike) for p in clean_in}) >= 7  # dense strike grid
    # ood_strike holds TTE at the in-dist value; ood_tte sweeps the in-dist
    # near-money strike SET at the OOD short TTEs, so every bucket is
    # multi-strike and has a non-zero (measurable) reference spread.
    assert all(p.tte_days == GridConfig().ood_strike_tte for p in g if p.regime == "ood_strike")
    ood_tte_strikes = {
        round(p.strike) for p in g if p.regime == "ood_tte" and p.construction == "clean"
    }
    assert len(ood_tte_strikes) >= 7  # multi-strike per TTE bucket → reference spread > 0


def test_reference_spread_informative_and_measurable():
    spot = 60_000.0
    ref = reference_spread(build_probe_grid(spot, GridConfig()), spot, ann_vol=0.6)
    # A near-money in-dist bucket at 30d is genuinely INTERIOR (not saturated) —
    # a strike-aware model must move a lot across strikes there.
    near30 = ref[bucket_key(ProbePoint(spot, 30.0, "in_dist", "clean"))]
    assert 0.2 < near30 < 0.99
    # The redesigned ood_tte axis now has a NON-ZERO reference spread (was 0 as a
    # single-strike bucket) — the temporal-extrapolation axis is measurable.
    ott = ref[bucket_key(ProbePoint(spot * 0.90, 1 / 24, "ood_tte", "clean"))]
    assert ott > 0.10  # above reference_floor → an informative bucket


def _clean_in(strike, tte=1.0):
    return ProbePoint(strike, tte, "in_dist", "clean")


def test_monotone_decreasing_is_discriminating_shape():
    grid = [_clean_in(57_000), _clean_in(60_000), _clean_in(63_000)]
    st = strike_stats([0.9, 0.5, 0.1], grid)[bucket_key(grid[0])]
    assert round(st.spread, 3) == 0.8 and st.spearman <= -0.99 and st.mono_violation == 0.0


def test_nonmonotone_spike_flagged():
    grid = [_clean_in(57_000), _clean_in(60_000), _clean_in(63_000)]
    st = strike_stats([0.0, 1.0, 0.0], grid)[bucket_key(grid[0])]
    assert (
        st.spread == 1.0 and st.spearman > -0.7 and st.mono_violation > 0.0
    )  # NOT clean discrimination


def test_strike_stats_skips_nan_like_none():
    # main()'s predict_prob returns NaN for unresolvable probe points; a NaN must be
    # excluded (like None), not folded into spread/spearman as a corrupting value.
    grid = [_clean_in(57_000), _clean_in(60_000), _clean_in(63_000)]
    st = strike_stats([0.9, float("nan"), 0.1], grid)[bucket_key(grid[0])]
    assert st.n == 2 and math.isfinite(st.spread) and round(st.spread, 3) == 0.8
    # a fully-NaN bucket produces no BucketStat at all
    assert strike_stats([float("nan")] * 3, grid) == {}


def test_majority_rule_one_lucky_bucket_does_not_pass():
    # 4 informative in_dist/clean buckets; only 1 passes → not discriminating
    stats = {
        f"clean|in_dist|{i}d": BucketStat(0.5 if i == 0 else 0.0, -1.0, 0.0, 5) for i in range(4)
    }
    ref = {f"clean|in_dist|{i}d": 0.6 for i in range(4)}
    out = aggregate(stats, ref, thr=Thresholds())
    assert (
        out[("clean", "in_dist")].discriminates is False and out[("clean", "in_dist")].n_pass == 1
    )


def test_majority_pass_discriminates():
    stats = {f"clean|in_dist|{i}d": BucketStat(0.4, -1.0, 0.0, 5) for i in range(4)}
    ref = {f"clean|in_dist|{i}d": 0.6 for i in range(4)}
    out = aggregate(stats, ref, thr=Thresholds())
    assert out[("clean", "in_dist")].discriminates is True


def test_uninformative_buckets_excluded():
    stats = {"clean|ood_strike|1.0d": BucketStat(0.02, -1.0, 0.0, 5)}
    ref = {"clean|ood_strike|1.0d": 0.05}  # below reference_floor 0.10 → excluded
    out = aggregate(stats, ref, thr=Thresholds())
    assert (
        out[("clean", "ood_strike")].n_informative == 0
        and out[("clean", "ood_strike")].discriminates is False
    )


def test_identical_inputs_are_probe_degenerate_not_dead():
    seqs = [np.zeros((8, 4)) for _ in range(4)]  # identical → probe broken
    s = deadhead_probe(lambda x: 0.5, seqs, thr=Thresholds())
    assert s.probe_degenerate is True and s.dead is False


def test_distinct_inputs_constant_output_is_dead():
    seqs = [np.full((8, 4), i, float) for i in range(4)]
    s = deadhead_probe(lambda x: 0.42, seqs, thr=Thresholds())
    assert s.probe_degenerate is False and s.dead is True


def test_distinct_inputs_varying_output_alive():
    seqs = [np.full((8, 4), i, float) for i in range(4)]
    s = deadhead_probe(lambda x: float(x.mean()), seqs, thr=Thresholds())
    assert s.dead is False


def test_partial_nan_still_measurable_via_finite_dims():
    # NaN-robust L2: the crypto feature set carries residual NaN, but distinct FINITE
    # dims still register spread, so a partially-NaN input is NOT degenerate and the
    # probe can decide dead vs alive on the finite (strike-derived) features.
    seqs = [np.full((8, 4), i, float) for i in range(4)]
    seqs[0][0, 0] = float("nan")  # one NaN feature — must NOT poison the whole L2
    s = deadhead_probe(lambda x: 0.0, seqs, thr=Thresholds())
    assert math.isfinite(s.input_feature_spread) and s.input_feature_spread > 0
    assert s.probe_degenerate is False and s.dead is True  # constant output → dead


def test_all_nan_inputs_are_probe_degenerate():
    # Only when NO pair has a finite differing dim is the probe truly degenerate.
    seqs = [np.full((8, 4), float("nan")) for _ in range(4)]
    s = deadhead_probe(lambda x: 0.5, seqs, thr=Thresholds())
    assert not math.isfinite(s.input_feature_spread)
    assert s.probe_degenerate is True and s.dead is False


def test_mean_pairwise_l2_masks_nan_dims():
    # Two vectors differing by 1 in every finite dim, with one NaN position masked.
    a = np.array([[0.0, 0.0, 0.0]])
    b = np.array([[1.0, 1.0, float("nan")]])
    d = _triage._mean_pairwise_l2([a, b])
    assert math.isclose(d, math.sqrt(2.0))  # sqrt(1^2 + 1^2), NaN dim dropped


def test_single_informative_bucket_can_discriminate():
    # A (construction, regime) group with ONE informative bucket (ood_strike is a
    # single fixed-TTE bucket by design) must be decidable on that bucket; otherwise
    # the max(2,..) floor makes it never discriminate and `viable` is unreachable.
    stats = {"clean|ood_strike|1.0d": BucketStat(0.9, -1.0, 0.0, 7)}
    ref = {"clean|ood_strike|1.0d": 1.0}
    r = aggregate(stats, ref, thr=Thresholds())[("clean", "ood_strike")]
    assert r.n_informative == 1 and r.n_pass == 1 and r.discriminates is True


def _disc(clean_in, inter_in, ood_strike):
    return {
        ("clean", "in_dist"): DiscResult(clean_in, 1, 4, 4 if clean_in else 0),
        ("interleaved", "in_dist"): DiscResult(inter_in, 1, 4, 4 if inter_in else 0),
        ("clean", "ood_strike"): DiscResult(ood_strike, 1, 4, 4 if ood_strike else 0),
    }


def test_construction_flat_is_retrain_viable():
    v = classify(_disc(False, True, False), None, weak_flag=False, thr=None)
    assert v == Verdict("construction_flat", False)


def test_ood_flat():
    assert classify(_disc(True, True, False), None, False, None) == Verdict("ood_flat", False)


def test_structurally_flat_needs_both_flat():
    v = classify(
        _disc(False, False, False),
        DeadHeadStats(0.02, 1.0, None, False, False),
        False,
        None,
    )
    assert v == Verdict("structurally_flat", False)


def test_dead():
    v = classify(
        _disc(False, False, False),
        DeadHeadStats(0.0, 1.0, None, True, False),
        False,
        None,
    )
    assert v == Verdict("dead", False)


def test_viable():
    assert classify(_disc(True, True, True), None, False, None) == Verdict("viable", False)


def test_summarize_candidate1_requires_causal_true_when_tft_viable():
    vs = {
        "crypto_tft_v17": Verdict("ood_flat", False),
        "b": Verdict("ood_flat", False),
        "c": Verdict("construction_flat", False),
        "d": Verdict("dead", False),
        "e": Verdict("structurally_flat", False),
    }
    assert (
        summarize(vs, tft_model_id="crypto_tft_v17", causal=True)["recommendation"] == "candidate_1"
    )
    # causal FALSE with TFT viable → mixed (not candidate_4)
    assert summarize(vs, tft_model_id="crypto_tft_v17", causal=False)["recommendation"] == "mixed"


def test_summarize_candidate4_needs_structural_and_not_causal_true():
    vs = {k: Verdict("structurally_flat", False) for k in ("a", "b", "c")}
    vs["crypto_tft_v17"] = Verdict("dead", False)
    vs["e"] = Verdict("dead", False)
    assert (
        summarize(vs, tft_model_id="crypto_tft_v17", causal=None)["recommendation"] == "candidate_4"
    )


def _fake_prices(asset):
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-07-01", periods=120, freq="h", tz="UTC"),
            "close": np.linspace(59_000, 60_000, 120),
        }
    )
    df.attrs["asset"] = asset
    return df


class _Fake:
    expert = None

    def __init__(self, mid):
        self.model_id = mid

    def predict_prob(self, pt, prices):
        spot = float(prices["close"].iloc[-1])
        m = pt.strike / spot
        if pt.regime == "in_dist":
            # Steeply monotone decreasing in strike: spans nearly [0,1] across the
            # +/-10% grid so it clears rel_threshold in a MAJORITY of in_dist tte
            # buckets. A gentle 1.5-m slope only cleared the 30d bucket (reference
            # spread shrinks with tte), failing the aggregate majority rule -> the
            # fixture never reached its documented ood_flat verdict.
            return max(0.0, min(1.0, 0.5 + 8.0 * (1.0 - m)))
        return 0.5  # flat OOD


def test_run_triage_ood_flat_end_to_end():
    members = [CohortMember(f"crypto_m{i}_v17", "tft") for i in range(3)]
    rep = run_triage(
        members=members,
        assets=("BTC", "ETH"),
        load_prices=_fake_prices,
        make_predictor=lambda m: _Fake(m.model_id),
        cfg=GridConfig(),
        thr=Thresholds(),
        ann_vol=0.6,
        as_of=datetime(2026, 7, 17, tzinfo=UTC),
        tft_model_id="crypto_m0_v17",
    )
    for mid in rep["models"]:
        assert rep["models"][mid]["verdict"] == "ood_flat"
    assert rep["summary"]["recommendation"] in ("candidate_1", "mixed")  # causal not yet run → None
    assert "generated_at" in rep


class _FlatFake:  # flat everywhere → clean+inter both flat
    def __init__(self, mid, dh):
        self.model_id = mid
        self._dh = dh

    def predict_prob(self, pt, prices):
        return 0.5

    def deadhead(self, grid, prices, *, thr):
        return self._dh  # inject a real DeadHeadStats


def test_run_triage_deadhead_routes_real_stats():
    # Proves run_triage runs the predictor's .deadhead hook (a stub predict_fn
    # would mislabel every both-flat model `dead`). Alive head → structurally_flat;
    # dead head → dead. The ood_flat fixture above never enters this branch.
    members = [CohortMember("crypto_m0_v17", "tft")]

    def _run(dh):
        return run_triage(
            members=members,
            assets=("BTC",),
            load_prices=_fake_prices,
            make_predictor=lambda m: _FlatFake(m.model_id, dh),
            cfg=GridConfig(),
            thr=Thresholds(),
            ann_vol=0.6,
            as_of=datetime(2026, 7, 17, tzinfo=UTC),
            tft_model_id="crypto_m0_v17",
        )

    alive = _run(DeadHeadStats(0.02, 1.0, None, False, False))["models"]["crypto_m0_v17"]
    assert alive["verdict"] == "structurally_flat" and alive["deadhead"]["dead"] is False
    dead = _run(DeadHeadStats(0.0, 1.0, None, True, False))["models"]["crypto_m0_v17"]
    assert dead["verdict"] == "dead"


class _AssetFake:  # discriminates in_dist for BTC only; flat everywhere for ETH
    expert = None

    def __init__(self, mid):
        self.model_id = mid

    def predict_prob(self, pt, prices):
        if prices.attrs.get("asset") == "BTC" and pt.regime == "in_dist":
            m = pt.strike / float(prices["close"].iloc[-1])
            return max(0.0, min(1.0, 0.5 + 8.0 * (1.0 - m)))
        return 0.5


def test_run_triage_multi_asset_does_not_drop_btc():
    # Regression: the old merge collapsed BTC+ETH onto shared keys, so ETH (inserted
    # last) silently overwrote BTC. This fake discriminates strike for BTC but is
    # flat for ETH; if BTC were dropped the verdict would be structurally_flat.
    # Per-asset aggregation + majority-combine (>= half of 2 assets = 1) keeps BTC's
    # signal -> ood_flat, and BOTH assets' evidence is recorded under per_asset.
    members = [CohortMember("crypto_m0_v17", "tft")]
    rep = run_triage(
        members=members,
        assets=("BTC", "ETH"),
        load_prices=_fake_prices,
        make_predictor=lambda m: _AssetFake(m.model_id),
        cfg=GridConfig(),
        thr=Thresholds(),
        ann_vol=0.6,
        as_of=datetime(2026, 7, 17, tzinfo=UTC),
        tft_model_id="crypto_m0_v17",
    )
    model = rep["models"]["crypto_m0_v17"]
    assert model["verdict"] == "ood_flat"  # BTC's discrimination survived the combine
    assert model["per_asset"]["BTC"]["clean|in_dist"]["discriminates"] is True
    assert model["per_asset"]["ETH"]["clean|in_dist"]["discriminates"] is False


class _ViableFake:  # discriminates strike in EVERY regime (in_dist AND serving-OOD)
    expert = None

    def __init__(self, mid):
        self.model_id = mid

    def predict_prob(self, pt, prices):
        # A smooth monotone sigmoid in moneyness — stays interior across the wide
        # ±45% ood_strike grid (a hard-clipped ramp would saturate to a step and its
        # spearman ties would fail the shape gate), so it discriminates OOD strikes too.
        m = pt.strike / float(prices["close"].iloc[-1])
        return 1.0 / (1.0 + math.exp(12.0 * (m - 1.0)))


def test_run_triage_viable_is_reachable():
    # Regression for the single-bucket aggregate bug: a model that discriminates strike
    # in clean in-dist AND serving-OOD strikes must reach `viable`, not `ood_flat`.
    rep = run_triage(
        members=[CohortMember("crypto_m0_v17", "tft")],
        assets=("BTC",),
        load_prices=_fake_prices,
        make_predictor=lambda m: _ViableFake(m.model_id),
        cfg=GridConfig(),
        thr=Thresholds(),
        ann_vol=0.6,
        as_of=datetime(2026, 7, 17, tzinfo=UTC),
        tft_model_id="crypto_m0_v17",
    )
    assert rep["models"]["crypto_m0_v17"]["verdict"] == "viable"


class _NoDataFake:  # every prob NaN → no informative buckets on any asset/regime
    expert = None

    def __init__(self, mid):
        self.model_id = mid

    def predict_prob(self, pt, prices):
        return float("nan")


def test_run_triage_no_data_not_crash():
    # Total extraction failure (all NaN) must yield an honest `no_data` verdict — not a
    # KeyError crash and not a misleading `structurally_flat`.
    rep = run_triage(
        members=[CohortMember("crypto_m0_v17", "tft")],
        assets=("BTC",),
        load_prices=_fake_prices,
        make_predictor=lambda m: _NoDataFake(m.model_id),
        cfg=GridConfig(),
        thr=Thresholds(),
        ann_vol=0.6,
        as_of=datetime(2026, 7, 17, tzinfo=UTC),
        tft_model_id="crypto_m0_v17",
    )
    assert rep["models"]["crypto_m0_v17"]["verdict"] == "no_data"


def test_classify_tolerates_missing_cells():
    # classify must not KeyError when a (construction, regime) cell is absent from disc.
    assert classify({}, None, False, Thresholds()).label == "structurally_flat"
