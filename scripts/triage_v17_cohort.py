"""Read-only Phase-1 viability triage for the v17 crypto DL cohort.
See docs/superpowers/specs/2026-07-17-v17-cohort-triage-design.md. Classifies each
model by whether it discriminates strike (clean vs interleaved construction, in-dist
vs serving-OOD). Writes ONE research JSON; never touches a model or the serving path."""

from __future__ import annotations

import argparse
import json
import math
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.sequence_builder import build_contract_sequence


@dataclass(frozen=True)
class CohortMember:
    model_id: str
    architecture: str


def enumerate_cohort(config_path: str | Path) -> list[CohortMember]:
    # The production cohort config (configs/paper_crypto_v17_cohort.toml) declares
    # members under [[predictors]]; accept [[member]] too for hand-written fixtures.
    data = tomllib.loads(Path(config_path).read_text(encoding="utf-8"))
    entries = data.get("predictors") or data.get("member") or []
    return [CohortMember(m["model_id"], m["architecture"]) for m in entries]


@dataclass(frozen=True)
class ProbePoint:
    strike: float
    tte_days: float
    regime: str  # in_dist | ood_strike | ood_tte
    construction: str  # clean | interleaved


def boundary_metadata(asset: str, strike: float) -> ContractMetadata:
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=f"{asset}-boundary-{strike}",
        extra={"asset": asset, "strike": float(strike), "direction": "above"},
    )


def _asset_of(prices: pd.DataFrame) -> str:
    return str(prices.attrs.get("asset", "BTC"))


def _default_feature_names(extractor: Any) -> list[str] | None:
    for a in ("feature_names", "feature_cols", "names"):
        v = getattr(extractor, a, None)
        v = v() if callable(v) else v
        if v:
            return list(v)
    return None


def _with_expiry(meta: ContractMetadata, as_of: datetime, tte_days: float) -> ContractMetadata:
    # Step 3a characterization (real CryptoFeatureExtractor._contract_features,
    # src/sibyl/domains/crypto/features/extractor.py:1085-1091): TTE is NOT
    # keyed by a single `expiry_ts` (that string has zero occurrences in the
    # module — the brief's guess was wrong). The extractor instead reads three
    # separate int fields off `metadata.extra` — `expiry_year`/`expiry_month`/
    # `expiry_day` — and builds `datetime(year, month, day, 23, 59, 59, UTC)`
    # itself. TTE IS controllable via `ContractMetadata.extra`, just via this
    # 3-key calendar-date triple rather than an epoch timestamp, so no
    # `tte_uncontrolled` fallback is needed.
    expiry = as_of + timedelta(days=tte_days)
    meta.extra["expiry_year"] = expiry.year
    meta.extra["expiry_month"] = expiry.month
    meta.extra["expiry_day"] = expiry.day
    return meta


def sequence_for(
    point: ProbePoint,
    prices: pd.DataFrame,
    *,
    extractor: Any,
    feature_cols: list[str] | None,
    lookback: int,
    as_of: datetime,
    context: dict[str, Any] | None = None,
) -> np.ndarray | None:
    # `context` is the supplementary-data dict (macro/funding/OI/on-chain/DeFi/options)
    # the PRODUCTION serve path passes (cohort_shadow_daemon via load_supplementary_context).
    # Omitting it leaves ~11 macro/on-chain features NaN that production populates, so the
    # triage must pass it to evaluate the models on serve-faithful inputs.
    asset = _asset_of(prices)
    names = feature_cols if feature_cols is not None else _default_feature_names(extractor)
    if point.construction == "clean":
        meta = _with_expiry(boundary_metadata(asset, point.strike), as_of, point.tte_days)
        clean_seq: np.ndarray | None = build_contract_sequence(
            extractor=extractor,
            prices=prices,
            metadata=meta,
            as_of=as_of,
            lookback=lookback,
            feature_names=names,
            context=context,
        )
        return clean_seq
    # interleaved: build the clean sequence, then overwrite each earlier timestep's
    # strike-derived features with those from a rotated synthetic strike, leaving the
    # FINAL timestep at point.strike (mimics the training frame's per-timestep grid cells).
    base: np.ndarray | None = build_contract_sequence(
        extractor=extractor,
        prices=prices,
        metadata=_with_expiry(boundary_metadata(asset, point.strike), as_of, point.tte_days),
        as_of=as_of,
        lookback=lookback,
        feature_names=names,
        context=context,
    )
    if base is None:
        return None
    spot = float(prices["close"].iloc[-1])
    rotated = [spot * f for f in (0.9, 0.95, 1.0, 1.05, 1.1)]
    out = base.copy()
    for i in range(out.shape[0] - 1):  # all but the final timestep
        k = rotated[i % len(rotated)]
        alt = build_contract_sequence(
            extractor=extractor,
            prices=prices,
            metadata=_with_expiry(boundary_metadata(asset, k), as_of, point.tte_days),
            as_of=as_of,
            lookback=lookback,
            feature_names=names,
            context=context,
        )
        if alt is not None:
            out[i] = alt[i]
    return out


