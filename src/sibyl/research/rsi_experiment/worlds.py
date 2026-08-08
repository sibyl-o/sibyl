"""The three synthetic worlds of the pipeline-null suite (A3-3 as amended).

Each world REWRITES the realized outcomes of a real event geometry; the
ladders, days, and strikes stay real so the gate faces production-shaped
data. World taxonomy (panel R2, OpenAI):

  incumbent-generated  the genuinely-null world for the GATE: settlement drawn
                       from the frozen incumbent's own PMF, under which the
                       incumbent is optimal by construction and every distinct
                       challenger has non-positive expected gain. The
                       false-promotion ≤ 4/200 rule applies HERE ONLY.
  shuffled-labels      the LEAKAGE stress test — shuffling preserves marginals,
                       so a marginal-hugging challenger can legitimately gain;
                       promotions here are REPORTED, never gated.
  truth-noise-market   diagnostics calibration.
"""

from __future__ import annotations

import hashlib
import random

import numpy as np

from sibyl.research.rsi_experiment.gate import EventBatch


def _seeded(name: str, seed: int) -> random.Random:
    digest = hashlib.blake2b(f"world:{name}:{seed}".encode(), digest_size=8).digest()
    return random.Random(int.from_bytes(digest, "big"))


def incumbent_generated(batch: EventBatch, *, seed: int) -> EventBatch:
    """Settlement ~ the incumbent's own PMF, per event, seeded."""
    rng = _seeded("incumbent", seed)
    realized = []
    for lad in batch.ladders:
        u, acc, pick = rng.random(), 0.0, len(lad) - 1
        for j, p in enumerate(lad):
            acc += float(p)
            if u <= acc:
                pick = j
                break
        realized.append(pick)
    return EventBatch(batch.ladders, realized, batch.days)


def shuffled_labels(batch: EventBatch, *, seed: int) -> EventBatch:
    """Permute realized indices ACROSS events with compatible ladder sizes —
    destroys event-conditional structure, preserves marginal frequencies."""
    rng = _seeded("shuffle", seed)
    by_size: dict[int, list[int]] = {}
    for i, lad in enumerate(batch.ladders):
        by_size.setdefault(len(lad), []).append(i)
    realized = list(batch.realized)
    for idxs in by_size.values():
        vals = [batch.realized[i] for i in idxs]
        rng.shuffle(vals)
        for i, v in zip(idxs, vals):
            realized[i] = v
    return EventBatch(batch.ladders, realized, batch.days)


def truth_noise_market(batch: EventBatch, *, seed: int, noise: float = 0.10) -> EventBatch:
    """Outcomes drawn from a noised sharpening of the incumbent — a world
    where the 'truth' is near the incumbent but not equal to it. Diagnostic
    calibration only; no gating rule attaches to it."""
    rng = _seeded("truthnoise", seed)
    realized = []
    for lad in batch.ladders:
        w = np.array(lad) ** (1.0 + noise * rng.gauss(0.0, 1.0))
        w = w / w.sum()
        u, acc, pick = rng.random(), 0.0, len(w) - 1
        for j, p in enumerate(w):
            acc += float(p)
            if u <= acc:
                pick = j
                break
        realized.append(pick)
    return EventBatch(batch.ladders, realized, batch.days)


WORLDS = {
    "incumbent_generated": incumbent_generated,
    "shuffled_labels": shuffled_labels,
    "truth_noise_market": truth_noise_market,
}

#: The one world whose promotions are FALSE by construction (gate-null).
GATE_NULL_WORLD = "incumbent_generated"
