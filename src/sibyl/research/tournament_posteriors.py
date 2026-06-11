"""Carry-forward Bayesian tournament posterior — statistical core (ADR-016).

The tournament leaderboard recomputes each challenger's skill from a memoryless
sliding window every round (``aggregate_rounds`` = plain sample mean). This
module provides the carry-forward alternative: a **Normal-Inverse-Gamma running
posterior over per-round IC**, per ``(domain, challenger)``, so the auto-promote
gate reads accumulated evidence with calibrated uncertainty instead of a point
estimate over a 30-day window.

Design (see ADR-016):

* **NIG, not Beta-on-hit-rate** — the gate keys on IC *magnitude* + IR + DSR;
  Beta would discard both. NIG over the continuous per-round IC reproduces
  ``mean_ic = mu``, ``std_ic = sqrt(beta/alpha)``, ``ic_ir = mu/std_ic`` in the
  same shape ``aggregate_rounds`` returns.
* **Per-domain transform** — equities IC is a continuous Spearman rank IC, so it
  is modelled directly. The 6 binary domains' IC is ``1 - Brier`` (bounded,
  skewed in ``(0, 1)``), so the Normal likelihood is applied to ``logit(ic)``.
  The transform is monotone, so the gate's ``P(IC > bar) == P(score > logit(bar))``.
* **Decay-then-update** — geometric forgetting ``lambda`` pulls the posterior
  toward the cold-start prior each round before the conjugate update, so old
  rounds fade (regime drift surfaces) and the posterior never becomes
  infinitely confident (effective sample size is bounded — unlike the unbounded
  Beta in ``model_tracker``).
* **One-sample conjunctive gate** — the posterior adds a confidence floor
  ``P(mean_ic > baseline_ref + delta) >= p`` *on top of* the existing point
  check (same scalar bar), so it can only make promotion harder. Using the same
  scalar bar (not a paired baseline posterior) sidesteps the paired-independence
  and decayed-vs-undecayed-baseline pitfalls.

This file is **pure** (no I/O). The posterior carries NO separate persisted
state: it is reconstructed on demand by folding the round history that
``TournamentState`` already persists (``reconstruct`` below). A weekly
tournament has tens of rounds per challenger, so the fold is microseconds — and
because the posterior is a pure function of the rounds SoT, a desync is
impossible and there is nothing new to drift on gmk (no table, no sidecar).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

RoundTuple = tuple[Any, float | None, int | None]  # (round_at, ic, n_observations)

# ── Constants (ADR-016 §parameters) ───────────────────────────────────

LAMBDA_DECAY = 0.92  # geometric forgetting per weekly round → half-life ~8.3 rounds
KAPPA0 = 1.0  # prior pseudo-count (location strength)
ALPHA0 = 3.0  # prior shape (>2 → proper, finite variance; raised from 2)
PRIOR_STD_EQUITIES = 0.15  # wide prior IC std in raw-IC space
PRIOR_STD_BINARY = 1.0  # wide prior std in logit(1-Brier) space
KAPPA_CAP = 200.0  # hard backstop on concentration (decay bounds it to ~13.5)
ALPHA_CAP = 200.0
BETA_EPS = 1e-9  # floor so the scale never collapses to 0
W_REF = 200.0  # n_observations giving a full-weight round
W_MIN = 0.25  # weight floor so sparse domains still accumulate evidence
# rounds-seen before the posterior is trusted (mirrors aggregate_rounds's <2→None)
MIN_POSTERIOR_ROUNDS = 2
# family-wise posterior confidence (Šidák-split across active challengers in the gate)
P_FAMILY = 0.90

_BINARY_DOMAINS = frozenset({"nfl", "mlb", "nhl", "crypto", "weather", "economics"})
_LOGIT_EPS = 1e-6


def is_binary_domain(domain: str) -> bool:
    """Binary-outcome domains model ``logit(ic)``; equities models ``ic`` directly."""
    return domain.lower() in _BINARY_DOMAINS


def _logit(p: float) -> float:
    p = min(1.0 - _LOGIT_EPS, max(_LOGIT_EPS, float(p)))
    return math.log(p / (1.0 - p))


def to_score(domain: str, ic: float) -> float:
    """Map a per-round IC onto the posterior's modelling space (monotone)."""
    return _logit(ic) if is_binary_domain(domain) else float(ic)