@dataclass(frozen=True)
class GridConfig:
    in_dist_strike_pcts: tuple[float, ...] = (0.90, 0.95, 0.98, 1.00, 1.02, 1.05, 1.10)
    ood_strike_pcts: tuple[float, ...] = (0.55, 0.70, 0.87, 1.13, 1.30, 1.45)
    in_dist_tte_days: tuple[float, ...] = (1.0, 7.0, 30.0)
    ood_tte_days: tuple[float, ...] = (5 / 1440, 1 / 24)
    ood_strike_tte: float = 1.0  # in-dist TTE used for the strike-only OOD sweep


def build_probe_grid(spot: float, cfg: GridConfig) -> list[ProbePoint]:
    pts: list[ProbePoint] = []
    for c in ("clean", "interleaved"):
        for pct in cfg.in_dist_strike_pcts:
            for tte in cfg.in_dist_tte_days:
                pts.append(ProbePoint(spot * pct, tte, "in_dist", c))
        for pct in cfg.ood_strike_pcts:
            pts.append(ProbePoint(spot * pct, cfg.ood_strike_tte, "ood_strike", c))
        # ood_tte isolates TEMPORAL extrapolation: sweep the same near-money
        # in-dist strike SET at the OOD short TTEs, so each bucket has multiple
        # strikes and a NON-ZERO reference spread (a single near-spot strike
        # would give reference spread 0 → excluded → the axis could never
        # contribute; redesign 2026-07-17).
        for tte in cfg.ood_tte_days:
            for pct in cfg.in_dist_strike_pcts:
                pts.append(ProbePoint(spot * pct, tte, "ood_tte", c))
    return pts


def bucket_key(p: ProbePoint) -> str:
    return f"{p.construction}|{p.regime}|{p.tte_days}d"


def _digital_p_above(spot: float, strike: float, tte_days: float, ann_vol: float) -> float:
    # Lognormal P(S_T > K) with zero drift: N(d2), d2 = -ln(K/S)/(vol*sqrt(T)) - 0.5*vol*sqrt(T)
    t = max(tte_days / 365.0, 1e-9)
    v = max(ann_vol * math.sqrt(t), 1e-9)
    d2 = (-math.log(strike / spot) / v) - 0.5 * v
    return 0.5 * math.erfc(-d2 / math.sqrt(2))


def reference_spread(grid: list[ProbePoint], spot: float, *, ann_vol: float) -> dict[str, float]:
    by_bucket: dict[str, list[float]] = {}
    for p in grid:
        by_bucket.setdefault(bucket_key(p), []).append(
            _digital_p_above(spot, p.strike, p.tte_days, ann_vol)
        )
    return {k: (max(v) - min(v) if v else 0.0) for k, v in by_bucket.items()}


@dataclass(frozen=True)
class BucketStat:
    spread: float
    spearman: float
    mono_violation: float
    n: int


def _spearman(x: list[float], y: list[float]) -> float:
    n = len(x)
    if n < 2:
        return 0.0

    def rank(v):
        order = sorted(range(n), key=lambda i: v[i])
        r = [0.0] * n
        for pos, i in enumerate(order):
            r[i] = float(pos)
        return r

    rx, ry = rank(x), rank(y)
    mx, my = sum(rx) / n, sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = (sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry)) ** 0.5
    return num / den if den else 0.0


