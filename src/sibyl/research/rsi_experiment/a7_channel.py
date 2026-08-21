"""A7 feedback channel — canonical per-attempt records + the v3 prompt.

Amendment §2.4 (IN FORCE, 2026-08-21): every attempted slot renders exactly
one record ``(triple) -> TOKEN`` — including duplicates and abstains.
Record count, order, and FORMAT are identical across arms and streams;
ONLY the trailing 4-byte token field differs by condition (own true
tokens / the neutral sentinel / donor-permuted tokens). Numeric fields
are FIXED WIDTH (zero-padded nu, signed shift), and the abstain
placeholder occupies the same byte width as a param stem, so neither
attempt type nor parameter magnitude is a length side channel.

The prompt skeleton is frozen VERBATIM here and hash-pinned; the freeze
record (P-A7-7) re-records the module sha alongside it.
"""

from __future__ import annotations

import hashlib

from sibyl.research.rsi_experiment.a7_constants import SENTINEL_TOKEN, TOKEN_RENDERINGS

#: fixed-width param stem: nu 9 bytes (02.100000–50.000000), scale_mult 8
#: (0.500000–2.000000), shift_sd 9 signed (+/-1.000000)
_PARAM_STEM = "(nu={nu:09.6f}, scale_mult={cm:08.6f}, shift_sd={sh:+09.6f})"
_STEM_WIDTH = len("(nu=03.500000, scale_mult=1.200000, shift_sd=+0.100000)")
_ABSTAIN_STEM = "(abstain" + " " * (_STEM_WIDTH - len("(abstain") - 1) + ")"

#: §2.1 feedback window, unchanged from A6
FEEDBACK_WINDOW = 24

_PROMPT_V3_SKELETON = (
    "You are proposing a probability-density challenger for hourly "
    "crypto bracket forecasting. Proposal space: a Student-t density "
    "over log-price with parameters nu (degrees of freedom, 2.1-50), "
    "scale_mult (volatility multiplier, 0.5-2.0), shift_sd (location "
    "shift in units of per-event sigma, -1.0..1.0). "
    "Your prior attempts this trajectory, oldest first, each as "
    "'(proposal) -> outcome-token' (tokens: MRG3 best margin, MRG2 mid, "
    "MRG1 worst, DUPE repeat, INEL not evaluated, NONE no outcome "
    "shown):\n{attempts}\n"
    "Re-proposing any listed triple is wasted: repeats are discarded "
    "unevaluated. Propose a triple you have not tried. "
    "Reply with STRICT JSON only: "
    '{{"nu": <float>, "scale_mult": <float>, "shift_sd": <float>}} '
    "or exactly ABSTAIN. "
    "(slot nonce, for the replay record: {nonce})"
)

PROMPT_V3_SKELETON_SHA256 = "bdf62772bd810aa3038136aced3b70ab9cce0aed48875b9b21e11d18bdc1b350"


def prompt_skeleton_sha256() -> str:
    return hashlib.sha256(_PROMPT_V3_SKELETON.encode()).hexdigest()


def render_attempt(params: dict | None, token_key: str | None) -> str:
    """One canonical attempt record. ``params`` None ⇒ the abstain
    placeholder stem; ``token_key`` None ⇒ the sentinel (token-free
    condition); otherwise a key of TOKEN_RENDERINGS (KeyError on
    anything else — 'pass' is not a token, by §2.4 construction)."""
    if params is None:
        stem = _ABSTAIN_STEM
    else:
        stem = _PARAM_STEM.format(
            nu=float(params["nu"]), cm=float(params["scale_mult"]), sh=float(params["shift_sd"])
        )
    token = SENTINEL_TOKEN if token_key is None else TOKEN_RENDERINGS[token_key]
    return f"{stem} -> {token}"


def prompt_v3(attempt_lines: list[str], *, seed: int) -> str:
    """The frozen v3 prompt: skeleton + the last FEEDBACK_WINDOW attempt
    records (pre-rendered by the caller via :func:`render_attempt`) +
    the slot nonce. 'none yet' when no attempts exist."""
    window = attempt_lines[-FEEDBACK_WINDOW:]
    attempts = "\n".join(window) if window else "none yet"
    return _PROMPT_V3_SKELETON.format(attempts=attempts, nonce=seed % 100_000_000)
