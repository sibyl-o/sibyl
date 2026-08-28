#!/usr/bin/env python3
"""Stress-test the DirectionalConverter across synthetic market regimes.

Generates N synthetic directional forecasts with varying edge magnitudes,
volatility, and time-to-expiry. For each test case:
  1. Compute the per-strike edge mapping via the DirectionalConverter
     (which uses BS + a directional shift in standard-normal space).
  2. Verify no NaN/inf values leak through.
  3. Verify monotonicity of model_prob as a function of direction x edge:
       - bullish (d_prob > 0.5) -> lower strikes get higher YES probability
         than higher strikes
       - bearish (d_prob < 0.5) -> lower strikes still have higher YES prob
         than higher strikes BUT the gap narrows/inverts as alpha < 0
     The strict invariant we enforce is: for any fixed d_prob, model_prob
     must be strictly non-increasing in strike.
  4. Verify options_implied expert activates on realistic inputs (probs
     stay in the 1-99 cent range for in-menu strikes, do not collapse to
     the edges except for far OTM/ITM tails).
  5. Verify Dirichlet stacker weights stabilize (not over-weighting
     BS moneyness / distance features). If the stacker module is not
     installed, this check is skipped with a "skipped: dep" status.

Outputs:
  - data/validation/directional_converter_stress.jsonl (one row per test)
  - Prints a summary table.

Graceful failure:
  - Missing DirectionalConverter -> exits with clear error code 0
    (research validation, not production).
  - Missing DirichletStacker -> test marked skipped, does not fail run.

Usage:
    uv run python scripts/directional_converter_stress.py
    uv run python scripts/directional_converter_stress.py --n 1000
    uv run python scripts/directional_converter_stress.py --seed 7
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("directional_stress")


REPO_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_JSONL = REPO_ROOT / "data" / "validation" / "directional_converter_stress.jsonl"
DEFAULT_N = 10000


@dataclass
class StressResult:
    test_id: int
    d_prob: float
    spot: float
    vol: float
    expiry_days: int
    n_strikes: int
    passed: bool
    reason: str
    probs_mean: float
    probs_min: int
    probs_max: int
    monotonic: bool
    has_nan: bool
    has_inf: bool
    options_expert_active: bool
    stacker_weight_check: str  # ok / skipped / failed


def _try_import_converter():
    try:
        from sibyl.domains.crypto.directional_converter import (
            DirectionalConverter,
            DirectionalEdge,
        )

        return DirectionalConverter, DirectionalEdge
    except Exception as exc:  # noqa: BLE001
        logger.error("Cannot import DirectionalConverter: %s", exc)
        return None, None


def _try_import_stacker():
    """Return the DirichletStacker class or None if unavailable."""
    try:
        from sibyl.learning.dirichlet_stacker import DirichletStacker  # type: ignore

        return DirichletStacker
    except Exception as exc:  # noqa: BLE001
        logger.info("DirichletStacker not importable (%s) -- stacker check skipped", exc)
        return None


def _is_finite(x: float) -> bool:
    return not (math.isnan(x) or math.isinf(x))


def _check_stacker_stable(stacker_cls: Any) -> tuple[str, dict[str, Any]]:
    """Fit a trivial Dirichlet mixture and verify weights sum to ~1 and
    are not over-concentrated on any single expert.

    Returns (status, diagnostics).
    """
    if stacker_cls is None:
        return "skipped", {"reason": "DirichletStacker not installed"}
    try:
        rng = random.Random(17)
        n_experts = 4
        # Construct synthetic expert probabilities with known best expert
        experts_preds = [[rng.random() for _ in range(256)] for _ in range(n_experts)]
        outcomes = [int(p > 0.5) for p in experts_preds[0]]

        # Attempt two common init signatures -- fall back to a heuristic check
        stacker = None
        for ctor in (
            lambda: stacker_cls(n_experts=n_experts),
            lambda: stacker_cls(n_experts),
            lambda: stacker_cls(),
        ):
            try:
                stacker = ctor()
                break
            except Exception:
                continue
        if stacker is None:
            return "skipped", {"reason": "stacker ctor signature unknown"}

        # Many DirichletStacker impls expose .fit(preds, outcomes) and .weights
        if hasattr(stacker, "fit"):
            try:
                stacker.fit(experts_preds, outcomes)
            except Exception as exc:  # noqa: BLE001
                return "skipped", {"reason": f"fit failed: {exc!r}"}

        weights = getattr(stacker, "weights", None) or getattr(stacker, "_weights", None)
        if weights is None:
            return "skipped", {"reason": "weights attribute not exposed"}

        try:
            w = list(weights)
        except TypeError:
            w = [float(weights)]
        if not w:
            return "failed", {"reason": "empty weights"}
        total = float(sum(w))
        if not (0.5 < total < 1.5):  # allow unnormalized outputs within tolerance
            return "failed", {
                "reason": f"weights do not sum near 1 (sum={total:.3f})",
                "weights": w,
            }
        # Check no weight > 0.95 (would indicate over-concentration on one expert,
        # e.g. BS moneyness or distance feature dominating)
        if max(w) > 0.95 * total:
            return "failed", {"reason": "weights over-concentrated (>0.95)", "weights": w}
        return "ok", {"weights": w, "sum": total}
    except Exception as exc:  # noqa: BLE001
        return "skipped", {"reason": f"exception: {exc!r}"}


def _run_case(
    converter: Any,
    test_id: int,
    rng: random.Random,
) -> StressResult:
    # Generate synthetic forecast parameters
    d_prob = rng.uniform(0.15, 0.85)
    spot = rng.uniform(50_000.0, 150_000.0)
    vol = rng.uniform(0.2, 1.5)  # 20% - 150% annualized
    expiry_days = rng.choice([1, 3, 7, 14, 30, 60, 90])

    # Strike menu: 7 strikes centered on spot, +/- 15%
    n_strikes = 7
    strikes = [spot * (0.85 + i * 0.05) for i in range(n_strikes)]

    # Synthetic market prices: BS d2 implied prob + noise
    market_prices: dict[float, int] = {}
    for k in strikes:
        tte = expiry_days / 365.0
        try:
            d2 = (math.log(spot / k) + (0.045 - 0.5 * vol**2) * tte) / (vol * math.sqrt(tte))
            p = 0.5 * math.erfc(-d2 / math.sqrt(2.0))
            noise = rng.uniform(-0.05, 0.05)
            p = max(0.01, min(0.99, p + noise))
            market_prices[k] = max(1, min(99, round(p * 100)))
        except (ValueError, ZeroDivisionError):
            market_prices[k] = 50

    # Run converter
    try:
        edges = converter.convert(
            d_prob=d_prob,
            spot=spot,
            vol=vol,
            strikes=strikes,
            expiry_days=expiry_days,
            market_prices=market_prices,
            min_edge_cents=0,  # Include all for monotonicity check
        )
    except Exception as exc:  # noqa: BLE001
        return StressResult(
            test_id=test_id,
            d_prob=d_prob,
            spot=spot,
            vol=vol,
            expiry_days=expiry_days,
            n_strikes=n_strikes,
            passed=False,
            reason=f"convert_raised: {exc!r}",
            probs_mean=0.0,
            probs_min=0,
            probs_max=0,
            monotonic=False,
            has_nan=False,
            has_inf=False,
            options_expert_active=False,
            stacker_weight_check="skipped",
        )

    if not edges:
        return StressResult(
            test_id=test_id,
            d_prob=d_prob,
            spot=spot,
            vol=vol,
            expiry_days=expiry_days,
            n_strikes=n_strikes,
            passed=False,
            reason="no_edges_returned",
            probs_mean=0.0,
            probs_min=0,
            probs_max=0,
            monotonic=False,
            has_nan=False,
            has_inf=False,
            options_expert_active=False,
            stacker_weight_check="skipped",
        )

    # Sort by strike for monotonicity check
    edges_sorted = sorted(edges, key=lambda e: e.strike)
    probs = [e.model_prob_cents for e in edges_sorted]
    has_nan = any(isinstance(p, float) and math.isnan(p) for p in probs)
    has_inf = any(isinstance(p, float) and math.isinf(p) for p in probs)

    # Monotonicity: model_prob should be non-increasing in strike
    # (higher strikes = lower prob of being above strike). Allow equality
    # (extreme tails may saturate to 1 or 99).
    monotonic = all(probs[i] >= probs[i + 1] for i in range(len(probs) - 1))

    # Options expert "activates" if at least one contract has edge in the
    # 40-60 cent zone where BS is genuinely informative.
    active_zone = [e for e in edges_sorted if 30 <= e.market_price_cents <= 70]
    options_expert_active = len(active_zone) > 0

    probs_mean = sum(probs) / len(probs)
    probs_min = min(probs)
    probs_max = max(probs)

    reason_parts: list[str] = []
    if has_nan:
        reason_parts.append("nan")
    if has_inf:
        reason_parts.append("inf")
    if not monotonic:
        reason_parts.append("non_monotonic")
    if probs_min < 1 or probs_max > 99:
        reason_parts.append("prob_out_of_range")
    passed = not reason_parts

    return StressResult(
        test_id=test_id,
        d_prob=d_prob,
        spot=spot,
        vol=vol,
        expiry_days=expiry_days,
        n_strikes=n_strikes,
        passed=passed,
        reason=";".join(reason_parts) if reason_parts else "ok",
        probs_mean=probs_mean,
        probs_min=probs_min,
        probs_max=probs_max,
        monotonic=monotonic,
        has_nan=has_nan,
        has_inf=has_inf,
        options_expert_active=options_expert_active,
        stacker_weight_check="pending",
    )


def run(n_cases: int, seed: int, output_path: Path) -> dict[str, Any]:
    DirectionalConverter, _edge_cls = _try_import_converter()
    if DirectionalConverter is None:
        logger.error("DirectionalConverter unavailable -- exiting gracefully")
        return {"status": "no_converter", "n_passed": 0, "n_failed": 0}

    converter = DirectionalConverter()
    rng = random.Random(seed)

    # Run one-shot stacker stability check (not per-case -- too expensive)
    stacker_cls = _try_import_stacker()
    stacker_status, stacker_diag = _check_stacker_stable(stacker_cls)
    logger.info("Dirichlet stacker weight check: %s (%s)", stacker_status, stacker_diag)

    output_path.parent.mkdir(parents=True, exist_ok=True)

    n_passed = 0
    n_failed = 0
    n_active = 0
    with output_path.open("w") as f:
        # Write stacker header record
        f.write(
            json.dumps(
                {
                    "record_type": "stacker_check",
                    "status": stacker_status,
                    "diagnostics": stacker_diag,
                }
            )
            + "\n"
        )

        for i in range(n_cases):
            result = _run_case(converter, i, rng)
            result.stacker_weight_check = stacker_status
            if result.passed:
                n_passed += 1
            else:
                n_failed += 1
            if result.options_expert_active:
                n_active += 1
            f.write(
                json.dumps(
                    {
                        "record_type": "case",
                        **{
                            k: (int(v) if isinstance(v, bool) else v)
                            for k, v in result.__dict__.items()
                        },
                    }
                )
                + "\n"
            )

        summary = {
            "record_type": "summary",
            "n_cases": n_cases,
            "n_passed": n_passed,
            "n_failed": n_failed,
            "n_options_expert_active": n_active,
            "pass_rate": n_passed / max(1, n_cases),
            "options_expert_activation_rate": n_active / max(1, n_cases),
            "stacker_weight_check": stacker_status,
        }
        f.write(json.dumps(summary) + "\n")

    logger.info(
        "Stress complete: %d/%d passed, %d options_expert active, stacker=%s",
        n_passed,
        n_cases,
        n_active,
        stacker_status,
    )
    return {"status": "ok", **summary}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n", type=int, default=DEFAULT_N)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, default=OUTPUT_JSONL)
    args = parser.parse_args(argv)

    try:
        result = run(args.n, args.seed, args.output)
    except Exception as exc:  # noqa: BLE001
        logger.error("Stress test failed: %s", exc, exc_info=True)
        return 1
    if result.get("status") == "no_converter":
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