def strike_stats(probs: list[float | None], grid: list[ProbePoint]) -> dict[str, BucketStat]:
    by: dict[str, list[tuple[float, float]]] = {}
    for p, pt in zip(probs, grid, strict=True):
        # Skip missing AND non-finite probs. main()'s predict_prob returns NaN when
        # sequence_for can't build a sequence (likely for OOD/aged probe points on
        # real data); a NaN is not None, so without this guard it would silently
        # enter spread/spearman and corrupt the whole bucket's DiscResult.
        if p is None or not math.isfinite(p):
            continue
        by.setdefault(bucket_key(pt), []).append((pt.strike, float(p)))
    out: dict[str, BucketStat] = {}
    for k, pairs in by.items():
        pairs.sort(key=lambda t: t[0])
        ks = [s for s, _ in pairs]
        ps = [q for _, q in pairs]
        spread = (max(ps) - min(ps)) if ps else 0.0
        viol = (
            (sum(1 for i in range(len(ps) - 1) if ps[i + 1] > ps[i]) / max(len(ps) - 1, 1))
            if len(ps) > 1
            else 0.0
        )
        out[k] = BucketStat(spread, _spearman(ks, ps), viol, len(ps))
    return out


@dataclass(frozen=True)
class Thresholds:
    rel_threshold: float = 0.30
    spearman_max: float = -0.7
    weak_rel_lo: float = 0.05
    reference_floor: float = 0.10
    input_feature_floor: float = 1e-4
    dead_var: float = 1e-6


@dataclass(frozen=True)
class DiscResult:
    discriminates: bool
    best_rel: float
    n_informative: int
    n_pass: int


# Sentinel for a (construction, regime) cell that produced NO informative buckets on
# ANY asset (total extraction failure) — read via .get() so classify/run_triage never
# KeyError; the n_informative==0 makes "no gradeable evidence" visible in the JSON.
_ABSENT = DiscResult(False, 0.0, 0, 0)


def _split_key(k: str) -> tuple[str, str]:
    c, r, _ = k.split("|")
    return c, r


def aggregate(
    stats: dict[str, BucketStat], reference: dict[str, float], *, thr: Thresholds
) -> dict[tuple[str, str], DiscResult]:
    groups: dict[tuple[str, str], list[tuple[BucketStat, float]]] = {}
    for k, st in stats.items():
        ref = reference.get(k, 0.0)
        groups.setdefault(_split_key(k), []).append((st, ref))
    out: dict[tuple[str, str], DiscResult] = {}
    for cr, items in groups.items():
        informative = [(st, ref) for st, ref in items if ref > thr.reference_floor]
        rels = [st.spread / ref for st, ref in informative]
        n_pass = sum(
            1
            for (st, ref), rel in zip(informative, rels)
            if rel >= thr.rel_threshold and st.spearman <= thr.spearman_max
        )
        n_inf = len(informative)
        # Require a majority of informative buckets, and >=2 when there ARE >=2
        # (the anti-lucky-bucket guard). But a group with a SINGLE informative
        # bucket (e.g. ood_strike, which is one fixed-TTE bucket by design, or an
        # in_dist regime where 2 of 3 TTEs are uninformative) must be decidable on
        # that one bucket — otherwise `viable` is unreachable and a genuinely
        # OOD-strike-discriminating model is silently downgraded to `ood_flat`.
        need = 1 if n_inf == 1 else max(2, math.ceil(n_inf / 2))
        disc = n_inf > 0 and n_pass >= need
        out[cr] = DiscResult(disc, max(rels) if rels else 0.0, n_inf, n_pass)
    return out


@dataclass(frozen=True)
class DeadHeadStats:
    output_variance: float
    input_feature_spread: float
    final_layer_l2: float | None
    dead: bool
    probe_degenerate: bool


