"""Tests for TTLCache utility."""

from __future__ import annotations

from unittest.mock import patch

from sibyl.cache import TTLCache


class TestTTLCacheBasics:
    def test_get_missing_key_returns_none(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=60.0)
        assert cache.get("missing") is None

    def test_set_and_get_within_ttl(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=60.0)
        cache.set("key", 42)
        assert cache.get("key") == 42

    def test_get_returns_none_after_expiry(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=1.0)
        with patch("sibyl.cache.time") as mock_time:
            mock_time.monotonic.return_value = 100.0
            cache.set("key", 42)
            # Advance past TTL
            mock_time.monotonic.return_value = 102.0
            assert cache.get("key") is None

    def test_set_overwrites_with_fresh_timestamp(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=5.0)
        with patch("sibyl.cache.time") as mock_time:
            mock_time.monotonic.return_value = 100.0
            cache.set("key", 1)
            # Advance to near expiry
            mock_time.monotonic.return_value = 104.0
            # Overwrite refreshes timestamp
            cache.set("key", 2)
            # Advance past original TTL but within new TTL
            mock_time.monotonic.return_value = 108.0
            assert cache.get("key") == 2


class TestTTLCacheContains:
    def test_contains_live_key(self):
        cache: TTLCache[str, str] = TTLCache(ttl_seconds=60.0)
        cache.set("a", "val")
        assert "a" in cache

    def test_not_contains_missing_key(self):
        cache: TTLCache[str, str] = TTLCache(ttl_seconds=60.0)
        assert "missing" not in cache

    def test_not_contains_expired_key(self):
        cache: TTLCache[str, str] = TTLCache(ttl_seconds=1.0)
        with patch("sibyl.cache.time") as mock_time:
            mock_time.monotonic.return_value = 100.0
            cache.set("a", "val")
            mock_time.monotonic.return_value = 102.0
            assert "a" not in cache


class TestTTLCacheLen:
    def test_len_empty(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=60.0)
        assert len(cache) == 0

    def test_len_counts_live_entries(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=60.0)
        cache.set("a", 1)
        cache.set("b", 2)
        assert len(cache) == 2

    def test_len_evicts_expired(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=2.0)
        with patch("sibyl.cache.time") as mock_time:
            mock_time.monotonic.return_value = 100.0
            cache.set("old", 1)
            mock_time.monotonic.return_value = 101.0
            cache.set("new", 2)
            # Advance so "old" is expired but "new" is not
            mock_time.monotonic.return_value = 103.0
            assert len(cache) == 1


class TestTTLCacheClear:
    def test_clear_removes_all(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=60.0)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.clear()
        assert len(cache) == 0
        assert cache.get("a") is None


class TestTTLCacheProperties:
    def test_ttl_seconds_property(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=42.5)
        assert cache.ttl_seconds == 42.5

    def test_multiple_keys_independent_expiry(self):
        """Keys set at different times expire independently."""
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=5.0)
        with patch("sibyl.cache.time") as mock_time:
            mock_time.monotonic.return_value = 100.0
            cache.set("early", 1)
            mock_time.monotonic.return_value = 103.0
            cache.set("late", 2)
            # At t=106: "early" expired (6s > 5s), "late" alive (3s < 5s)
            mock_time.monotonic.return_value = 106.0
            assert cache.get("early") is None
            assert cache.get("late") == 2


