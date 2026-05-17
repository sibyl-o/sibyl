"""Rolling feature-history buffer for DL sequence experts.

Extracted from ``CryptoPredictionModel._feature_history`` (a bare
``collections.deque``) so the v17 cohort shadow runner (Phase 3b) can
maintain its own history without re-implementing the build-sequence
logic. Both production and the cohort use the same buffer class, so
sequence construction stays a single source of truth.

The buffer holds the last ``maxlen`` feature dicts produced by the
crypto prediction pipeline. On each prediction cycle the caller
appends one dict; DL experts pull a ``(lookback, n_features)`` array
out via :meth:`build_sequence`. The cold-start fallback (tile current
features when ``len < lookback``) stays with the caller because it
depends on per-call context (``_current_features`` / ``_cold_start``)
that the buffer has no business owning.

Why a class and not a bare deque:

* The build-sequence loop ("convert last N dicts to a (N, F) np array
  using a fixed feature-name order, NaN-filling missing keys") is the
  load-bearing piece — pulling it out of ``_build_feature_sequence``
  removes duplication when the cohort runner needs the same shape.
* Subclassing for a future PG-backed variant (cross-process feature
  history) is a clean override path; subclassing a bare deque is
  awkward.
* Test ergonomics: callers can pass a buffer instance instead of
  patching a private attribute on the prediction model.
"""

from __future__ import annotations

from collections import deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    import numpy as np


# Production default — sized to cover the longest DL expert's lookback
# with headroom. WaveNet's default lookback in the cohort plan is 60,
# but the production ensemble uses 30 today. Pick the larger to leave
# room for the cohort without changing production behavior.
DEFAULT_MAXLEN: int = 60


class FeatureHistoryBuffer:
    """Ring buffer of recent feature dicts keyed by feature name.

    Construction sets ``maxlen``; appends past it silently drop the
    oldest entry (the underlying ``collections.deque`` semantics —
    preserved deliberately so the production prediction loop's
    behavior is byte-identical pre/post refactor).

    Thread-safety: NOT thread-safe. The production prediction loop
    runs single-threaded per cycle; the cohort runner serializes
    appends inside its own lock. If a future caller needs concurrent
    appends they should wrap this with an external lock — duplicating
    the lock here would slow the hot path for the 99% case.
    """

    def __init__(self, *, maxlen: int = DEFAULT_MAXLEN) -> None:
        if maxlen < 1:
            raise ValueError(f"maxlen must be >= 1, got {maxlen}")
        self._deque: deque[dict[str, float]] = deque(maxlen=maxlen)

    # ── deque-shaped surface ─────────────────────────────────────────

    @property
    def maxlen(self) -> int:
        """Capacity. Constant for the buffer's lifetime."""
        # The deque's maxlen is set in __init__ and never None.
        assert self._deque.maxlen is not None
        return self._deque.maxlen

    def __len__(self) -> int:
        return len(self._deque)

    def __bool__(self) -> bool:
        # Lets `if buffer:` work the same as `if len(buffer) > 0:` —
        # mirrors callers that historically wrote `len(self._feature_history) > 0`.
        return len(self._deque) > 0

    def __iter__(self):
        # Preserve deque-iterable semantics — historical callers (tests,
        # ad-hoc debug tools) wrote ``list(self._feature_history)``
        # expecting the underlying deque's iteration order (oldest first).
        # Yielding from the deque mirrors that exactly without exposing
        # the underlying container.
        return iter(self._deque)

    def append(self, features: dict[str, float]) -> None:
        """Push one feature dict onto the buffer.

        Past ``maxlen`` the oldest entry is dropped (deque ring
        semantics). Callers do not need to dedupe — the prediction
        pipeline guarantees at most one append per cycle and the
        timestamps are external (e.g. encoded inside ``features``).
        """
        self._deque.append(features)

    def clear(self) -> None:
        """Drop all entries. Used by ``CryptoPredictionModel.unload``
        to free memory when the model is uninstalled."""
        self._deque.clear()

    def latest(self) -> dict[str, float] | None:
        """Return the most recently appended dict, or ``None`` if empty.

        Convenience for callers (e.g. the cohort runner) that don't
        carry a production-style ``context`` dict but still want
        "current features" for non-sequence operations.
        """
        if not self._deque:
            return None
        return self._deque[-1]

    def snapshot(self) -> list[dict[str, float]]:
        """Materialize the buffer's contents as a list (oldest first).

        Returns a new list — callers can mutate the result without
        disturbing buffer state. Used by tests and the cohort runner's
        debug-pane formatter.
        """
        return list(self._deque)

    # ── sequence construction ───────────────────────────────────────

    def build_sequence(
        self,
        *,
        feature_names: Iterable[str],
        lookback: int,
    ) -> np.ndarray | None:
        """Build a ``(lookback, n_features)`` array from the last
        ``lookback`` entries.

        Returns ``None`` when the buffer holds fewer than ``lookback``
        entries — the caller decides whether to cold-start tile, error,
        or skip. Missing keys inside any entry are NaN-filled so DL
        experts (which call ``torch.nan_to_num`` internally) handle
        them gracefully.

        The output's column order is exactly ``feature_names`` — the
        caller is responsible for passing the same order it gave the
        model at training time.
        """
        # Lazy numpy import — keeps the module importable in contexts
        # that don't yet need a sequence (e.g. early CLI startup).
        import numpy as np

        if lookback < 1:
            raise ValueError(f"lookback must be >= 1, got {lookback}")
        if len(self._deque) < lookback:
            return None
        names = list(feature_names)
        rows = [[fh.get(f, float("nan")) for f in names] for fh in list(self._deque)[-lookback:]]
        return np.array(rows, dtype=np.float32)