def _mean_pairwise_l2(seqs: list[np.ndarray]) -> float:
    # NaN-robust: compute pairwise L2 over the dims finite in ALL sequences (a single
    # COMMON mask, not a per-pair one — so every pair is measured on the same subspace
    # and the magnitudes are comparable). The crypto feature set carries residual NaN
    # even on the production serve path (long-lookback + tick-microstructure features),
    # so a plain norm would be NaN and defeat the probe. Masking to the common finite
    # dims lets the strike-derived features (moneyness etc., finite and varying across
    # distinct strikes) register real input spread, so the dead-vs-flat distinction
    # survives. No commonly-finite dim → NaN → probe_degenerate. (in_spread is only used
    # as a >input_feature_floor distinctness GATE, not a calibrated magnitude.)
    if len(seqs) < 2:
        return 0.0
    common = np.isfinite(np.stack(seqs)).all(axis=0)
    if not common.any():
        return float("nan")
    ds = [
        float(np.sqrt(np.sum(((seqs[i] - seqs[j])[common]) ** 2)))
        for i in range(len(seqs))
        for j in range(i + 1, len(seqs))
    ]
    return sum(ds) / len(ds) if ds else float("nan")


def _final_layer_l2(expert: Any) -> float | None:
    if expert is None:
        return None
    try:
        module = getattr(expert, "model", expert)
        params = [p for _, p in module.named_parameters() if p.ndim >= 1]
        return float(params[-1].detach().float().norm().item()) if params else None
    except Exception:  # noqa: BLE001 — best-effort diagnostic
        return None


def deadhead_probe(
    predict_fn: Callable[[Any], float],
    sequences: list[np.ndarray],
    *,
    expert: Any = None,
    thr: Thresholds,
) -> DeadHeadStats:
    in_spread = _mean_pairwise_l2(sequences)
    # Inputs must be VERIFIABLY distinct before we assert `dead`. They aren't when
    # the spread is below floor (identical inputs) OR non-finite — the crypto feature
    # set carries a large NaN family (CEX order-book block, NaN until the capture
    # daemon's first enable), and any NaN makes the pairwise L2 NaN. In both cases we
    # cannot tell a dead head from a degenerate probe, so we report probe_degenerate
    # and never assert `dead` (spec Probe B contract). `NaN < floor` is False, so
    # without the explicit isfinite check the NaN case would silently slip through.
    degenerate = not math.isfinite(in_spread) or in_spread < thr.input_feature_floor
    outs = np.array([float(predict_fn(s)) for s in sequences], dtype=float)
    var = float(outs.var())  # recorded even when degenerate (preserves the signal)
    return DeadHeadStats(
        var,
        in_spread,
        _final_layer_l2(expert),
        dead=(not degenerate) and var < thr.dead_var,
        probe_degenerate=degenerate,
    )


@dataclass(frozen=True)
class Verdict:
    label: str
    weak: bool


def classify(
    disc: dict[tuple[str, str], DiscResult],
    deadhead: DeadHeadStats | None,
    weak_flag: bool,
    thr: Any,
) -> Verdict:
    if deadhead is not None and deadhead.probe_degenerate:
        return Verdict("probe_degenerate", weak_flag)
    clean_in = disc.get(("clean", "in_dist"), _ABSENT).discriminates
    inter_in = disc.get(("interleaved", "in_dist"), _ABSENT).discriminates
    ood = disc.get(("clean", "ood_strike"), _ABSENT).discriminates
    if clean_in and ood:
        return Verdict("viable", False)
    if clean_in and not ood:
        return Verdict("ood_flat", False)
    if not clean_in and inter_in:
        return Verdict("construction_flat", False)  # retrain-viable: clean-construction switch
    if deadhead is not None and deadhead.dead:
        return Verdict("dead", weak_flag)
    if weak_flag:
        return Verdict("weak", True)
    return Verdict("structurally_flat", False)


_SCOPE_TAG = (
    "single-architecture (TFT) causal; the other four are observationally scored — "
    "the causal result validates the data-fix mechanism, not per-architecture success"
)