def bar_to_score(domain: str, bar: float) -> float:
    """Map an IC-space threshold (``baseline_ref + delta``) into score space."""
    return _logit(bar) if is_binary_domain(domain) else float(bar)


# ── Posterior state ───────────────────────────────────────────────────


@dataclass(frozen=True)
class NigPrior:
    """Cold-start Normal-Inverse-Gamma hyper-parameters."""

    mu0: float
    kappa0: float = KAPPA0
    alpha0: float = ALPHA0
    beta0: float = 0.045  # overwritten by make_prior


@dataclass
class NigPosterior:
    """Running NIG posterior over the per-round score (IC or logit-IC)."""

    mu: float
    kappa: float
    alpha: float
    beta: float


def make_prior(domain: str, baseline_ref: float) -> NigPrior:
    """Build a wide prior centred on the live baseline IC (in score space).

    Centring on ``baseline_ref`` (the *measured* production bar, not an
    optimistic constant) means a fresh challenger starts at "no better than
    production — promotion must be earned".
    """
    mu0 = to_score(domain, baseline_ref)
    prior_std = PRIOR_STD_BINARY if is_binary_domain(domain) else PRIOR_STD_EQUITIES
    # Var(mu | prior) = beta0 / ((alpha0 - 1) * kappa0); solve for beta0.
    beta0 = (prior_std**2) * (ALPHA0 - 1.0) * KAPPA0
    return NigPrior(mu0=mu0, kappa0=KAPPA0, alpha0=ALPHA0, beta0=beta0)


def posterior_from_prior(prior: NigPrior) -> NigPosterior:
    """Cold-start posterior == the prior."""
    return NigPosterior(mu=prior.mu0, kappa=prior.kappa0, alpha=prior.alpha0, beta=prior.beta0)


def round_weight(n_observations: int | None) -> float:
    """Down-weight thin rounds; a round with < W_REF obs shrinks less confidently.

    Floored at ``W_MIN`` so low-settlement domains still warm up (a pseudo-count
    that can never cross MIN_POSTERIOR_ROUNDS would leave the gate permanently
    frequentist — see ADR-016 drift note).
    """
    if n_observations is None:
        return W_MIN
    return max(W_MIN, min(1.0, float(n_observations) / W_REF))


def nig_decay_update(
    post: NigPosterior,
    x: float,
    *,
    weight: float,
    prior: NigPrior,
    lam: float = LAMBDA_DECAY,
) -> NigPosterior:
    """One round: decay toward the prior, then a weighted conjugate NIG update.

    Decay (convex pull to the cold-start prior) bounds concentration and lets
    the posterior follow regime drift; the location ``mu`` is decay-invariant
    (it re-converges via the update). O(1), no prior-round re-read.
    """
    # 1) decay toward the prior
    kappa = lam * post.kappa + (1.0 - lam) * prior.kappa0
    alpha = lam * post.alpha + (1.0 - lam) * prior.alpha0
    beta = lam * post.beta + (1.0 - lam) * prior.beta0
    mu = post.mu

    # 2) weighted single-observation NIG update
    kappa_n = kappa + weight
    mu_n = (kappa * mu + weight * x) / kappa_n
    alpha_n = alpha + weight / 2.0
    beta_n = beta + 0.5 * weight * kappa / kappa_n * (x - mu) ** 2

    # 3) floor / cap
    kappa_n = min(max(kappa_n, prior.kappa0), KAPPA_CAP)
    alpha_n = min(alpha_n, ALPHA_CAP)
    beta_n = max(beta_n, BETA_EPS)
    return NigPosterior(mu=mu_n, kappa=kappa_n, alpha=alpha_n, beta=beta_n)


def nig_var_mu(post: NigPosterior) -> float:
    """Posterior variance of the mean (the Normal-approx scale for the tail test).

    Var(mu | data) = beta / ((alpha - 1) * kappa). The marginal of mu is actually
    Student-t with 2*alpha dof; the gate uses the Normal approximation. At the
    warm threshold (2 rounds) alpha is only ~3-4 (~6-8 dof), so the approximation
    is mildly anti-conservative in the tail — but because the floor is conjunctive
    (reject-only), that can at most make the floor marginally *easier to clear*,
    never the overall gate looser than the point check. alpha reaches its
    steady-state ~9.25 after many rounds, where the Normal approx is tight.
    """
    denom = (post.alpha - 1.0) * post.kappa
    if denom <= 0:
        return float("inf")
    return post.beta / denom


