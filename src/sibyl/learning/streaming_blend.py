"""Streaming-residual blending gate (Phase 4b of stabilization plan).

The Phase 4a learner observes settlements and learns a residual freely.
This module decides WHEN that residual is safe to add to live trader
predictions. Without a gate, a freshly-initialized learner could push
its (random) early predictions into production before it has signal.

Two safety primitives:

1. **Warmup**: ``should_blend`` returns False until the learner has
   processed ``warmup_n`` samples. Default 100 — enough to get past
   the random-init phase but small enough to start contributing within
   ~3 weeks of equity settlements (~5/day × 20 trading days).

2. **Abs-delta kill**: every prediction records the disagreement
   ``|streaming - batch|``. If ``kill_consecutive`` consecutive
   disagreements exceed ``kill_threshold``, the gate latches into
   ``paused`` state. While paused, ``should_blend`` returns False and
   the operator gets notified via a ChatActions PROMOTE-style record
   (best-effort; never raises). Operator clears the pause manually
   via ``clear_pause()`` (or via a future dashboard button).

State is persisted to disk so a process restart doesn't reset the
warmup count or accidentally un-pause a tripped gate. Persistence is
JSON for ops-readability — the file content is the operator's
audit trail.

Per Phase 4 design review (Gemini + OpenAI panel):
- Use absolute-delta with a fixed threshold (not Z-score). v7's
  LambdaRank doesn't expose prediction stds, so a Z-score divisor
  isn't well-defined. A simple |s - b| > threshold is honest.
- Per-day rollback is deferred to Phase 5 hardening — for v1 the
  gate just pauses; recovery is manual.
"""

from __future__ import annotations

import json
import logging
import os
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class BlendGateState:
    """Persisted state of one gate (one per domain).

    Stored as JSON at ``state_path``. The file IS the operator's audit
    trail — keep it small and human-readable.
    """

    domain: str
    warmup_n: int
    samples_seen: int = 0
    paused: bool = False
    paused_at: str | None = None
    paused_reason: str | None = None
    consecutive_high_delta: int = 0
    last_streaming: float | None = None
    last_batch: float | None = None
    last_delta: float | None = None
    total_blends: int = 0
    total_skipped: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)


