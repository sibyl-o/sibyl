"""Tests for scripts/triage_v17_cohort.py (v17 cohort viability triage, Phase 1).

``scripts/`` is deliberately NOT on ``sys.path`` under the full pytest suite
(see tests/unit/scripts/test_seed_equities_challenger.py), so the module is
loaded by path via importlib. The loader re-exports the module's public names
into this test module's namespace, so test bodies reference them directly and
the header does not need editing as later tasks add names.
"""

from __future__ import annotations

import importlib.util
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
    t = tmp_path / "c.toml"
    t.write_text(
        '[[member]]\nmodel_id="crypto_tft_v17"\narchitecture="tft"\n'
        '[[member]]\nmodel_id="crypto_mamba_v17"\narchitecture="mamba"\n'
    )
    assert enumerate_cohort(t) == [  # noqa: F821 — exposed via _load_scripts_module
        CohortMember("crypto_tft_v17", "tft"),  # noqa: F821
        CohortMember("crypto_mamba_v17", "mamba"),  # noqa: F821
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
    m = boundary_metadata("BTC", 54_000.0)  # noqa: F821 — exposed via _load_scripts_module
    assert m.contract_type == "price_above"
    assert m.extra["strike"] == 54_000.0 and m.extra["direction"] == "above"


def test_sequence_for_clean_tracks_strike():
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    prices, ex, as_of = (
        _synth_prices(),
        CryptoFeatureExtractor(interval="1h"),
        datetime(2026, 7, 17, tzinfo=UTC),
    )
    near = sequence_for(  # noqa: F821 — exposed via _load_scripts_module
        ProbePoint(57_000.0, 1.0, "in_dist", "clean"),  # noqa: F821
        prices,
        extractor=ex,
        feature_cols=None,
        lookback=64,
        as_of=as_of,
    )
    far = sequence_for(  # noqa: F821 — exposed via _load_scripts_module
        ProbePoint(40_000.0, 1.0, "in_dist", "clean"),  # noqa: F821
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
    clean = sequence_for(  # noqa: F821 — exposed via _load_scripts_module
        ProbePoint(57_000.0, 1.0, "in_dist", "clean"),  # noqa: F821
        prices,
        extractor=ex,
        feature_cols=None,
        lookback=64,
        as_of=as_of,
    )
    inter = sequence_for(  # noqa: F821 — exposed via _load_scripts_module
        ProbePoint(57_000.0, 1.0, "in_dist", "interleaved"),  # noqa: F821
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
    g = build_probe_grid(60_000.0, GridConfig())  # noqa: F821
    cons = {p.construction for p in g}
    regs = {p.regime for p in g}
    assert cons == {"clean", "interleaved"}
    assert regs == {"in_dist", "ood_strike", "ood_tte"}
    clean_in = [p for p in g if p.construction == "clean" and p.regime == "in_dist"]
    assert len({round(p.strike) for p in clean_in}) >= 7  # dense strike grid
    # ood_strike holds TTE at the in-dist value; ood_tte sweeps the in-dist
    # near-money strike SET at the OOD short TTEs, so every bucket is
    # multi-strike and has a non-zero (measurable) reference spread.
    assert all(p.tte_days == GridConfig().ood_strike_tte for p in g if p.regime == "ood_strike")  # noqa: F821
    ood_tte_strikes = {
        round(p.strike) for p in g if p.regime == "ood_tte" and p.construction == "clean"
    }
    assert len(ood_tte_strikes) >= 7  # multi-strike per TTE bucket → reference spread > 0


def test_reference_spread_informative_and_measurable():
    spot = 60_000.0
    ref = reference_spread(build_probe_grid(spot, GridConfig()), spot, ann_vol=0.6)  # noqa: F821
    # A near-money in-dist bucket at 30d is genuinely INTERIOR (not saturated) —
    # a strike-aware model must move a lot across strikes there.
    near30 = ref[bucket_key(ProbePoint(spot, 30.0, "in_dist", "clean"))]  # noqa: F821
    assert 0.2 < near30 < 0.99
    # The redesigned ood_tte axis now has a NON-ZERO reference spread (was 0 as a
    # single-strike bucket) — the temporal-extrapolation axis is measurable.
    ott = ref[bucket_key(ProbePoint(spot * 0.90, 1 / 24, "ood_tte", "clean"))]  # noqa: F821
    assert ott > 0.10  # above reference_floor → an informative bucket


def _clean_in(strike, tte=1.0):  # noqa: F821 — exposed via _load_scripts_module
    return ProbePoint(strike, tte, "in_dist", "clean")  # noqa: F821


def test_monotone_decreasing_is_discriminating_shape():
    grid = [_clean_in(57_000), _clean_in(60_000), _clean_in(63_000)]
    st = strike_stats([0.9, 0.5, 0.1], grid)[bucket_key(grid[0])]  # noqa: F821
    assert round(st.spread, 3) == 0.8 and st.spearman <= -0.99 and st.mono_violation == 0.0


def test_nonmonotone_spike_flagged():
    grid = [_clean_in(57_000), _clean_in(60_000), _clean_in(63_000)]
    st = strike_stats([0.0, 1.0, 0.0], grid)[bucket_key(grid[0])]  # noqa: F821
    assert (
        st.spread == 1.0 and st.spearman > -0.7 and st.mono_violation > 0.0
    )  # NOT clean discrimination


def test_majority_rule_one_lucky_bucket_does_not_pass():
    # 4 informative in_dist/clean buckets; only 1 passes → not discriminating
    stats = {  # noqa: F821
        f"clean|in_dist|{i}d": BucketStat(0.5 if i == 0 else 0.0, -1.0, 0.0, 5)  # noqa: F821
        for i in range(4)
    }
    ref = {f"clean|in_dist|{i}d": 0.6 for i in range(4)}
    out = aggregate(stats, ref, thr=Thresholds())  # noqa: F821
    assert (
        out[("clean", "in_dist")].discriminates is False and out[("clean", "in_dist")].n_pass == 1
    )  # noqa: F821


def test_majority_pass_discriminates():
    stats = {f"clean|in_dist|{i}d": BucketStat(0.4, -1.0, 0.0, 5) for i in range(4)}  # noqa: F821
    ref = {f"clean|in_dist|{i}d": 0.6 for i in range(4)}
    out = aggregate(stats, ref, thr=Thresholds())  # noqa: F821
    assert out[("clean", "in_dist")].discriminates is True  # noqa: F821


def test_uninformative_buckets_excluded():
    stats = {"clean|ood_strike|1.0d": BucketStat(0.02, -1.0, 0.0, 5)}  # noqa: F821
    ref = {"clean|ood_strike|1.0d": 0.05}  # below reference_floor 0.10 → excluded
    out = aggregate(stats, ref, thr=Thresholds())  # noqa: F821
    assert (
        out[("clean", "ood_strike")].n_informative == 0
        and out[("clean", "ood_strike")].discriminates is False
    )  # noqa: F821


def test_identical_inputs_are_probe_degenerate_not_dead():
    seqs = [np.zeros((8, 4)) for _ in range(4)]  # identical → probe broken
    s = deadhead_probe(lambda x: 0.5, seqs, thr=Thresholds())  # noqa: F821
    assert s.probe_degenerate is True and s.dead is False  # noqa: F821


def test_distinct_inputs_constant_output_is_dead():
    seqs = [np.full((8, 4), i, float) for i in range(4)]
    s = deadhead_probe(lambda x: 0.42, seqs, thr=Thresholds())  # noqa: F821
    assert s.probe_degenerate is False and s.dead is True  # noqa: F821


def test_distinct_inputs_varying_output_alive():
    seqs = [np.full((8, 4), i, float) for i in range(4)]
    s = deadhead_probe(lambda x: float(x.mean()), seqs, thr=Thresholds())  # noqa: F821
    assert s.dead is False  # noqa: F821


def _disc(clean_in, inter_in, ood_strike):  # noqa: F821 — exposed via _load_scripts_module
    return {
        ("clean", "in_dist"): DiscResult(clean_in, 1, 4, 4 if clean_in else 0),  # noqa: F821
        ("interleaved", "in_dist"): DiscResult(inter_in, 1, 4, 4 if inter_in else 0),  # noqa: F821
        ("clean", "ood_strike"): DiscResult(ood_strike, 1, 4, 4 if ood_strike else 0),  # noqa: F821
    }


def test_construction_flat_is_retrain_viable():
    v = classify(_disc(False, True, False), None, weak_flag=False, thr=None)  # noqa: F821
    assert v == Verdict("construction_flat", False)  # noqa: F821


def test_ood_flat():
    assert (  # noqa: F821
        classify(_disc(True, True, False), None, False, None) == Verdict("ood_flat", False)  # noqa: F821
    )


def test_structurally_flat_needs_both_flat():
    v = classify(  # noqa: F821
        _disc(False, False, False),
        DeadHeadStats(0.02, 1.0, None, False, False),  # noqa: F821
        False,
        None,
    )
    assert v == Verdict("structurally_flat", False)  # noqa: F821


def test_dead():
    v = classify(  # noqa: F821
        _disc(False, False, False),
        DeadHeadStats(0.0, 1.0, None, True, False),
        False,
        None,  # noqa: F821
    )
    assert v == Verdict("dead", False)  # noqa: F821


def test_viable():
    assert classify(_disc(True, True, True), None, False, None) == Verdict("viable", False)  # noqa: F821


def test_summarize_candidate1_requires_causal_true_when_tft_viable():
    vs = {
        "crypto_tft_v17": Verdict("ood_flat", False),  # noqa: F821
        "b": Verdict("ood_flat", False),  # noqa: F821
        "c": Verdict("construction_flat", False),  # noqa: F821
        "d": Verdict("dead", False),  # noqa: F821
        "e": Verdict("structurally_flat", False),  # noqa: F821
    }
    assert (  # noqa: F821
        summarize(vs, tft_model_id="crypto_tft_v17", causal=True)["recommendation"]  # noqa: F821
        == "candidate_1"
    )
    # causal FALSE with TFT viable → mixed (not candidate_4)
    assert (  # noqa: F821
        summarize(vs, tft_model_id="crypto_tft_v17", causal=False)["recommendation"]  # noqa: F821
        == "mixed"
    )


def test_summarize_candidate4_needs_structural_and_not_causal_true():
    vs = {k: Verdict("structurally_flat", False) for k in ("a", "b", "c")}  # noqa: F821
    vs["crypto_tft_v17"] = Verdict("dead", False)  # noqa: F821
    vs["e"] = Verdict("dead", False)  # noqa: F821
    assert (  # noqa: F821
        summarize(vs, tft_model_id="crypto_tft_v17", causal=None)["recommendation"]  # noqa: F821
        == "candidate_4"
    )
