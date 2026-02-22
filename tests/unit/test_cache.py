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