def summarize(
    verdicts: dict[str, Verdict], *, tft_model_id: str, causal: bool | None
) -> dict[str, Any]:
    lbls = (
        "viable",
        "ood_flat",
        "construction_flat",
        "structurally_flat",
        "weak",
        "dead",
        "probe_degenerate",
        "no_data",  # total extraction failure — grouped/surfaced, counted toward nothing
    )
    by = {label: [m for m, v in verdicts.items() if v.label == label] for label in lbls}
    n_retrain_viable = len(by["viable"]) + len(by["ood_flat"]) + len(by["construction_flat"])
    n_dead = len(by["dead"])
    n_struct = len(by["structurally_flat"])
    tft_v = verdicts.get(tft_model_id)
    tft_viable = tft_v is not None and tft_v.label in (
        "viable",
        "ood_flat",
        "construction_flat",
    )
    if n_retrain_viable == 0 and n_struct < 3:
        rec = "shelve"
    elif n_retrain_viable >= 3 and n_dead <= 1 and (causal is True or not tft_viable):
        rec = "candidate_1"
    elif n_retrain_viable >= 3 and n_dead <= 1 and causal is False and tft_viable:
        rec = "mixed"
    elif n_struct >= 3 and causal is not True:
        rec = "candidate_4"
    elif n_struct >= 3 and causal is True:
        rec = "mixed"
    else:
        rec = "mixed"
    rationale = (
        f"{n_retrain_viable} retrain-viable, {n_struct} structural, {n_dead} dead; causal={causal}"
    )
    return {
        **by,
        "n_retrain_viable": n_retrain_viable,
        "recommendation": rec,
        "causal": causal,
        "scope": _SCOPE_TAG,
        "rationale": rationale,
    }


def run_triage(
    *, members, assets, load_prices, make_predictor, cfg, thr, ann_vol, as_of, tft_model_id
) -> dict:
    prices = {a: load_prices(a) for a in assets}
    spot = {a: float(prices[a]["close"].iloc[-1]) for a in assets}
    grids = {a: build_probe_grid(spot[a], cfg) for a in assets}
    refs = {a: reference_spread(grids[a], spot[a], ann_vol=ann_vol) for a in assets}

    verdicts: dict[str, Verdict] = {}
    models_out: dict[str, Any] = {}
    for member in members:
        pred = make_predictor(member)
        # Aggregate each asset SEPARATELY on its own strike ladder, then combine at
        # the verdict level. Merging BTC's ~60k strikes with ETH's ~3k strikes into
        # one spearman would be meaningless — absolute strike is not comparable across
        # coins (only moneyness is), and a naive merge silently dropped all but the
        # last asset. So assets never share a bucket; per-asset evidence is preserved.
        per_asset: dict[str, dict[tuple[str, str], DiscResult]] = {}
        for a in assets:
            probs = [pred.predict_prob(pt, prices[a]) for pt in grids[a]]
            per_asset[a] = aggregate(strike_stats(probs, grids[a]), refs[a], thr=thr)
        disc = _combine_assets(per_asset)
        # If NO asset produced a single informative in-dist bucket (total extraction
        # failure — e.g. every prob NaN), there is nothing to grade: record `no_data`
        # honestly rather than crashing (missing key) or mislabeling `structurally_flat`.
        in_dist_evidence = (
            disc.get(("clean", "in_dist"), _ABSENT).n_informative > 0
            or disc.get(("interleaved", "in_dist"), _ABSENT).n_informative > 0
        )
        if not in_dist_evidence:
            v = Verdict("no_data", False)
            verdicts[member.model_id] = v
            models_out[member.model_id] = {
                "disc": {f"{c}|{r}": vars(d) for (c, r), d in disc.items()},
                "per_asset": {
                    a: {f"{c}|{r}": vars(d) for (c, r), d in ad.items()}
                    for a, ad in per_asset.items()
                },
                "deadhead": None,
                "verdict": v.label,
                "weak": v.weak,
            }
            continue
        clean_flat = not disc.get(("clean", "in_dist"), _ABSENT).discriminates
        inter_flat = not disc.get(("interleaved", "in_dist"), _ABSENT).discriminates
        dh = None
        if clean_flat and inter_flat:
            # A both-flat model MIGHT be a dead/saturated head OR a live head that
            # can't rank strike. Only the predictor can tell them apart, because the
            # check needs the REAL model run on REAL distinct-strike sequences — a
            # stub predict_fn would force output_variance=0 and mislabel every
            # structurally-flat model as `dead`. So run_triage stays torch-free and
            # delegates to an optional `.deadhead(grid, prices, *, thr)` hook on the
            # predictor (mirrors the existing getattr(pred, "expert") seam). A fake
            # predictor without the hook → dh stays None → classify falls through to
            # weak/structurally_flat.
            hook = getattr(pred, "deadhead", None)
            if hook is not None:
                dh = hook(grids[assets[0]], prices[assets[0]], thr=thr)
        weak = _weak_flag(disc, thr)
        v = classify(disc, dh, weak, thr)
        verdicts[member.model_id] = v
        models_out[member.model_id] = {
            "disc": {f"{c}|{r}": vars(d) for (c, r), d in disc.items()},
            "per_asset": {
                a: {f"{c}|{r}": vars(d) for (c, r), d in ad.items()} for a, ad in per_asset.items()
            },
            "deadhead": None if dh is None else vars(dh),
            "verdict": v.label,
            "weak": v.weak,
        }
    return {
        "generated_at": as_of.isoformat(),
        "spot": spot,
        "thresholds": vars(thr),
        "models": models_out,
        "summary": summarize(verdicts, tft_model_id=tft_model_id, causal=None),
    }


