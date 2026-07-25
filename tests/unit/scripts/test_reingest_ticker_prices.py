"""Tests for the targeted price-cache repair re-ingest (scripts/reingest_ticker_prices.py).

The tool fetches a ticker's FULL history and OVERWRITEs its price parquet
(`save_prices(..., overwrite=True)`) so a corrupt/mis-scaled prefix cannot
survive, then verifies with the wave-2 P1 T2 auditor and exits non-zero if a
split signature remains. These tests pin:
  * overwrite removes a stale prefix (the whole point vs the merge path),
  * a clean re-fetch verifies clean (ok, exit 0),
  * a still-flagged re-fetch is reported + not ok (exit 1) but still writes,
  * an empty fetch NEVER overwrites (refuses to destroy the series),
  * a fetch exception is soft (captured, not propagated),
  * --dry-run writes nothing.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from sibyl.domains.equities.data.store import EquityDataStore

# scripts/ is not an importable package — load both modules by path (mirrors
# tests/unit/scripts/test_audit_price_cache_adjustment.py). The auditor must be
# registered under its own name first so the reingest module's own by-path load
# of it resolves the frozen dataclasses.
_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


audit_mod = _load("audit_price_cache_adjustment")
reingest = _load("reingest_ticker_prices")


def _frame(dates: list[str], closes: list[float], volumes: list[float]) -> pd.DataFrame:
    """A minimal fetcher-shaped OHLCV frame (date/open/high/low/close/volume/vwap)."""
    return pd.DataFrame(
        {
            "date": pd.to_datetime(dates, utc=True),
            "open": closes,
            "high": [c * 1.01 for c in closes],
            "low": [c * 0.99 for c in closes],
            "close": closes,
            "volume": volumes,
            "vwap": closes,
        }
    )


_CLEAN = _frame(
    ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"],
    [100.0, 101.0, 100.0, 102.0, 101.0],
    [1e6, 1e6, 1e6, 1e6, 1e6],
)

# A genuine 2:1-split shape survives all four auditor legs: close halves
# (ratio 0.5), volume doubles (inverse), no >=50% retrace, dollar-volume
# continuous (0.5*2 = 1.0). Used to prove the verify-gate fires.
_STILL_SPLIT = _frame(
    ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"],
    [100.0, 100.0, 50.0, 50.0, 51.0],
    [1e6, 1e6, 2e6, 1e6, 1e6],
)


class _FakeFetcher:
    """Injectable stand-in for EquityPriceFetcher — no network, no creds."""

    def __init__(self, frame: pd.DataFrame | None = None, raises: Exception | None = None):
        self._frame = frame
        self._raises = raises
        self.calls: list[tuple[str, date, date]] = []
        self.closed = False

    async def fetch_daily(self, ticker: str, start: date, end: date) -> pd.DataFrame:
        self.calls.append((ticker, start, end))
        if self._raises is not None:
            raise self._raises
        return self._frame if self._frame is not None else pd.DataFrame()

    async def close(self) -> None:
        self.closed = True


def _run(coro):
    return asyncio.run(coro)


def test_clean_refetch_writes_and_verifies_clean(tmp_path):
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    fetcher = _FakeFetcher(_CLEAN)

    result = _run(reingest.reingest_ticker(fetcher, store, "CRWD", auditor=audit_mod))

    assert result.ok is True
    assert result.wrote is True
    assert result.residual_signatures == []
    assert result.rows_fetched == 5
    # Full history was requested (default start well before any IPO).
    assert fetcher.calls[0][1] == reingest.DEFAULT_START
    loaded = store.load_prices("CRWD")
    assert len(loaded) == 5


def test_overwrite_removes_stale_corrupt_prefix(tmp_path):
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    # Seed a corrupt ~4x-scale prefix at an OLD date the fresh fetch won't cover.
    corrupt_prefix = _frame(["2020-01-02", "2020-01-03"], [600.0, 612.0], [1e6, 1e6])
    store.save_prices("CRWD", corrupt_prefix)
    assert len(store.load_prices("CRWD")) == 2

    fetcher = _FakeFetcher(_CLEAN)
    result = _run(reingest.reingest_ticker(fetcher, store, "CRWD", auditor=audit_mod))

    assert result.wrote is True
    loaded = store.load_prices("CRWD").sort_values("date").reset_index(drop=True)
    # The 2020 corrupt prefix is GONE — a merge would have kept it (it's outside
    # the fresh frame). Only the clean 2026 series remains.
    assert loaded["date"].min() == pd.Timestamp("2026-01-02", tz="UTC")
    assert len(loaded) == 5


def test_residual_signature_is_flagged_not_ok_but_still_writes(tmp_path):
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    fetcher = _FakeFetcher(_STILL_SPLIT)

    result = _run(reingest.reingest_ticker(fetcher, store, "CRWD", auditor=audit_mod))

    assert result.residual_signatures == ["2026-01-06"]
    assert result.ok is False  # forces exit 1 → operator review
    assert result.wrote is True  # fresh source data still replaces the stale seam
    report = reingest.format_report([result], dry_run=False)
    assert "MANUAL REVIEW" in report
    assert "0/1" in report


def test_empty_fetch_never_overwrites(tmp_path):
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    seeded = _frame(["2026-01-02", "2026-01-05"], [100.0, 101.0], [1e6, 1e6])
    store.save_prices("CRWD", seeded)

    fetcher = _FakeFetcher(pd.DataFrame())  # empty fetch
    result = _run(reingest.reingest_ticker(fetcher, store, "CRWD", auditor=audit_mod))

    assert result.wrote is False
    assert result.ok is False
    assert result.error is not None
    # Existing series is preserved — an empty overwrite would have destroyed it.
    assert len(store.load_prices("CRWD")) == 2


def test_fetch_exception_is_soft(tmp_path):
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    fetcher = _FakeFetcher(raises=RuntimeError("alpaca 500"))

    result = _run(reingest.reingest_ticker(fetcher, store, "CRWD", auditor=audit_mod))

    assert result.wrote is False
    assert result.ok is False
    assert "alpaca 500" in (result.error or "")


def test_dry_run_writes_nothing(tmp_path):
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    fetcher = _FakeFetcher(_CLEAN)

    result = _run(reingest.reingest_ticker(fetcher, store, "CRWD", dry_run=True, auditor=audit_mod))

    assert result.wrote is False
    assert result.residual_signatures == []  # still verified
    assert result.ok is True  # a clean dry-run preview is ok
    assert store.load_prices("CRWD").empty  # nothing written


def test_no_verify_skips_signature_check(tmp_path):
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    fetcher = _FakeFetcher(_STILL_SPLIT)

    result = _run(reingest.reingest_ticker(fetcher, store, "CRWD", verify=False, auditor=audit_mod))

    assert result.residual_signatures is None  # not verified
    assert result.wrote is True
    assert result.ok is True  # nothing to fail on when verification is off


def test_format_report_summary_and_gate():
    ok = reingest.ReingestResult("AAA", rows_fetched=5, wrote=True, residual_signatures=[])
    flagged = reingest.ReingestResult(
        "BBB", rows_fetched=5, wrote=True, residual_signatures=["2026-01-06"]
    )
    report = reingest.format_report([ok, flagged], dry_run=False)
    assert "1/2 ticker(s) repaired cleanly" in report
    assert "exit 1" in report
    # dry-run wording differs.
    assert "would repair" in reingest.format_report([ok], dry_run=True)


def test_fullness_guard_refuses_truncating_fetch(tmp_path):
    """A partial/truncated non-empty fetch must NOT overwrite a longer existing
    series (the panel's data-loss finding): guard on new_rows < existing_rows.
    """
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    # Existing: a full 5-row history.
    store.save_prices("CRWD", _CLEAN)
    assert len(store.load_prices("CRWD")) == 5

    # A truncated fetch (2 rows) — e.g. an upstream pagination/date-range glitch.
    truncated = _frame(["2026-01-07", "2026-01-08"], [102.0, 101.0], [1e6, 1e6])
    result = _run(
        reingest.reingest_ticker(_FakeFetcher(truncated), store, "CRWD", auditor=audit_mod)
    )

    assert result.wrote is False
    assert result.ok is False
    assert result.error is not None and "truncation" in result.error.lower()
    # The full existing series is preserved — the short fetch was refused.
    assert len(store.load_prices("CRWD")) == 5


def test_force_overrides_fullness_guard(tmp_path):
    """--force lets an operator deliberately replace with a shorter series."""
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    store.save_prices("CRWD", _CLEAN)  # 5 rows
    truncated = _frame(["2026-01-07", "2026-01-08"], [102.0, 101.0], [1e6, 1e6])

    result = _run(
        reingest.reingest_ticker(
            _FakeFetcher(truncated), store, "CRWD", force=True, auditor=audit_mod
        )
    )
    assert result.wrote is True
    assert len(store.load_prices("CRWD")) == 2  # deliberate override honored


def test_equal_or_longer_fetch_passes_guard(tmp_path):
    """A same-length or longer full-history re-fetch is the normal repair — allowed."""
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    seed = _frame(["2026-01-07", "2026-01-08"], [102.0, 101.0], [1e6, 1e6])  # 2 rows
    store.save_prices("CRWD", seed)
    result = _run(
        reingest.reingest_ticker(_FakeFetcher(_CLEAN), store, "CRWD", auditor=audit_mod)
    )  # 5 rows
    assert result.wrote is True
    assert len(store.load_prices("CRWD")) == 5


def test_backup_written_before_overwrite(tmp_path):
    """The pre-repair series is backed up before an overwrite so it's recoverable."""
    store = EquityDataStore(data_dir=str(tmp_path / "equities"))
    store.save_prices("CRWD", _CLEAN)
    _run(reingest.reingest_ticker(_FakeFetcher(_CLEAN), store, "CRWD", auditor=audit_mod))
    backups = list((tmp_path / "equities" / "prices").glob("CRWD.parquet.bak.*"))
    assert len(backups) == 1, "an overwrite must leave a .bak sidecar of the prior series"
