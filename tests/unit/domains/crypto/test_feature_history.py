"""Tests for FeatureHistoryBuffer — extracted from CryptoPredictionModel.

The buffer's behavior must be byte-identical to the bare
``collections.deque(maxlen=30)`` it replaces, because production
``CryptoPredictionModel`` consumes it through the same surface
(``len``, ``append``, ``clear``, iteration). The new
``build_sequence`` method is the deduplicated version of the manual
list-slice + NaN-fill loop that used to live inside
``_build_feature_sequence``.

Tests cover:
  * Construction validation (maxlen >= 1).
  * Deque-shaped surface (append, len, iter, bool, clear, snapshot,
    latest).
  * Ring-buffer semantics (overflow drops oldest, FIFO order
    preserved).
  * build_sequence: returns None below lookback, correct shape and
    last-N rows above, column order matches feature_names exactly,
    missing keys become NaN.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.crypto.feature_history import (
    DEFAULT_MAXLEN,
    FeatureHistoryBuffer,
)


class TestConstruction:
    def test_default_maxlen(self):
        buf = FeatureHistoryBuffer()
        assert buf.maxlen == DEFAULT_MAXLEN
        assert len(buf) == 0
        assert not buf  # bool empty → False

    def test_explicit_maxlen(self):
        buf = FeatureHistoryBuffer(maxlen=10)
        assert buf.maxlen == 10

    def test_rejects_zero_maxlen(self):
        with pytest.raises(ValueError, match="maxlen must be >= 1"):
            FeatureHistoryBuffer(maxlen=0)

    def test_rejects_negative_maxlen(self):
        with pytest.raises(ValueError, match="maxlen must be >= 1"):
            FeatureHistoryBuffer(maxlen=-5)


class TestDequeSurface:
    def test_append_grows_length(self):
        buf = FeatureHistoryBuffer(maxlen=5)
        for i in range(3):
            buf.append({"a": float(i)})
        assert len(buf) == 3
        assert bool(buf) is True

    def test_iter_yields_oldest_first(self):
        buf = FeatureHistoryBuffer(maxlen=5)
        for i in range(3):
            buf.append({"a": float(i)})
        # The historical bare-deque behavior is FIFO iteration (oldest first).
        seen = [d["a"] for d in buf]
        assert seen == [0.0, 1.0, 2.0]

    def test_clear_resets_length(self):
        buf = FeatureHistoryBuffer(maxlen=5)
        for i in range(3):
            buf.append({"a": float(i)})
        buf.clear()
        assert len(buf) == 0
        assert not buf
        # Subsequent append works after clear.
        buf.append({"a": 99.0})
        assert len(buf) == 1

    def test_snapshot_is_a_copy(self):
        buf = FeatureHistoryBuffer(maxlen=5)
        buf.append({"a": 1.0})
        snap = buf.snapshot()
        assert snap == [{"a": 1.0}]
        # Mutating snapshot must not perturb buffer state.
        snap.append({"a": 999.0})
        assert len(buf) == 1
        assert buf.snapshot() == [{"a": 1.0}]

    def test_latest_returns_none_when_empty(self):
        assert FeatureHistoryBuffer().latest() is None

    def test_latest_returns_most_recent(self):
        buf = FeatureHistoryBuffer(maxlen=5)
        buf.append({"a": 1.0})
        buf.append({"a": 2.0})
        buf.append({"a": 3.0})
        assert buf.latest() == {"a": 3.0}


class TestRingBufferSemantics:
    def test_overflow_drops_oldest(self):
        buf = FeatureHistoryBuffer(maxlen=3)
        for i in range(5):
            buf.append({"a": float(i)})
        # Only the last 3 entries survive.
        assert len(buf) == 3
        seen = [d["a"] for d in buf]
        assert seen == [2.0, 3.0, 4.0]

    def test_at_exact_maxlen_no_drop_yet(self):
        buf = FeatureHistoryBuffer(maxlen=3)
        for i in range(3):
            buf.append({"a": float(i)})
        assert len(buf) == 3
        # Exact-fill must still hold ALL entries; the 4th append is
        # when the oldest is evicted.
        assert [d["a"] for d in buf] == [0.0, 1.0, 2.0]


class TestBuildSequence:
    def _fill(self, buf: FeatureHistoryBuffer, n: int, keys=("a", "b")) -> None:
        for i in range(n):
            buf.append({k: float(i) + 0.1 * j for j, k in enumerate(keys)})

    def test_returns_none_below_lookback(self):
        buf = FeatureHistoryBuffer(maxlen=10)
        self._fill(buf, 5)
        assert buf.build_sequence(feature_names=["a", "b"], lookback=10) is None

    def test_returns_array_when_exactly_at_lookback(self):
        buf = FeatureHistoryBuffer(maxlen=10)
        self._fill(buf, 5)
        seq = buf.build_sequence(feature_names=["a", "b"], lookback=5)
        assert seq is not None
        assert seq.shape == (5, 2)
        assert seq.dtype == np.float32

    def test_returns_last_n_rows_when_above_lookback(self):
        buf = FeatureHistoryBuffer(maxlen=10)
        self._fill(buf, 8)
        # Take the most recent 3 — they should have row[k]['a'] = 5, 6, 7.
        seq = buf.build_sequence(feature_names=["a"], lookback=3)
        assert seq is not None
        assert seq.shape == (3, 1)
        assert list(seq[:, 0]) == pytest.approx([5.0, 6.0, 7.0])

    def test_column_order_matches_feature_names(self):
        buf = FeatureHistoryBuffer(maxlen=10)
        buf.append({"a": 1.0, "b": 2.0, "c": 3.0})
        # Pass in reversed order — output columns must follow the
        # caller's order, not the dict's iteration order.
        seq = buf.build_sequence(feature_names=["c", "b", "a"], lookback=1)
        assert seq is not None
        assert seq.shape == (1, 3)
        assert list(seq[0]) == pytest.approx([3.0, 2.0, 1.0])

    def test_missing_keys_become_nan(self):
        buf = FeatureHistoryBuffer(maxlen=10)
        buf.append({"a": 1.0})  # 'b' is missing
        seq = buf.build_sequence(feature_names=["a", "b"], lookback=1)
        assert seq is not None
        assert seq[0, 0] == pytest.approx(1.0)
        assert math.isnan(float(seq[0, 1]))

    def test_rejects_zero_lookback(self):
        buf = FeatureHistoryBuffer(maxlen=10)
        with pytest.raises(ValueError, match="lookback must be >= 1"):
            buf.build_sequence(feature_names=["a"], lookback=0)

    def test_feature_names_accepts_any_iterable(self):
        # Accept iterables, not just lists — the type hint is Iterable.
        buf = FeatureHistoryBuffer(maxlen=10)
        buf.append({"a": 1.0, "b": 2.0})
        seq = buf.build_sequence(feature_names=iter(["a", "b"]), lookback=1)
        assert seq is not None
        assert seq.shape == (1, 2)


class TestDropInForDeque:
    """Smoke that the new class still satisfies the historical
    ``deque``-shaped contract the production code depends on."""

    def test_supports_list_conversion(self):
        buf = FeatureHistoryBuffer(maxlen=3)
        buf.append({"a": 1.0})
        buf.append({"a": 2.0})
        # The legacy test ``test_feature_history_accumulates`` calls
        # ``list(model._feature_history)`` — must still work after
        # refactor.
        assert list(buf) == [{"a": 1.0}, {"a": 2.0}]

    def test_supports_len_check(self):
        buf = FeatureHistoryBuffer(maxlen=3)
        assert len(buf) == 0
        buf.append({"a": 1.0})
        assert len(buf) == 1

    def test_supports_truthy_check(self):
        buf = FeatureHistoryBuffer(maxlen=3)
        if buf:  # noqa: SIM222 — explicit truthiness check
            raise AssertionError("empty buffer must be falsy")
        buf.append({"a": 1.0})
        assert bool(buf) is True