class StreamingBlendGate:
    """Decides whether to blend a streaming residual into the live prediction.

    Lifecycle:
      - Construct with (domain, warmup_n, kill_threshold, kill_consecutive).
      - call ``record(streaming, batch)`` after every prediction —
        increments counters + may flip into paused state.
      - call ``should_blend()`` BEFORE forming the next prediction —
        returns True only if warmup complete AND not paused.
      - call ``clear_pause()`` when operator unblocks the gate.

    The gate is a pure state machine — it doesn't actually compute the
    blend. The caller does ``blended = batch + (alpha * streaming if
    gate.should_blend() else 0)``.
    """

    def __init__(
        self,
        *,
        domain: str,
        warmup_n: int = 100,
        kill_threshold: float = 0.05,
        kill_consecutive: int = 10,
        state_path: str | Path | None = None,
        history_max: int = 200,
    ) -> None:
        self.domain = domain
        self.warmup_n = max(1, int(warmup_n))
        self.kill_threshold = float(kill_threshold)
        self.kill_consecutive = max(1, int(kill_consecutive))
        self._state_path = (
            Path(state_path)
            if state_path is not None
            else Path(f"data/streaming_blend_{domain}.json")
        )
        self._history_max = max(0, int(history_max))
        self.state = self._load_or_init()

    # ── public API ─────────────────────────────────────────────────────

    def should_blend(self) -> bool:
        """Pure check. Caller decides what to do with the answer."""
        if self.state.paused:
            return False
        return self.state.samples_seen >= self.warmup_n

    def record(self, streaming: float, batch: float) -> None:
        """Log one prediction pair. May trigger pause + persist state.

        ``streaming`` is the residual learner's output BEFORE alpha
        scaling. ``batch`` is the production model's prediction.
        Their difference indicates how much the residual is pushing
        the blend away from production-baseline.
        """
        try:
            s = float(streaming)
            b = float(batch)
        except (TypeError, ValueError):
            logger.warning(
                "blend_gate[%s]: non-numeric record (%r, %r)",
                self.domain,
                streaming,
                batch,
            )
            return

        delta = abs(s - b)
        self.state.samples_seen += 1
        self.state.last_streaming = s
        self.state.last_batch = b
        self.state.last_delta = delta

        # Counter for the abs-delta kill switch.
        if delta > self.kill_threshold:
            self.state.consecutive_high_delta += 1
        else:
            self.state.consecutive_high_delta = 0

        # Trim history before append so the cap is honored.
        if self._history_max > 0:
            self.state.history.append(
                {
                    "ts": datetime.now(UTC).isoformat(),
                    "s": round(s, 6),
                    "b": round(b, 6),
                    "delta": round(delta, 6),
                }
            )
            if len(self.state.history) > self._history_max:
                self.state.history = self.state.history[-self._history_max :]

        # Trip the kill switch.
        if not self.state.paused and self.state.consecutive_high_delta >= self.kill_consecutive:
            self._trip_pause(
                f"abs-delta exceeded {self.kill_threshold} for "
                f"{self.kill_consecutive} consecutive predictions"
            )

        self._persist()

    def note_blended(self) -> None:
        """Counter for dashboard surfacing — blended/skipped ratio."""
        self.state.total_blends += 1
        # Best-effort persist; non-blocking.
        try:
            self._persist()
        except OSError:
            pass

    def note_skipped(self) -> None:
        self.state.total_skipped += 1
        try:
            self._persist()
        except OSError:
            pass

    def clear_pause(self, *, operator: str = "manual") -> None:
        """Operator-triggered unpause. Resets the consecutive counter."""
        if not self.state.paused:
            return
        logger.info("blend_gate[%s]: clearing pause (operator=%s)", self.domain, operator)
        self.state.paused = False
        self.state.paused_at = None
        self.state.paused_reason = None
        self.state.consecutive_high_delta = 0
        self._persist()

    # ── persistence ────────────────────────────────────────────────────

    def _load_or_init(self) -> BlendGateState:
        """Load existing state file or create a fresh one for this domain."""
        if self._state_path.is_file():
            try:
                raw = json.loads(self._state_path.read_text())
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning(
                    "blend_gate[%s]: corrupt state file %s, re-initializing: %s",
                    self.domain,
                    self._state_path,
                    exc,
                )
            else:
                # Defensively coerce — ignore unknown fields if a
                # future schema add lands then a roll-back happens.
                fields_known = {f for f in BlendGateState.__dataclass_fields__}
                cleaned = {k: v for k, v in raw.items() if k in fields_known}
                cleaned.setdefault("domain", self.domain)
                cleaned.setdefault("warmup_n", self.warmup_n)
                try:
                    return BlendGateState(**cleaned)
                except (TypeError, ValueError) as exc:
                    logger.warning(
                        "blend_gate[%s]: state schema mismatch, re-initializing: %s",
                        self.domain,
                        exc,
                    )
        return BlendGateState(domain=self.domain, warmup_n=self.warmup_n)

    def _persist(self) -> None:
        """Atomic write — ops always reads a complete file."""
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
            tmp.write_text(json.dumps(asdict(self.state), indent=2))
            tmp.replace(self._state_path)
        except OSError as exc:
            logger.debug("blend_gate[%s]: persist failed: %s", self.domain, exc)

    # ── pause hook ─────────────────────────────────────────────────────

    def _trip_pause(self, reason: str) -> None:
        self.state.paused = True
        self.state.paused_at = datetime.now(UTC).isoformat()
        self.state.paused_reason = reason
        logger.warning("blend_gate[%s]: PAUSED — %s", self.domain, reason)

        # Skip the chat_actions write under test mode. Unit tests that exercise
        # the gate-trip path (test_streaming_blend / test_streaming_residual)
        # instantiate a real ChatActions() here, and on the gmk CI runners
        # (which load the prod .env) that wrote a phantom HALT row to the live DB
        # every run — the source of the dashboard's inflated "HALTS 24h" count.
        if os.environ.get("SIBYL_TEST_MODE") == "1":
            return

        # Best-effort operator notification via chat_actions. Don't
        # break the gate if ChatActions table is gone or unavailable.
        try:
            from sibyl.chat_ops.actions import ChatActions

            ChatActions().record_auto_executed(
                kind="HALT",
                payload={
                    "domain": self.domain,
                    "subsystem": "streaming_blend",
                    "reason": reason,
                    "state_path": str(self._state_path),
                    "samples_seen": self.state.samples_seen,
                },
                actor=f"auto:streaming_blend[{self.domain}]",
                outcome={
                    "action": "pause",
                    "operator_clears_via": (f"sibyl streaming clear-pause --domain {self.domain}"),
                },
            )
        except Exception:  # noqa: BLE001 — must not raise here
            logger.debug("blend_gate[%s]: chat_actions notify failed", self.domain, exc_info=True)


# ── module helpers ────────────────────────────────────────────────────


_ROLLING_DELTA_HISTORY: deque[tuple[str, float]] = deque(maxlen=1000)
"""Process-wide rolling delta history (cross-domain). Used by future
dashboard surface; here only as a hook so callers can opt-in tracking."""


def record_global_delta(delta: float) -> None:
    """Record a delta into the cross-domain rolling buffer (for dashboards)."""
    try:
        _ROLLING_DELTA_HISTORY.append((datetime.now(UTC).isoformat(), float(delta)))
    except (TypeError, ValueError):
        pass


def recent_deltas(n: int = 100) -> list[tuple[str, float]]:
    """Most recent ``n`` (timestamp, delta) pairs. Newest last."""
    return list(_ROLLING_DELTA_HISTORY)[-n:]


__all__ = [
    "BlendGateState",
    "StreamingBlendGate",
    "recent_deltas",
    "record_global_delta",
]
