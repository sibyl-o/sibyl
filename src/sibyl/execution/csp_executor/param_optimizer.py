"""Bayesian promote-gate over strategy parameter configs (Move 4b).

Reads per-config realized outcomes (e.g. CSP per-trade P&L in cents) and asks the
only question that matters for a closed learning loop: does any *challenger*
config beat the *incumbent* with high enough probability, on enough trades, to
promote to shadow? Analytic Normal (CLT) posteriors over the mean outcome;
``P(challenger mean > incumbent mean)`` via the difference Normal. This is the
promote-DECISION half of a bandit — exactly the panel's "promote when
P(new > current) > ~0.85 + a sample floor". Online Thompson allocation (which
config to *try* next) is a separate concern, deferred: it needs a live config
bake-off feeding the ledger — the executor now tags every trade with its
(config_id, params_version) (``core.csp_config_id``), so the bake-off just needs
the executor scheduled under more than one config.

Data: the weekly executor (``scripts/run_csp_executor.py``) records sim opens
against REAL Public.com chains and settles them at expiry against real spot
(NoopBroker — zero live money), so ``csp_trades.jsonl`` accrues honest
closed-trade outcomes per config. (The old "Alpaca lacks OPRA → ledger empty"
blocker is retired.)

Money is integer cents. Promotion is to SHADOW only — live still needs operator
sign-off (ADR-005).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

DEFAULT_MIN_TRADES = 30
DEFAULT_PROB_THRESHOLD = 0.85


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


@dataclass(frozen=True)
class ConfigPosterior:
    """CLT posterior over a config's mean per-trade outcome."""

    config_id: str
    n: int
    mean: float
    std_err: float  # std / sqrt(n); inf when n < 2 (unknown spread)


def posterior(config_id: str, outcomes: Sequence[float]) -> ConfigPosterior:
    n = len(outcomes)
    if n == 0:
        return ConfigPosterior(config_id, 0, 0.0, math.inf)
    mean = sum(outcomes) / n
    if n < 2:
        return ConfigPosterior(config_id, n, mean, math.inf)
    var = sum((x - mean) ** 2 for x in outcomes) / (n - 1)
    return ConfigPosterior(config_id, n, mean, math.sqrt(var / n))


def prob_beats(a: ConfigPosterior, b: ConfigPosterior) -> float:
    """P(mean_a > mean_b) under independent Normal posteriors (difference Normal)."""
    se = math.hypot(a.std_err, b.std_err)
    if math.isinf(se) or se == 0.0:
        # No usable spread → fall back to a hard comparison of the means.
        if a.mean > b.mean:
            return 1.0
        return 0.5 if a.mean == b.mean else 0.0
    return _norm_cdf((a.mean - b.mean) / se)


@dataclass(frozen=True)
class Recommendation:
    incumbent: str
    best: str
    prob_best_beats_incumbent: float
    promote: bool  # best beats incumbent with P ≥ threshold AND both clear the sample floor
    reason: str


def recommend(
    outcomes_by_config: Mapping[str, Sequence[float]],
    *,
    incumbent: str,
    min_trades: int = DEFAULT_MIN_TRADES,
    prob_threshold: float = DEFAULT_PROB_THRESHOLD,
) -> Recommendation:
    """Recommend a config to promote to shadow (or hold the incumbent).

    Promotes the highest-mean challenger that (a) has ≥ ``min_trades`` trades,
    (b) beats the incumbent's mean, and (c) does so with ``P(improve) ≥
    prob_threshold`` — and only if the incumbent itself has ≥ ``min_trades`` (you
    can't dethrone an under-sampled incumbent). Otherwise holds.
    """
    posts = {cid: posterior(cid, list(o)) for cid, o in outcomes_by_config.items()}
    if incumbent not in posts:
        return Recommendation(
            incumbent, incumbent, 0.0, False, f"incumbent '{incumbent}' has no data"
        )
    inc = posts[incumbent]
    eligible = [p for cid, p in posts.items() if cid != incumbent and p.n >= min_trades]
    if not eligible:
        return Recommendation(
            incumbent, incumbent, 0.0, False, f"no challenger has ≥ {min_trades} trades"
        )
    best = max(eligible, key=lambda p: p.mean)
    prob = prob_beats(best, inc)
    promote = prob >= prob_threshold and inc.n >= min_trades and best.mean > inc.mean
    reason = (
        f"{best.config_id} mean={best.mean:.0f}c vs incumbent={inc.mean:.0f}c, "
        f"P(improve)={prob:.2f}, n={best.n}/{inc.n} → {'PROMOTE→shadow' if promote else 'hold'}"
    )
    return Recommendation(incumbent, best.config_id, prob, promote, reason)


def outcomes_from_trades(
    trades: Sequence[object],
    *,
    config_of: Callable[[object], str],
    value_of: Callable[[object], float],
    regime_of: Callable[[object], str] | None = None,
) -> dict[str, dict[str, list[float]]]:
    """Group trades into ``{regime: {config_id: [values]}}`` for the optimizer.

    With no ``regime_of`` everything lands under the ``"all"`` regime. ``config_of``
    extracts the param-config id a trade was opened under (requires the executor to
    tag opens with a config_id — a config-bake-off enhancement); ``value_of``
    extracts the per-trade outcome (e.g. realized_pnl_cents). Pure.
    """
    out: dict[str, dict[str, list[float]]] = {}
    for t in trades:
        regime = regime_of(t) if regime_of is not None else "all"
        cid = config_of(t)
        out.setdefault(regime, {}).setdefault(cid, []).append(value_of(t))
    return out


def recommend_by_regime(
    outcomes_by_regime: Mapping[str, Mapping[str, Sequence[float]]],
    *,
    incumbent: str,
    min_trades: int = DEFAULT_MIN_TRADES,
    prob_threshold: float = DEFAULT_PROB_THRESHOLD,
) -> dict[str, Recommendation]:
    """Run the promote-gate independently per regime bucket (the panel was emphatic
    that premium-seller edge is conditional — never pool across regimes)."""
    return {
        regime: recommend(
            by_config, incumbent=incumbent, min_trades=min_trades, prob_threshold=prob_threshold
        )
        for regime, by_config in outcomes_by_regime.items()
    }
