"""Thompson-weighted lot allocation across tournament variants (SSL #3).

The legacy tournament runs N variants on equal capital. This module
turns the nightly leaderboard into a *posterior over Sharpe* for each
variant and produces an allocation-weight file that downstream traders
can read to scale lot sizes — so winners get more lots, losers get
fewer, and dead variants still get a small exploration budget.

Producer side
-------------
``scripts/tournament_rank.py`` calls :func:`update_allocation_weights`
after writing the leaderboard. The file
``data/tournament/allocation_weights.json`` looks like::

    {
      "ts": "2026-04-26T22:00:00Z",
      "weights": {
        "v7-baseline": 0.18,
        "v7-mom12-no-decay": 0.42,
        ...
      },
      "n_variants": 5,
      "samples": 4096,
      "min_weight": 0.05
    }

Consumer side
-------------
``LiveTrader`` (or any per-variant process) calls
:func:`lot_multiplier_for` with its variant name. The returned float
is the multiplier on the unit lot:

* Average (uniform) variant gets ≈1.0×
* Top variant gets ~``ceil_mult`` (capped — see ``DEFAULT_CEIL_MULT``)
* Stale variant gets ~``floor_mult``
* Unknown variant or missing file → 1.0× (degrades to uniform)

Math
----
We model each variant's true Sharpe as ``Normal(mean=sharpe_30d,
std=1/sqrt(max(n_filled, 1)))`` — a cheap stand-in for a real Bayesian
posterior. Drawing ``samples`` joint samples and counting how often
each variant had the highest draw gives a Thompson-style "probability
of being best", which is then used as the weight. A floor (default
5%) is applied so a temporarily-bad variant still trades enough to
generate signal, and weights are renormalized.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

DEFAULT_ALLOCATION_PATH = Path("data/tournament/allocation_weights.json")

# Thompson sampler defaults. 4096 samples is plenty for 5–10 variants
# (Monte Carlo error on the win-probability is < 1pp).
DEFAULT_SAMPLES = 4096
# Floor: every active variant gets at least 5% of the budget so we keep
# exploring instead of starving a variant that had a bad week.
DEFAULT_MIN_WEIGHT = 0.05
# Multiplier caps applied on top of weight × n_variants — keeps a single
# bad week from 4× sizing the leader, and a single great week from 0.05×
# sizing the laggard.
DEFAULT_CEIL_MULT = 2.5
DEFAULT_FLOOR_MULT = 0.25


@dataclass
class _RankRow:
    name: str
    sharpe_30d: float
    n_filled: int


# ─── Thompson math ──────────────────────────────────────────────────────


def _coerce_rows(ranking: list[dict[str, Any]]) -> list[_RankRow]:
    rows: list[_RankRow] = []
    for r in ranking:
        name = r.get("name") or ""
        if not name:
            continue
        rows.append(
            _RankRow(
                name=str(name),
                sharpe_30d=float(r.get("sharpe_30d") or 0.0),
                n_filled=int(r.get("n_filled") or 0),
            )
        )
    return rows


def compute_thompson_weights(
    ranking: list[dict[str, Any]],
    *,
    samples: int = DEFAULT_SAMPLES,
    min_weight: float = DEFAULT_MIN_WEIGHT,
    seed: int | None = None,
) -> dict[str, float]:
    """Sharpe → P(best) → floored, normalized weight per variant.

    Args:
        ranking: leaderboard rows (need ``name``, ``sharpe_30d``,
            ``n_filled``). Extras are ignored — keeps this loosely
            coupled to the leaderboard schema.
        samples: Monte-Carlo draws; default 4096.
        min_weight: floor applied per-variant after counting wins; the
            remaining mass is distributed proportional to the raw P(best).
        seed: RNG seed (testing).

    Returns:
        ``{name: weight}`` summing to 1.0. Empty dict if no rows.
    """
    rows = _coerce_rows(ranking)
    if not rows:
        return {}
    if len(rows) == 1:
        return {rows[0].name: 1.0}

    n = len(rows)
    rng = np.random.default_rng(seed)

    means = np.array([r.sharpe_30d for r in rows], dtype=float)
    # n_filled is a noisy proxy for sample size of the Sharpe — use
    # 1/sqrt(max(n,1)) so brand-new variants get a wide posterior.
    stds = np.array(
        [1.0 / np.sqrt(max(r.n_filled, 1)) for r in rows],
        dtype=float,
    )

    # Draw shape (samples, n) and count per-row wins.
    draws = rng.normal(loc=means, scale=stds, size=(samples, n))
    winners = np.argmax(draws, axis=1)
    raw_counts = np.bincount(winners, minlength=n).astype(float)
    raw_probs = raw_counts / float(samples)

    # Apply the floor: each variant gets at least min_weight; the rest
    # is distributed proportional to the raw probability.
    if min_weight <= 0:
        weights_arr = raw_probs
    else:
        floor_total = min_weight * n
        if floor_total >= 1.0:
            # Floor dominates: pure uniform.
            weights_arr = np.full(n, 1.0 / n)
        else:
            remaining = 1.0 - floor_total
            if raw_probs.sum() > 0:
                proportional = raw_probs / raw_probs.sum() * remaining
            else:
                proportional = np.full(n, remaining / n)
            weights_arr = min_weight + proportional

    # Renormalize defensively (rounding from float math).
    s = weights_arr.sum()
    if s > 0:
        weights_arr = weights_arr / s
    else:
        weights_arr = np.full(n, 1.0 / n)

    return {row.name: float(w) for row, w in zip(rows, weights_arr, strict=True)}


# ─── Persistence ────────────────────────────────────────────────────────


def write_allocation_weights(
    weights: dict[str, float],
    *,
    path: Path | str = DEFAULT_ALLOCATION_PATH,
    samples: int = DEFAULT_SAMPLES,
    min_weight: float = DEFAULT_MIN_WEIGHT,
    ts: str | None = None,
) -> Path:
    """Atomically write the allocation snapshot.

    Idempotent on identical input — the file is overwritten on every
    rank cycle. History is implicit in ``leaderboard.jsonl`` next door.
    """
    path = Path(path)
    payload = {
        "ts": ts or datetime.now(UTC).isoformat(),
        "n_variants": len(weights),
        "samples": int(samples),
        "min_weight": float(min_weight),
        "weights": dict(weights),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
    os.replace(tmp, path)
    return path


def load_allocation_weights(
    path: Path | str = DEFAULT_ALLOCATION_PATH,
) -> dict[str, float]:
    """Load the variant → weight map. Returns ``{}`` if absent / invalid."""
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    weights = data.get("weights") if isinstance(data, dict) else None
    if not isinstance(weights, dict):
        return {}
    out: dict[str, float] = {}
    for name, w in weights.items():
        try:
            out[str(name)] = float(w)
        except (TypeError, ValueError):
            continue
    return out


def update_allocation_weights(
    ranking: list[dict[str, Any]],
    *,
    path: Path | str = DEFAULT_ALLOCATION_PATH,
    samples: int = DEFAULT_SAMPLES,
    min_weight: float = DEFAULT_MIN_WEIGHT,
    seed: int | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    """Compute weights from ranking + persist. Returns the on-disk payload.

    Best-effort — a write failure is logged but never raised, so the
    ranker cron stays green even if the data dir is read-only.
    """
    weights = compute_thompson_weights(ranking, samples=samples, min_weight=min_weight, seed=seed)
    if not weights:
        logger.info("update_allocation_weights: empty ranking, skipping write")
        return {"weights": {}, "n_variants": 0}
    try:
        write_allocation_weights(
            weights,
            path=path,
            samples=samples,
            min_weight=min_weight,
            ts=ts,
        )
    except Exception:  # noqa: BLE001
        logger.exception("failed to write allocation weights to %s", path)
    return {
        "ts": ts,
        "n_variants": len(weights),
        "samples": samples,
        "min_weight": min_weight,
        "weights": weights,
    }


# ─── Consumer-side helper ───────────────────────────────────────────────


def lot_multiplier_for(
    variant_name: str,
    *,
    path: Path | str = DEFAULT_ALLOCATION_PATH,
    floor_mult: float = DEFAULT_FLOOR_MULT,
    ceil_mult: float = DEFAULT_CEIL_MULT,
) -> float:
    """How many "uniform lots" should this variant trade today?

    Returns ``weight * n_variants`` clamped to ``[floor_mult, ceil_mult]``.
    Degrades to ``1.0`` (the legacy uniform behavior) when:

      * the allocation file is missing
      * the variant isn't listed in the file
      * the file is corrupted

    so a stale or absent allocation never silently zeros out a trader.
    """
    weights = load_allocation_weights(path)
    if not weights or variant_name not in weights:
        return 1.0
    n = len(weights)
    if n == 0:
        return 1.0
    raw = weights[variant_name] * n
    return max(floor_mult, min(ceil_mult, raw))


__all__ = [
    "DEFAULT_ALLOCATION_PATH",
    "DEFAULT_CEIL_MULT",
    "DEFAULT_FLOOR_MULT",
    "DEFAULT_MIN_WEIGHT",
    "DEFAULT_SAMPLES",
    "compute_thompson_weights",
    "load_allocation_weights",
    "lot_multiplier_for",
    "update_allocation_weights",
    "write_allocation_weights",
]
