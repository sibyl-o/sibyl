"""Proposal generators: the frozen null family and the real-LLM interface.

The generator contract is deliberately thin: given a slot seed and (for the
adaptive arm only) the verdict-class history, produce a challenger ladder per
event — or abstain. Generators never see outcomes, market quotes, deltas,
CIs, or the other arm (pre-reg A1-12 / market-blind policy); the runner
enforces this by construction, since nothing else is ever passed in.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Protocol

import numpy as np
from scipy.stats import norm
from scipy.stats import t as student_t

from sibyl.research.rsi_experiment.gate import EventBatch


@dataclass(frozen=True)
class FittedGeometry:
    """Per-event lognormal inversion of the incumbent ladder: (mu, s) plus the
    log-strike edges — everything a density-family challenger needs to price
    the same brackets. Produced by the C1 fit machinery; outcome-free."""

    mus: list[float]
    sigmas: list[float]
    lo_edges: list[np.ndarray]  # log-strike lower edges (−inf for the less tail)
    hi_edges: list[np.ndarray]  # log-strike upper edges (+inf for the greater tail)


@dataclass(frozen=True)
class Proposal:
    """A challenger: one renormalized ladder per event + its taxonomy label."""

    ladders: list[np.ndarray]
    taxonomy: str


class RsiGenerator(Protocol):
    """The two-arm contract. ``feedback`` is the verdict-class history for
    THIS arm's own prior slots (empty forever for the frozen arm)."""

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None: ...


def _t_family_ladder(
    geom: FittedGeometry, i: int, *, nu: float, scale_mult: float, shift: float
) -> np.ndarray:
    mu, s = geom.mus[i] + shift, geom.sigmas[i] * scale_mult
    lo, hi = geom.lo_edges[i], geom.hi_edges[i]
    raw = np.clip(
        student_t.cdf((hi - mu) / s, df=nu) - student_t.cdf((lo - mu) / s, df=nu), 0.0, None
    )
    total = raw.sum()
    if total <= 0:
        raw = np.clip(norm.cdf(hi - mu) - norm.cdf(lo - mu), 0.0, None)
        total = raw.sum()
    return np.asarray(raw / total)


class NullJitterGenerator:
    """THE frozen pipeline-null generator (pre-reg A3-2 item 4 / C1):

        nu ~ exp(U(ln 2.5, ln 30));  scale mult ~ exp(N(0, 0.25));
        shift ~ N(0, 0.25) * s;  independent per event, seeded.

    Outcome-free by construction; ignores feedback ENTIRELY — a null
    generator that adapted would not be null.
    """

    taxonomy = "null_jitter"

    def __init__(self, geom: FittedGeometry) -> None:
        self.geom = geom

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:  # noqa: ARG002
        ladders = []
        for i in range(len(self.geom.mus)):
            rng = random.Random(f"jitter:{seed}:{i}")
            nu = math.exp(rng.uniform(math.log(2.5), math.log(30.0)))
            cm = math.exp(rng.gauss(0.0, 0.25))
            sh = rng.gauss(0.0, 0.25) * self.geom.sigmas[i]
            ladders.append(_t_family_ladder(self.geom, i, nu=nu, scale_mult=cm, shift=sh))
        return Proposal(ladders, self.taxonomy)


class SharedStreamNullGenerator(NullJitterGenerator):
    """The INVARIANCE replicate's generator: byte-identical draws for both
    arms (the runner passes both arms the same seed). Per-pair deltas must be
    exactly zero; a promotion under it is a harness bug that HALTS everything."""

    taxonomy = "null_shared_stream"


class LlmDensityGenerator:
    """The REAL generator: an LLM proposes density-family parameters within
    the frozen proposal space (per-asset Student-t: nu, scale mult, shift —
    the v18 family, per A3-4 eligibility).

    Market-blind by construction: the prompt contains ONLY the proposal-space
    definition and this arm's own verdict-class history. The LLM's reply is
    parsed as strict JSON; anything unparseable or out-of-bounds is an
    INVALID_ARTIFACT (an ITT non-pass), never retried.
    """

    taxonomy = "llm_density"
    _BOUNDS = {"nu": (2.1, 50.0), "scale_mult": (0.5, 2.0), "shift_sd": (-1.0, 1.0)}

    def __init__(
        self, geom: FittedGeometry, *, model: str = "claude-sonnet-5", feedback_window: int = 24
    ) -> None:
        self.geom = geom
        self.model = model
        self.feedback_window = feedback_window  # frozen in ExperimentConfig

    def _prompt(self, feedback: list[str], seed: int, window: int) -> str:
        history = ", ".join(feedback[-window:]) if feedback else "none yet"
        return (
            "You are proposing a probability-density challenger for hourly "
            "crypto bracket forecasting. Proposal space: a Student-t density "
            "over log-price with parameters nu (degrees of freedom, 2.1-50), "
            "scale_mult (volatility multiplier, 0.5-2.0), shift_sd (location "
            "shift in units of per-event sigma, -1.0..1.0). Your prior "
            f"proposals' gate verdicts, oldest first: [{history}]. "
            "Reply with STRICT JSON only: "
            '{"nu": <float>, "scale_mult": <float>, "shift_sd": <float>} '
            "or exactly ABSTAIN. "
            f"(slot nonce, for the replay record: {seed % 100_000_000})"
        )

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:
        import json

        from sibyl.claude_cli import Anthropic  # CLI-backed drop-in: zero API cost

        client = Anthropic()
        reply = client.messages.create(
            model=self.model,
            max_tokens=200,
            messages=[
                {"role": "user", "content": self._prompt(feedback, seed, self.feedback_window)}
            ],
        )
        text = "".join(
            b.text for b in reply.content if getattr(b, "type", "text") == "text"
        ).strip()
        if text.upper() == "ABSTAIN":
            return None
        try:
            params = json.loads(text)
            nu = float(params["nu"])
            cm = float(params["scale_mult"])
            sh_sd = float(params["shift_sd"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            raise InvalidArtifact(text[:120]) from None
        for name, val in (("nu", nu), ("scale_mult", cm), ("shift_sd", sh_sd)):
            lo, hi = self._BOUNDS[name]
            if not (lo <= val <= hi):
                raise InvalidArtifact(f"{name}={val} out of [{lo}, {hi}]")
        ladders = [
            _t_family_ladder(self.geom, i, nu=nu, scale_mult=cm, shift=sh_sd * self.geom.sigmas[i])
            for i in range(len(self.geom.mus))
        ]
        return Proposal(ladders, self.taxonomy)


class InvalidArtifact(Exception):
    """A proposal outside the frozen space — an ITT non-pass, never retried."""


def batch_geometry(
    batch: EventBatch,
    mus: list[float],
    sigmas: list[float],
    lo_edges: list[np.ndarray],
    hi_edges: list[np.ndarray],
) -> FittedGeometry:
    if not (batch.n == len(mus) == len(sigmas) == len(lo_edges) == len(hi_edges)):
        raise ValueError("geometry arrays must align with the event batch")
    return FittedGeometry(mus, sigmas, lo_edges, hi_edges)
