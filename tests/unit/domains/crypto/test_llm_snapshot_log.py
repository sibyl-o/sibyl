"""WS2-A PR-A2: the served-snapshot accrual log.

Pins the append-JSONL writer (all 12 snapshot fields flattened + join keys +
provenance), the persisting-refresh decorator (returns inner snapshot
unchanged AND writes exactly one row), the fail-soft contract (an unwritable
path must NOT raise — the accrual is best-effort, production trading never
depends on it), dedup-by-construction (one row per refresh call), and the
``writer_id`` provenance column (several paper writers commingle in one file,
so a row must say which process wrote it — else a training run can't isolate
one process's served sequence).
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from sibyl.domains.crypto.llm_signals.signal_cache import LLMSignalSnapshot
from sibyl.domains.crypto.llm_signals.snapshot_log import (
    SNAPSHOT_LOG_SCHEMA_VERSION,
    append_snapshot,
    persisting_refresh_fn,
)

# The 12 frozen snapshot fields — the accrual is worthless if any is dropped.
_SNAPSHOT_FIELDS = {f.name for f in dataclasses.fields(LLMSignalSnapshot)}


def _snap(**kw) -> LLMSignalSnapshot:
    return LLMSignalSnapshot(**kw)


# ── schema version ──────────────────────────────────────────────────────


def test_schema_version_is_3():
    # Pin the current bump (v2→v3: added news_rate_limited, the #1442
    # limited-window training-exclusion marker). A training loader branches on
    # this, so a change to the row shape without a version bump must fail here.
    assert SNAPSHOT_LOG_SCHEMA_VERSION == 3


# ── append_snapshot ─────────────────────────────────────────────────────


def test_append_writes_one_valid_jsonl_row(tmp_path):
    path = tmp_path / "snaps.jsonl"
    snap = _snap(news_sentiment=0.4, event_count=2, social_momentum=-0.1)

    append_snapshot(
        path,
        asset="BTC",
        snapshot=snap,
        writer_id="paper-crypto",
        llm_backed=True,
        ttl_seconds=900.0,
    )

    lines = path.read_text().strip().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["schema_version"] == SNAPSHOT_LOG_SCHEMA_VERSION
    assert row["asset"] == "BTC"
    assert row["writer_id"] == "paper-crypto"
    assert row["llm_backed"] is True
    assert row["ttl_seconds"] == 900.0
    assert isinstance(row["refreshed_at"], str) and row["refreshed_at"]
    # The 12 snapshot fields are flattened to top level with real values.
    assert row["news_sentiment"] == 0.4
    assert row["event_count"] == 2
    assert row["social_momentum"] == -0.1


def test_row_carries_every_snapshot_field(tmp_path):
    path = tmp_path / "snaps.jsonl"
    append_snapshot(
        path,
        asset="ETH",
        snapshot=_snap(),
        writer_id="paper-crypto",
        llm_backed=False,
        ttl_seconds=900.0,
    )
    row = json.loads(path.read_text().strip())
    # Every one of the 12 fields must be present — a partial row can't train.
    assert _SNAPSHOT_FIELDS <= set(row.keys())


def test_row_carries_writer_id(tmp_path):
    # Several paper processes share one file; the row must be attributable to
    # its writer so a training run can isolate one process's served sequence.
    path = tmp_path / "snaps.jsonl"
    append_snapshot(
        path,
        asset="BTC",
        snapshot=_snap(),
        writer_id="crypto_aggressive",
        llm_backed=True,
        ttl_seconds=900.0,
    )
    assert json.loads(path.read_text().strip())["writer_id"] == "crypto_aggressive"


def test_llm_backed_false_is_recorded(tmp_path):
    # The keyword-fallback regime (no Anthropic key) must be distinguishable
    # from LLM-backed rows so a training run can filter to one consistent
    # regime (the #1363 skew trap).
    path = tmp_path / "snaps.jsonl"
    append_snapshot(
        path,
        asset="BTC",
        snapshot=_snap(),
        writer_id="paper-crypto",
        llm_backed=False,
        ttl_seconds=900.0,
    )
    assert json.loads(path.read_text().strip())["llm_backed"] is False


def test_append_creates_parent_directory(tmp_path):
    path = tmp_path / "nested" / "deeper" / "snaps.jsonl"
    append_snapshot(
        path,
        asset="BTC",
        snapshot=_snap(),
        writer_id="paper-crypto",
        llm_backed=True,
        ttl_seconds=900.0,
    )
    assert path.exists()


def test_multiple_appends_accumulate(tmp_path):
    path = tmp_path / "snaps.jsonl"
    for _ in range(3):
        append_snapshot(
            path,
            asset="BTC",
            snapshot=_snap(),
            writer_id="paper-crypto",
            llm_backed=True,
            ttl_seconds=900.0,
        )
    assert len(path.read_text().strip().splitlines()) == 3


def test_append_is_fail_soft_on_unwritable_path(tmp_path):
    # A file where a directory is expected: mkdir(parents=True) on a path whose
    # parent is a regular file raises — append_snapshot must swallow it and NOT
    # propagate (accrual is best-effort; production must never break on it).
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file, not a directory")
    path = blocker / "snaps.jsonl"
    # Must not raise.
    append_snapshot(
        path,
        asset="BTC",
        snapshot=_snap(),
        writer_id="paper-crypto",
        llm_backed=True,
        ttl_seconds=900.0,
    )
    assert not path.exists()


def test_non_finite_floats_serialize_as_null(tmp_path):
    # json.dumps emits a bare `NaN`/`Infinity` token for a non-finite float —
    # invalid JSON that silently breaks a downstream strict training parse.
    # A degenerate served value must be recorded as null (a valid, honest
    # "this was missing"), and the row must round-trip through a STRICT parser.
    path = tmp_path / "snaps.jsonl"
    snap = _snap(news_sentiment=float("nan"), social_momentum=float("inf"))
    # ttl_seconds is a row float too — a non-finite one must sanitize, not raise.
    append_snapshot(
        path,
        asset="BTC",
        snapshot=snap,
        writer_id="paper-crypto",
        llm_backed=True,
        ttl_seconds=float("nan"),
    )

    raw = path.read_text().strip()
    # parse_constant fires only on a bare NaN/Infinity token — assert it never does.
    row = json.loads(raw, parse_constant=lambda _: pytest.fail("non-finite token in JSON"))
    assert row["news_sentiment"] is None
    assert row["social_momentum"] is None
    assert row["ttl_seconds"] is None
    # A finite field alongside the degenerate ones is untouched.
    assert row["event_count"] == 0


# ── persisting_refresh_fn (the decorator) ───────────────────────────────


def test_decorator_returns_inner_snapshot_unchanged(tmp_path):
    path = tmp_path / "snaps.jsonl"
    inner_snap = _snap(news_sentiment=0.7, event_count=5)
    wrapped = persisting_refresh_fn(
        lambda asset: inner_snap,
        path=path,
        writer_id="paper-crypto",
        llm_backed=True,
        ttl_seconds=900.0,
    )
    out = wrapped("BTC")
    # Identity: the cache must see EXACTLY what the pure refresher produced.
    assert out is inner_snap


def test_decorator_writes_a_row_per_call(tmp_path):
    path = tmp_path / "snaps.jsonl"
    calls: list[str] = []

    def inner(asset: str) -> LLMSignalSnapshot:
        calls.append(asset)
        return _snap(news_sentiment=float(len(calls)))

    wrapped = persisting_refresh_fn(
        inner, path=path, writer_id="paper-crypto", llm_backed=True, ttl_seconds=900.0
    )
    wrapped("BTC")
    wrapped("ETH")

    rows = [json.loads(x) for x in path.read_text().strip().splitlines()]
    assert [r["asset"] for r in rows] == ["BTC", "ETH"]
    assert [r["news_sentiment"] for r in rows] == [1.0, 2.0]
    # Every row carries the decorator's writer_id.
    assert {r["writer_id"] for r in rows} == {"paper-crypto"}


def test_decorator_stamps_its_writer_id_on_every_row(tmp_path):
    # Two decorators with distinct writer_ids writing to the SAME file (the
    # real deployment: production + a tournament config share one path) must
    # produce rows that stay attributable to their writer, in write order.
    path = tmp_path / "snaps.jsonl"
    prod = persisting_refresh_fn(
        lambda a: _snap(), path=path, writer_id="paper-crypto", llm_backed=True, ttl_seconds=900.0
    )
    tourney = persisting_refresh_fn(
        lambda a: _snap(),
        path=path,
        writer_id="crypto_aggressive",
        llm_backed=True,
        ttl_seconds=900.0,
    )
    prod("BTC")
    tourney("BTC")
    prod("ETH")

    rows = [json.loads(x) for x in path.read_text().strip().splitlines()]
    assert [r["writer_id"] for r in rows] == ["paper-crypto", "crypto_aggressive", "paper-crypto"]


def test_decorator_still_serves_when_write_fails(tmp_path):
    # Decorator must be transparent even if persistence is broken: inner
    # snapshot flows through, no raise.
    blocker = tmp_path / "blocker"
    blocker.write_text("file-in-the-way")
    path = blocker / "snaps.jsonl"
    inner_snap = _snap(news_sentiment=0.3)
    wrapped = persisting_refresh_fn(
        lambda asset: inner_snap,
        path=path,
        writer_id="paper-crypto",
        llm_backed=True,
        ttl_seconds=900.0,
    )
    assert wrapped("BTC") is inner_snap