class TestTTLCacheDoesNotLeakWriteOnlyKeys:
    """Regression cover for the 2026-07-31 leak.

    Expiry used to happen only on ``get`` of a specific key and inside
    ``__len__``, and nothing in the codebase ever called ``len()``. An entry
    therefore had to be *asked for* to be reclaimed, so a key written once and
    never read again lived until process exit. Weather and crypto key their
    caches on ``(city, date)`` and per-event bracket ids — read while the event
    is live, never again — so every day orphaned a fresh generation. Four
    long-lived paper traders each reached ~11 GB.

    Every test here fails against that implementation.
    """

    def test_write_only_keys_are_reclaimed_without_ever_being_read(self):
        """THE bug: nothing reads these keys back, so nothing ever evicted them."""
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=10.0, sweep_every=8)
        with patch("sibyl.cache.time") as mock_time:
            # Day 1: a generation of keys nobody will ever ask for again.
            mock_time.monotonic.return_value = 100.0
            for i in range(64):
                cache.set(f"day1-{i}", i)

            # Long after they all expired, a new generation arrives.
            mock_time.monotonic.return_value = 1000.0
            for i in range(8):
                cache.set(f"day2-{i}", i)

            # Only the live generation survives. Pre-fix this was 72.
            assert len(cache._data) == 8

    def test_growth_is_bounded_across_many_generations(self):
        """Steady state is one TTL window's worth, not the whole history."""
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=10.0, sweep_every=4)
        with patch("sibyl.cache.time") as mock_time:
            now = 100.0
            for gen in range(50):
                now += 100.0  # each generation lands well past the previous TTL
                mock_time.monotonic.return_value = now
                for i in range(4):
                    cache.set(f"gen{gen}-{i}", i)
            # 50 generations x 4 keys = 200 written; only the last may remain.
            assert len(cache._data) <= 8

    def test_live_entries_are_never_dropped_by_a_sweep(self):
        """The sweep must not be over-eager — unexpired keys stay."""
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=1000.0, sweep_every=4)
        with patch("sibyl.cache.time") as mock_time:
            mock_time.monotonic.return_value = 100.0
            for i in range(20):
                cache.set(f"live-{i}", i)
            assert len(cache._data) == 20
            assert cache.get("live-0") == 0
            assert cache.get("live-19") == 19

    def test_sweep_returns_the_number_reclaimed(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=10.0, sweep_every=10_000)
        with patch("sibyl.cache.time") as mock_time:
            mock_time.monotonic.return_value = 100.0
            for i in range(5):
                cache.set(f"k{i}", i)
            mock_time.monotonic.return_value = 200.0
            assert cache.sweep() == 5
            assert cache.sweep() == 0


class TestTTLCacheMaxsize:
    def test_maxsize_caps_a_burst_inside_one_ttl_window(self):
        """Expiry can't help when every entry is live; maxsize is the backstop."""
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=1000.0, maxsize=10, sweep_every=4)
        with patch("sibyl.cache.time") as mock_time:
            for i in range(50):
                mock_time.monotonic.return_value = 100.0 + i
                cache.set(f"k{i}", i)
            assert len(cache._data) == 10

    def test_maxsize_evicts_oldest_first(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=1000.0, maxsize=3, sweep_every=1000)
        with patch("sibyl.cache.time") as mock_time:
            for i in range(5):
                mock_time.monotonic.return_value = 100.0 + i
                cache.set(f"k{i}", i)
            assert cache.get("k0") is None
            assert cache.get("k1") is None
            assert cache.get("k4") == 4

    def test_unbounded_by_default(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=1000.0)
        assert cache.maxsize is None


class TestTTLCacheLeakUsingOnlyThePreFixApi:
    """The leak proof, written against the ORIGINAL constructor signature.

    The other regression tests pass ``sweep_every``/``maxsize``, so against the
    pre-fix class they die on an unknown kwarg — an API mismatch, not evidence
    about memory. This one constructs the cache exactly as the old code allowed
    and asserts only on observable growth, so its failure against the pre-fix
    implementation is purely behavioural.
    """

    def test_expired_write_only_keys_do_not_accumulate(self):
        cache: TTLCache[str, int] = TTLCache(ttl_seconds=10.0)
        with patch("sibyl.cache.time") as mock_time:
            mock_time.monotonic.return_value = 100.0
            for i in range(400):
                cache.set(f"old-{i}", i)

            # Every one of those is now long dead, and nothing ever reads them.
            mock_time.monotonic.return_value = 10_000.0
            for i in range(400):
                cache.set(f"new-{i}", i)

            # Pre-fix: 800 entries retained forever. Post-fix: only the live
            # generation plus at most one un-swept insert run.
            assert len(cache._data) < 800