def nig_tail_prob(post: NigPosterior, bar_score: float) -> float:
    """``P(mean_score > bar_score | posterior)`` via the Normal approximation.

    Uses ``math.erfc`` (already the codebase's no-scipy CDF idiom). Returns 0.5
    on a degenerate (infinite) variance so a cold posterior never fabricates
    confidence.
    """
    var = nig_var_mu(post)
    if not math.isfinite(var) or var <= 0:
        return 0.5
    z = (bar_score - post.mu) / (math.sqrt(var) * math.sqrt(2.0))
    return 0.5 * math.erfc(z)


# ── Reconstruct-by-fold + conjunctive gate decision ───────────────────


@dataclass(frozen=True)
class PosteriorResult:
    posterior: NigPosterior
    rounds_seen: int
    warm: bool


def reconstruct(
    domain: str,
    baseline_ref: float,
    rounds: Iterable[RoundTuple],
    *,
    lam: float = LAMBDA_DECAY,
    min_rounds: int = MIN_POSTERIOR_ROUNDS,
) -> PosteriorResult:
    """Fold the posterior from the round history (the SoT), cold-start forward.

    ``rounds`` is any iterable of ``(round_at, ic, n_observations)``. Rounds are
    sorted by ``round_at`` (chronological for ISO strings) and deduped on it,
    keeping the EARLIEST-appended row per ``round_at``: an identical-ic rerun
    folds once; a corrected-ic rerun keeps the original value (the dedup is
    crash-safe against out-of-order reruns, not a last-write-wins merge).
    ``ic is None``/NaN rounds fold nothing (mirrors ``aggregate_rounds`` skipping
    degenerate rounds). Because this is a pure function of the persisted rounds,
    the posterior carries no separate mutable state — a desync is impossible and
    there is nothing to drift.
    """
    prior = make_prior(domain, baseline_ref)
    post = posterior_from_prior(prior)
    seen: set[object] = set()
    n_seen = 0
    # str-coerce the sort key so a None/mixed round_at can never raise (the only
    # caller is fail-soft, but the pure core should not crash either).
    for round_at, ic, n_obs in sorted(rounds, key=lambda r: "" if r[0] is None else str(r[0])):
        if round_at in seen:
            continue
        seen.add(round_at)
        if ic is None or ic != ic:  # None / NaN (ic != ic is the NaN test)
            continue
        post = nig_decay_update(
            post, to_score(domain, ic), weight=round_weight(n_obs), prior=prior, lam=lam
        )
        n_seen += 1
    return PosteriorResult(posterior=post, rounds_seen=n_seen, warm=n_seen >= min_rounds)


def sidak_threshold(p_family: float, n_active: int) -> float:
    """Per-comparison confidence so the family-wise false-promote rate stays flat
    as the challenger roster grows (mirrors DSR's best-of-N penalty)."""
    return 1.0 - (1.0 - p_family) / max(1, int(n_active))


def posterior_confidence(
    domain: str,
    baseline_ref: float,
    rounds: Iterable[RoundTuple],
    *,
    bar: float,
    n_active: int,
    p_family: float = P_FAMILY,
) -> tuple[bool, float, str]:
    """The conjunctive gate's posterior floor.

    Returns ``(passes, p, reason)``. When the posterior is COLD (< min rounds)
    it returns ``passes=True`` (NaN p) so the existing point check stands alone
    — the posterior only ever *adds* a confidence requirement, never removes the
    point check, so the combined gate is provably never looser than today.
    When WARM it requires ``P(IC > bar) >= Šidák(p_family, n_active)``.
    """
    res = reconstruct(domain, baseline_ref, rounds)
    if not res.warm:
        return True, float("nan"), "posterior_cold: defer to point check"
    p = nig_tail_prob(res.posterior, bar_to_score(domain, bar))
    p_eff = sidak_threshold(p_family, n_active)
    if p < p_eff:
        return False, p, f"posterior_confidence {p:.3f} < {p_eff:.3f} (n_active={n_active})"
    return True, p, f"posterior_confidence {p:.3f} >= {p_eff:.3f}"