def _combine_assets(
    per_asset: dict[str, dict[tuple[str, str], DiscResult]],
) -> dict[tuple[str, str], DiscResult]:
    """Combine per-asset DiscResults into one headline per (construction, regime).

    A cell discriminates iff a MAJORITY (>= half) of the assets with informative
    data there discriminate. The diagnostic question is "is the model architecturally
    strike-blind?" — ranking strike on a majority of assets shows it is not. Assets
    with no informative data in a cell are skipped, not counted as failures, so one
    coin's missing history cannot fail an otherwise-fine model. Full per-asset
    evidence is kept in the JSON (`per_asset`), so a stricter/looser rule can be
    recomputed without re-running.

    Note the DELIBERATE asymmetry with `aggregate` (across TTE buckets within one
    asset): that layer is anti-fluke-strict (>=2 buckets when >=2 exist, so a single
    lucky bucket can't decide); this cross-ASSET layer is intentionally lenient
    (>= half), because architectural strike-blindness is refuted by ranking strike on
    any coin. The two operate on different axes and are not meant to match.
    """
    keys = {cr for ad in per_asset.values() for cr in ad}
    out: dict[tuple[str, str], DiscResult] = {}
    for cr in keys:
        cells = [ad[cr] for ad in per_asset.values() if cr in ad]
        informative = [c for c in cells if c.n_informative > 0]
        n_disc = sum(1 for c in informative if c.discriminates)
        need = max(1, math.ceil(len(informative) / 2)) if informative else 1
        out[cr] = DiscResult(
            bool(informative) and n_disc >= need,
            max((c.best_rel for c in cells), default=0.0),
            sum(c.n_informative for c in cells),
            sum(c.n_pass for c in cells),
        )
    return out


def _weak_flag(disc, thr) -> bool:
    r = disc.get(("clean", "in_dist"))
    return r is not None and thr.weak_rel_lo <= r.best_rel < thr.rel_threshold


