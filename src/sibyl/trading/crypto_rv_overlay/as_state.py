"""Phase-C rules 4 & 8: AS-state halt (jump-detection z-score) + realized-AS cooldown.

STATEFUL per-symbol trackers — rules.py stays pure; this module holds the
rolling history those two rules need.

Rule 4 uses a rolling z-score of ABSOLUTE log-returns (jump detection) as the
practical proxy for "VPIN/PIN z > 1.5" — the spec offers "(or an intraday spot
jump)" as an explicit alternative, and nothing in the codebase computes a
VPIN/PIN z-score today (risk/vpin_gate.py and execution/pin_model.py are both
raw-threshold gates over a CEX trade tape, not z-scores, and Kalshi's REST API
doesn't expose a trade tape suitable for VPIN's bucket-volume classification —
that would need CEX LOB capture, a much larger integration out of scope for a
paper-only soak). See docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md
Phase C, rule 4.
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass, field


class JumpZTracker:
    """Rolling mean/std of |log return|; z of each new observation against the
    history strictly BEFORE it (causal — never self-normalizes)."""

    def __init__(self, window: int = 60) -> None:
        self.window = window
        self._history: deque[float] = deque(maxlen=window)

    def update(self, log_return: float) -> float:
        abs_r = abs(log_return)
        if len(self._history) < 5:
            self._history.append(abs_r)
            return 0.0
        mean = statistics.fmean(self._history)
        stdev = statistics.pstdev(self._history)
        if not stdev:
            stdev = mean or 1e-9
        z = (abs_r - mean) / stdev
        self._history.append(abs_r)
        return z


@dataclass
class AsStateTracker:
    """Per-symbol AS-state halt (rule 4): halts on z>1.5, resumes when z<0.5
    for 60s continuously."""

    z_threshold_halt: float = 1.5
    z_threshold_resume: float = 0.5
    resume_hold_seconds: float = 60.0
    window: int = 60
    _jump: JumpZTracker = field(init=False)
    _halted: bool = field(default=False, init=False)
    _below_resume_since: float | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self._jump = JumpZTracker(window=self.window)

    def observe(self, log_return: float, now_monotonic: float) -> bool:
        """Feed one new return observation; returns True if halted after this update."""
        z = self._jump.update(log_return)
        if z > self.z_threshold_halt:
            self._halted = True
            self._below_resume_since = None
        elif self._halted:
            if z < self.z_threshold_resume:
                if self._below_resume_since is None:
                    self._below_resume_since = now_monotonic
                elif now_monotonic - self._below_resume_since >= self.resume_hold_seconds:
                    self._halted = False
                    self._below_resume_since = None
            else:
                self._below_resume_since = None
        return self._halted

    @property
    def halted(self) -> bool:
        return self._halted


@dataclass
class CooldownTracker:
    """Rule 8: 3 consecutive edge-opposite settlements on a symbol -> halt 1h."""

    consecutive_threshold: int = 3
    cooldown_seconds: float = 3600.0
    _consecutive_adverse: int = field(default=0, init=False)
    _cooldown_until: float | None = field(default=None, init=False)

    def record_settlement(self, *, edge_agreed: bool, now_monotonic: float) -> None:
        """``edge_agreed=True`` means the settlement outcome matched the
        trade's edge direction (a normal win/loss along the model's call);
        False means the fill settled opposite the edge sign (picked off)."""
        if edge_agreed:
            self._consecutive_adverse = 0
            return
        self._consecutive_adverse += 1
        if self._consecutive_adverse >= self.consecutive_threshold:
            self._cooldown_until = now_monotonic + self.cooldown_seconds
            self._consecutive_adverse = 0

    def in_cooldown(self, now_monotonic: float) -> bool:
        return self._cooldown_until is not None and now_monotonic <= self._cooldown_until
