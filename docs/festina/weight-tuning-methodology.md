# Festina composite weight tuning — methodology

> ⚠ **Numbers below predate ADR-028 (2026-08-04):** Equities v7 is 0.0474 / IR 1.331 on the shared-calendar basis (IR ROSE, IC fell). The weight argument survives on IR but not on IC — re-derive before relying on it.

**Date:** 2026-04-18
**Status:** Proposal (not yet implemented)
**References:** ADR-002, `src/sibyl/trading/festina.py`

## Problem

`FestinaConfig.weights` currently holds hand-picked defaults:

```python
DEFAULT_WEIGHTS = {
    "equities_v7": 0.20, "accumulation": 0.20, "dark_pool": 0.15,
    "analyst": 0.13, "options_flow": 0.11, "fundamentals": 0.11, "insider": 0.10,
}
```

These were reweighted from Festina-Lente's six-source defaults (`accumulation 0.37 …`) to accommodate a seventh source. The code-review consultation flagged the `equities_v7 = accumulation = 0.20` tie: Equities v7 has *measured* IC=0.139 and IC IR=1.056 on a 252-day horizon; accumulation is an A/D-line-based flow proxy with no comparable measurement. Weighting them equally is defensible only if we believe institutional-flow signals *lead* factor-model signals — a thesis claim, not a measured fact.

This document proposes a concrete, auditable way to set these weights from realized performance rather than intuition.

## Principle

**Weights should be proportional to each source's realized information ratio against the same held-out target.** Until a source has accumulated ≥N_MIN observations, use a Bayesian prior (the current hand-picked default) and shrink toward the measured weight as evidence accumulates. Refit on a quarterly cadence and on-demand via `sibyl festina weights --autofit`.

This is Festina-Lente's own principle ("trust is earned with data — 200+ resolved recommendations before touching conviction weights") formalized into a measurement loop.

## Target definition

The target must be the same for all sources so weights are comparable. Pick **forward 90-day excess return vs. SPY, winsorized at the 1st/99th percentile**:

- 90 days matches Festina-Lente's weekly cadence × ~12 evaluation points per year.
- Excess-vs-SPY removes market beta so signals aren't rewarded for being long-biased during bulls.
- Winsorization keeps tail events (earnings beats, accounting fraud, delistings) from dominating the IC.

Define this in one place: `src/sibyl/trading/festina/target.py:compute_target(ticker, as_of, horizon_days=90)`.

## Per-source performance tracker

Sibyl has the foundations but not this specific tracker (see Session-2 scan). Build `FestinaSourcePerformanceTracker`:

```python
class FestinaSourcePerformanceTracker:
    """Rolling Rank IC + IC IR per Festina signal source.

    Consumes SettlementBus events. For each (source, observation_date) pair,
    pairs the source's magnitude with the realized target and accumulates
    per-source rolling statistics.
    """
    def on_settlement(self, event: SettlementEvent) -> None: ...
    def rolling_ic(self, source: str, window_weeks: int = 52) -> float: ...
    def rolling_ic_ir(self, source: str, window_weeks: int = 52) -> float: ...
    def n_observations(self, source: str) -> int: ...
```

Persistence: a `festina_source_stats` table, keyed by `(source, observed_at)`, carrying `rank_correlation`, `n_pairs`, `realized_target`.

## Weight computation

Given per-source measurements `{source: IC_IR}`:

```python
def autofit_weights(
    tracker: FestinaSourcePerformanceTracker,
    prior: dict[str, float] = DEFAULT_WEIGHTS,
    min_obs: int = 52,        # ~1 year of weekly observations
    shrinkage: float = 0.3,   # weight on prior when obs < min_obs
) -> dict[str, float]:
    posterior = {}
    for source in prior:
        n = tracker.n_observations(source)
        measured_ir = max(0.0, tracker.rolling_ic_ir(source))  # clip negative IRs to 0
        if n < min_obs:
            # Not enough data: bias toward prior.
            effective_shrinkage = shrinkage * (n / min_obs)
            posterior[source] = (1 - effective_shrinkage) * prior[source] + effective_shrinkage * measured_ir
        else:
            posterior[source] = measured_ir
    # Normalize to sum to 1.0.
    total = sum(posterior.values())
    return {s: w / total for s, w in posterior.items()}
```

The clip to 0 for negative IR is load-bearing: a source with persistently-wrong signal gets weight 0 rather than negative weight (which would flip the signal's sign — an implicit contrarian strategy that should be an explicit decision, not a weighting side-effect).

## Schedule + guardrails

- **Scheduled refit**: quarterly, via a systemd timer. Produces a new `FestinaConfig` candidate, writes to `festina_runs` with a before/after diff, emits a DECISIONS-log-worthy notification if any weight moves by >0.10.
- **Adoption gate**: no automatic adoption. A quarterly refit proposes; a human commits to `configs/festina.toml` (to be added). This matches Festina-Lente's "trust is earned with data" principle.
- **Drift alert**: if any source's IC IR drops by >1σ from its 52-week mean, log a warning and flag in the next briefing. Source degradation should surface before it corrupts the composite.

## What we'd actually expect to see

If the methodology is sound, after 1 year of weekly observations:

- **Equities v7** likely dominates at 0.25–0.40. IC IR=1.056 is strong for a cross-sectional equity signal.
- **Dark pool + insider** likely 0.10–0.20 each. Institutional flow signals have persistent but modest alpha.
- **Accumulation** likely 0.05–0.15. Yahoo price-volume A/D is a well-known signal; most of its alpha is subsumed by Equities v7's momentum features.
- **Analyst + fundamentals** likely 0.05–0.15 each. Widely-followed, so low marginal alpha.
- **Options flow** high variance — could be 0.05 or 0.25 depending on how much of it Equities v7 already captures.

If we see Equities v7 < 0.15 after a year, something is wrong (model degraded, or target definition flawed). That's a useful alarm.

## What this does NOT do

- **Does not tune `verdict_from_score` thresholds**. Those control portfolio turnover, not signal quality. Separate concern, separate tuning doc.
- **Does not tune per-source half-lives**. Each source adapter picks its own half-life based on signal physics (insider activity has weeks-long half-life; options flow has days). If we want to tune half-lives empirically, it's a separate study.
- **Does not handle source correlation**. Highly-correlated sources (e.g., analyst consensus + analyst revisions) would double-count. A correlation penalty (e.g., Marchenko-Pastur covariance denoising on the source matrix) is a later refinement.

## Session 3+ work items

1. Implement `FestinaSourcePerformanceTracker` subscribed to `SettlementBus`.
2. Add `festina_source_stats` migration.
3. Add `sibyl festina weights --autofit` subcommand.
4. Systemd timer for quarterly refit.
5. Add the first real source adapter (Equities v7) so the loop has data to consume.

Item 5 is the dependency; everything else is idle until a source is wired.

## Why not something simpler

"Just equal-weight everything" is tempting. Don't do it. Equal-weighting assumes all sources are equally informative, which is demonstrably false — Equities v7 has measured IC IR=1.056 and most other sources don't yet have *any* measured IC against the same target. Equal weights would *undersell* the one source we've validated.

"Just give Equities v7 weight 0.5 and split the rest" is also tempting. Better than equal-weight but still arbitrary — the 0.5 is a guess. The whole point of this methodology is to stop guessing.