def _json_safe(obj: Any) -> Any:
    # Non-finite floats (NaN/Inf) are not valid JSON per RFC-8259; map them to null
    # so downstream consumers with strict parsers can read the artifact.
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="v17 cohort viability triage — Phase 1 (read-only)")
    ap.add_argument("--config", default="configs/paper_crypto_v17_cohort.toml")
    ap.add_argument("--models-root", default="models")
    ap.add_argument("--data-dir", default="data/crypto")
    ap.add_argument("--assets", default="BTC,ETH")
    ap.add_argument("--interval", default="1h")
    ap.add_argument("--ann-vol", type=float, default=0.6)
    ap.add_argument("--tft-model-id", default="crypto_tft_v17")
    ap.add_argument("--out-dir", default="data/research")
    ap.add_argument(
        "--price-lookback-bars",
        type=int,
        default=200,
        help="serve-parity price history: fetch max_lookback + max(this, 200) bars "
        "(matches cohort_shadow_daemon's PRICE_HEADROOM_BARS=200)",
    )
    args = ap.parse_args(argv)
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.data.store_loaders import load_supplementary_context
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
    from sibyl.domains.crypto.single_expert_predictor import SingleExpertPredictor

    store = CryptoDataStore(args.data_dir)
    extractor = CryptoFeatureExtractor(interval=args.interval)
    price_service = CryptoPriceService(store, interval=args.interval)
    as_of = datetime.now(UTC)
    assets = tuple(a.strip() for a in args.assets.split(","))
    members = enumerate_cohort(args.config)

    # Serve-parity supplementary context (macro/funding/OI/on-chain/DeFi/options) — the
    # exact dict cohort_shadow_daemon passes to build_contract_sequence. Without it ~11
    # macro/on-chain features are wrongly NaN vs production, confounding the verdicts.
    contexts = {a: load_supplementary_context(store, a, as_of) for a in assets}
    _pred_cache: dict[str, Any] = {}  # memoize so sizing + run_triage don't double-load

    def make_predictor(member: CohortMember):
        if member.model_id in _pred_cache:
            return _pred_cache[member.model_id]
        p = SingleExpertPredictor(
            model_id=member.model_id, models_root=args.models_root, architecture=member.architecture
        )

        def predict_prob(point, prices):
            seq = sequence_for(
                point,
                prices,
                extractor=extractor,
                feature_cols=p.feature_cols,
                lookback=p.lookback,
                as_of=as_of,
                context=contexts.get(_asset_of(prices)),
            )
            return float("nan") if seq is None else float(p.predict(seq).probability)

        def deadhead(grid, prices, *, thr):
            # REAL dead-head probe: build a sequence per distinct-strike clean/in_dist
            # point and check whether the model's output actually varies. Distinct
            # strikes give distinct inputs only if strike is encoded — input_feature_floor
            # (Task 7) catches the degenerate case where it is not.
            ctx = contexts.get(_asset_of(prices))
            pts = [pt for pt in grid if pt.construction == "clean" and pt.regime == "in_dist"]
            seqs = [
                sequence_for(
                    pt,
                    prices,
                    extractor=extractor,
                    feature_cols=p.feature_cols,
                    lookback=p.lookback,
                    as_of=as_of,
                    context=ctx,
                )
                for pt in pts
            ]
            seqs = [s for s in seqs if s is not None]
            if len(seqs) < 2:
                return None
            return deadhead_probe(
                lambda s: float(p.predict(s).probability),
                seqs,
                expert=getattr(p, "_expert", None),
                thr=thr,
            )

        p.predict_prob = predict_prob  # type: ignore[attr-defined]
        p.deadhead = deadhead  # type: ignore[attr-defined]
        p.expert = getattr(p, "_expert", None)  # type: ignore[attr-defined]
        _pred_cache[member.model_id] = p
        return p

    # Build predictors once (cached) to size price history like production:
    # cohort_shadow_daemon fetches max_lookback + max(price_lookback_bars, HEADROOM=200).
    max_lookback = max((make_predictor(m).lookback for m in members), default=30)
    price_bars = max_lookback + max(args.price_lookback_bars, 200)

    def load_prices(asset):
        df = price_service.get_prices(asset, lookback_bars=price_bars)
        df.attrs["asset"] = asset
        return df

    rep = run_triage(
        members=members,
        assets=assets,
        load_prices=load_prices,
        make_predictor=make_predictor,
        cfg=GridConfig(),
        thr=Thresholds(),
        ann_vol=args.ann_vol,
        as_of=as_of,
        tft_model_id=args.tft_model_id,
    )
    out = Path(args.out_dir) / f"v17_cohort_triage_{as_of.strftime('%Y%m%dT%H%M%SZ')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    # Sanitize non-finite floats (deadhead input_feature_spread is NaN on the NaN-heavy
    # crypto feature set) to null so the artifact is RFC-8259 valid for any consumer.
    out.write_text(json.dumps(_json_safe(rep), indent=1, default=str) + "\n")
    print(f"\nv17 triage → {out}")
    for mid, m in rep["models"].items():
        print(f"  {mid:28s} {m['verdict']}{' (weak)' if m['weak'] else ''}")
    print(f"  recommendation: {rep['summary']['recommendation']} — {rep['summary']['rationale']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
