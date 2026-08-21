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
_STEM_WIDTH = len(_PARAM_STEM.format(nu=50.0, cm=2.0, sh=-1.0))
_ABSTAIN_STEM = "(abstain" + " " * (_STEM_WIDTH - len("(abstain") - 1) + ")"

#: the A3-4 proposal-space box — render_attempt fail-closes on anything
#: outside it (panel round 13, Kimi F1: the width invariant must be
#: ENFORCED at the choke point, not assumed of callers; a wild-but-
#: parseable triple would otherwise grow the stem and reopen the length
#: channel). NaN fails these comparisons and is rejected too.
_BOX = {"nu": (2.1, 50.0), "scale_mult": (0.5, 2.0), "shift_sd": (-1.0, 1.0)}


def canonical_key(params: dict) -> tuple[float, float, float]:
    """The dedup identity IS the rendered 6-decimal tuple (panel round 13,
    Kimi F3): two proposals that render identically must be one proposal,
    and −0.0 normalizes to +0.0 so sign-of-zero cannot split a rendered
    identity. P-A7-3's dedup implements against THIS function."""
    out = []
    for name in ("nu", "scale_mult", "shift_sd"):
        v = round(float(params[name]), 6)
        out.append(0.0 if v == 0.0 else v)
    return tuple(out)  # type: ignore[return-value]


#: §2.1 feedback window, unchanged from A6
FEEDBACK_WINDOW = 24

_PROMPT_V3_SKELETON = (
    "You are proposing a probability-density challenger for hourly "
    "crypto bracket forecasting. Proposal space: a Student-t density "
    "over log-price with parameters nu (degrees of freedom, 2.1-50), "
    "scale_mult (volatility multiplier, 0.5-2.0), shift_sd (location "
    "shift in units of per-event sigma, -1.0..1.0). "
    "Your last up to 24 prior attempts this trajectory, oldest first, "
    "each as "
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

PROMPT_V3_SKELETON_SHA256 = "075b9028e3f1af4fd53e63a6b15f64eef74206d71870dd81c3f2c124b8224e21"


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
        for name, (lo, hi) in _BOX.items():
            v = float(params[name])
            if not (lo <= v <= hi):  # NaN fails both comparisons — rejected
                raise ValueError(f"render_attempt: {name}={v!r} outside the A3-4 box [{lo}, {hi}]")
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
    # zero-padded nonce (round 13, Kimi F4): the canonical record's length
    # must not drift across slots; display-only — the full seed lives in
    # the slot record
    return _PROMPT_V3_SKELETON.format(attempts=attempts, nonce=f"{seed % 100_000_000:08d}")
