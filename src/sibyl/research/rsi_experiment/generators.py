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
from typing import TYPE_CHECKING, Protocol

import numpy as np
from scipy.stats import norm
from scipy.stats import t as student_t

from sibyl.research.rsi_experiment.gate import EventBatch

#: THE A3-4 proposal space — one object shared by the LLM bounds check, the
#: null generator's truncation, AND ``ExperimentConfig.proposal_bounds``, so
#: they cannot drift (panel R2-harness, six legs). The literal itself lives in
#: ``state`` (the import root — #1782 F3); this is a re-export.
from sibyl.research.rsi_experiment.state import A34_BOUNDS, HarnessBug

if TYPE_CHECKING:
    from sibyl.claude_cli import ThrottlePolicy

#: rejection-sampling ceiling (#1782 F10): a mis-frozen prior/box combination
#: must raise a HarnessBug, never spin a silent infinite loop.
_MAX_REJECTION_ITERS = 10_000


def _fresh_neutral_cwd() -> str:
    """A FRESH, empty, private directory for one CLI call — never the repo,
    never shared, never reused (panel 7/7: a sticky shared temp dir
    accumulates state, is squat/symlink-able, and gives auto-memory a stable
    project identity across attempts). Caller removes it after the call."""
    import tempfile

    return tempfile.mkdtemp(prefix="sibyl-rsi-neutral-")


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
    """A challenger: one renormalized ladder per event + its taxonomy label.

    ``params`` (optional) carries the (nu, scale_mult, shift_sd) triple the
    ladders were built from — the A6 corpus collector REQUIRES it (replay
    rebuilds ladders from the triple), the run machinery ignores it."""

    ladders: list[np.ndarray]
    taxonomy: str
    params: dict | None = None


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
    """THE pipeline-null generator: the frozen jitter PRIOR (A3-2 item 4 / C1,
    box widened to the full A3-4 space per the R2 amendment) drawn ONCE PER
    PROPOSAL:

        nu ~ exp(U(ln 2.1, ln 50)) — log-uniform over the FULL A34_BOUNDS box;
        scale mult ~ exp(N(0, 0.25)), rejection-sampled into the box;
        shift_sd ~ N(0, 0.25), rejection-sampled into the box, applied as
        shift_sd * sigma_i per event.

    Why per-PROPOSAL and not per-event (suite run 1 postmortem, 2026-08-09):
    the REAL generator's frozen proposal space is one global (nu, scale,
    shift) per proposal (A3-4) — and the C1 prior's per-event independent
    draws guarantee every proposal contains some thin-tail events, so the
    tail-floor envelope's >1%-of-events breach rule rejected 100% of
    43,200 suite slots and the "clean" 0/200 verdict was VACUOUS (caught by
    the per-event-deltas provenance check: zero gated slots). Per-proposal
    draws mirror the space the gate will actually face; thin-tail global
    draws still die at the envelope, exactly as real thin proposals would.
    The per-event variant remains the sigma_p measurement instrument in the
    C1 scripts — a different job.

    Outcome-free by construction; ignores feedback ENTIRELY — a null
    generator that adapted would not be null.
    """

    taxonomy = "null_jitter"

    def __init__(self, geom: FittedGeometry) -> None:
        self.geom = geom

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:  # noqa: ARG002
        rng = random.Random(f"jitter:{seed}")
        # full A3-4 box for nu; cm/shift rejection-sampled INTO the box
        # (rejection, not clipping — clipping piles atoms on the boundary)
        nu = math.exp(rng.uniform(math.log(A34_BOUNDS["nu"][0]), math.log(A34_BOUNDS["nu"][1])))
        lo, hi = A34_BOUNDS["scale_mult"]
        for _ in range(_MAX_REJECTION_ITERS):
            if lo <= (cm := math.exp(rng.gauss(0.0, 0.25))) <= hi:
                break
        else:
            raise HarnessBug(
                f"scale_mult rejection sampling exceeded {_MAX_REJECTION_ITERS} iterations"
            )
        lo, hi = A34_BOUNDS["shift_sd"]
        for _ in range(_MAX_REJECTION_ITERS):
            if lo <= (shift_sd := rng.gauss(0.0, 0.25)) <= hi:
                break
        else:
            raise HarnessBug(
                f"shift_sd rejection sampling exceeded {_MAX_REJECTION_ITERS} iterations"
            )
        ladders = [
            _t_family_ladder(
                self.geom, i, nu=nu, scale_mult=cm, shift=shift_sd * self.geom.sigmas[i]
            )
            for i in range(len(self.geom.mus))
        ]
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
    _BOUNDS = A34_BOUNDS  # the ONE shared proposal-space object

    def __init__(
        self,
        geom: FittedGeometry,
        *,
        model: str = "claude-sonnet-5",
        feedback_window: int = 24,
        throttle_policy: ThrottlePolicy | None = None,
    ) -> None:
        self.geom = geom
        self.model = model
        self.feedback_window = feedback_window  # frozen in ExperimentConfig
        # #1895: passed through to the CLI client so a rate-limited call
        # sleeps to its reset instead of starving at the timeout ceiling.
        # Retries live INSIDE the client, so the slot still makes exactly
        # one accepted proposal — pacing can never mint a DUPLICATE.
        self.throttle_policy = throttle_policy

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

        import sibyl.claude_cli as _claude_cli  # CLI-backed drop-in: zero API cost

        # strict_budget: a cap-filled reply is a truncated artifact, never
        # parseable model output — it must become slot ERROR, not
        # INVALID_ARTIFACT (amendment §4.3 mechanical edge).
        # bare + fresh neutral cwd (run-3 attempt-1 lesson): `claude --print`
        # from the repo is an AGENTIC session loading the trading system's
        # context into a pre-registered MARKET-BLIND generator (A1-12
        # violation) and wandering tool-using turns past the timeout ceiling
        # (the actual run-2 starvation mechanism). Bare mode disables tools,
        # setting sources, MCP, plan framing, and auto-memory; single-turn is
        # MEASURED per call from the envelope, not assumed.
        neutral = _fresh_neutral_cwd()
        try:
            client = _claude_cli.Anthropic(
                throttle_policy=self.throttle_policy,
                strict_budget=True,
                bare=True,
                cwd=neutral,
            )
            reply = client.messages.create(
                model=self.model,
                max_tokens=200,
                messages=[
                    {"role": "user", "content": self._prompt(feedback, seed, self.feedback_window)}
                ],
            )
        finally:
            import shutil

            shutil.rmtree(neutral, ignore_errors=True)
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
        return Proposal(ladders, self.taxonomy, {"nu": nu, "scale_mult": cm, "shift_sd": sh_sd})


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


class A7LlmDensityGenerator(LlmDensityGenerator):
    """The A7 instrument's generator (amendment §2.4/§2.5, IN FORCE
    2026-08-21): identical bare single-turn call discipline, identical
    parse/box/ABSTAIN grammar — only the PROMPT differs. ``feedback`` is
    the list of canonical attempt lines pre-rendered by the runner via
    :func:`a7_channel.render_attempt` (the condition — own tokens vs the
    sentinel — was applied at render time); the v3 skeleton is frozen and
    hash-pinned in :mod:`a7_channel`."""

    taxonomy = "llm_density_a7"

    def _prompt(self, feedback: list[str], seed: int, window: int) -> str:
        from sibyl.research.rsi_experiment.a7_channel import prompt_v3

        return prompt_v3(feedback, seed=seed)
