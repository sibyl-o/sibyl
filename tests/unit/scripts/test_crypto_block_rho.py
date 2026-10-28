"""scripts/hunt/crypto_block_rho.py: TRAIN-only, driven through ``main()`` over a tmp store
written with the backfill's own schemas. A holdout-dated row, a file resolving outside the
TRAIN root and an outcome-selected file each refuse the whole run before any report."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sibyl.research.crypto_backfill import CANDLE_SCHEMA, MARKET_SCHEMA
from sibyl.research.hunt_clusters import ET
from sibyl.research.hunt_crypto_split import load_crypto_split

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "crypto_block_rho", REPO / "scripts" / "hunt" / "crypto_block_rho.py"
)
assert _spec is not None and _spec.loader is not None
cbr = importlib.util.module_from_spec(_spec)
sys.modules["crypto_block_rho"] = cbr
_spec.loader.exec_module(cbr)

SPLIT = load_crypto_split()


def _write_event(base: Path, close_et: datetime, *, series: str = "KXBTC", win: int = 1,
                 rule: str = "prior_anchor_band") -> str:  # fmt: skip
    """One 3-rung hourly event under the TRAIN root, with a candle per rung at the lead."""
    event = f"{series}-{close_et:%y%b%d%H}".upper()
    close = close_et.astimezone(ET)
    close_s = close.isoformat()
    lead = int(close.timestamp()) - 1800
    markets, candles = [], []
    for i in range(3):
        lo = 100000 + 100 * i
        tk = f"{event}-B{lo}"
        markets.append({"series": series, "event_ticker": event, "ticker": tk,
                        "strike_type": "between", "floor_strike": str(lo),
                        "cap_strike": f"{lo + 99}.99", "result": "yes" if i == win else "no",
                        "close_time": close_s, "selection_rule": rule})  # fmt: skip
        candles.append({"event_ticker": event, "ticker": tk, "end_period_ts": lead,
                        "period_interval": 1, "yes_bid_close_dollars": "0.3000",
                        "yes_ask_close_dollars": "0.3200", "has_bid": True,
                        "has_ask": True})  # fmt: skip
    root = base / SPLIT.train_root
    for sub, rows, schema in (("markets", markets, MARKET_SCHEMA),
                              ("candles", candles, CANDLE_SCHEMA)):  # fmt: skip
        path = root / sub / series / f"{event}.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)
    return event


def _week(base: Path, last_day: datetime) -> None:
    for d in range(7):
        for h in (9, 10, 11, 12):
            for s in ("KXBTC", "KXETH"):
                _write_event(base, (last_day - timedelta(days=d)).replace(hour=h), series=s,
                             win=(d + h) % 3)  # fmt: skip


LAST_TRAIN = datetime(2026, 6, 21, 0, tzinfo=ET)


def _run(base: Path, out: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    rc = cbr.main(["--data-base", str(base), "--out", str(out)])
    cap = capsys.readouterr()
    return rc, cap.out + cap.err


def test_a_train_week_writes_the_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _week(tmp_path, LAST_TRAIN)
    # the last TRAIN hour: 23:00 EDT on train_end (03:00Z the next UTC day) is TRAIN
    _write_event(tmp_path, LAST_TRAIN.replace(hour=23))
    out = tmp_path / "report" / "rho.json"
    rc, text = _run(tmp_path, out, capsys)
    assert rc == cbr.EXIT_UNCERTIFIED, text
    rep = json.loads(out.read_text())
    assert rep["split_sha256"] == SPLIT.sha256 and rep["inputs"]["market_files"] == 57
    assert rep["census"] == {"used": 57}
    assert rep["n_events"] == {"KXBTC": 29, "KXETH": 28}
    # 7 days is far below MIN_DAYS: NOT certified, and no fallback L
    assert (rep["status"], rep["l_star"], rep["certified"]) == (
        "UNCERTIFIED_CROSS_DAY",
        None,
        False,
    )
    assert "UNCERTIFIED_CROSS_DAY: L* = None" in text


def test_a_holdout_dated_row_refuses_the_whole_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _week(tmp_path, LAST_TRAIN)
    event = _write_event(tmp_path, datetime(2026, 6, 22, 0, tzinfo=ET))  # holdout_start 00:00
    out = tmp_path / "rho.json"
    rc, text = _run(tmp_path, out, capsys)
    assert rc == cbr.EXIT_REFUSED and not out.exists()
    assert event in text and "2026-06-22" in text and "holdout" in text


def test_the_bound_is_the_et_date_not_the_utc_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """01:00 EDT on holdout_start is still 2026-06-22 05:00Z, but 23:00 EDT on train_end is
    2026-06-22 03:00Z: a UTC date would refuse TRAIN's last hour and misdate the holdout."""
    _week(tmp_path, LAST_TRAIN)
    _write_event(tmp_path, LAST_TRAIN.replace(hour=23), series="KXETH")
    assert _run(tmp_path, tmp_path / "a.json", capsys)[0] == cbr.EXIT_UNCERTIFIED  # read
    _write_event(tmp_path, datetime(2026, 6, 22, 1, tzinfo=ET), series="KXETH")
    assert _run(tmp_path, tmp_path / "b.json", capsys)[0] == cbr.EXIT_REFUSED


def test_a_file_resolving_outside_the_train_root_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, other = tmp_path / "base", tmp_path / "elsewhere"
    _week(base, LAST_TRAIN)
    event = _write_event(other, LAST_TRAIN.replace(hour=5))
    src = other / SPLIT.train_root / "markets" / "KXBTC" / f"{event}.parquet"
    (base / SPLIT.train_root / "markets" / "KXBTC" / f"{event}.parquet").symlink_to(src)
    out = tmp_path / "rho.json"
    rc, text = _run(base, out, capsys)
    assert rc == cbr.EXIT_REFUSED and not out.exists() and "outside the TRAIN root" in text


def test_a_candle_file_resolving_outside_the_train_root_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, other = tmp_path / "base", tmp_path / "elsewhere"
    _week(base, LAST_TRAIN)
    event = _write_event(base, LAST_TRAIN.replace(hour=5))
    _write_event(other, LAST_TRAIN.replace(hour=5))
    rel = Path("candles") / "KXBTC" / f"{event}.parquet"
    (base / SPLIT.train_root / rel).unlink()
    (base / SPLIT.train_root / rel).symlink_to(other / SPLIT.train_root / rel)
    rc, text = _run(base, tmp_path / "rho.json", capsys)
    assert rc == cbr.EXIT_REFUSED and "outside the TRAIN root" in text


def test_an_outcome_selected_file_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _week(tmp_path, LAST_TRAIN)
    _write_event(tmp_path, LAST_TRAIN.replace(hour=5), rule="outcome_selected_v1")
    rc, text = _run(tmp_path, tmp_path / "rho.json", capsys)
    assert rc == cbr.EXIT_REFUSED and "not outcome-blind" in text


def test_an_empty_or_missing_train_root_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, tmp_path / "x.json", capsys)[0] == cbr.EXIT_REFUSED
    (tmp_path / SPLIT.train_root).mkdir(parents=True)
    rc, text = _run(tmp_path, tmp_path / "x.json", capsys)
    assert rc == cbr.EXIT_REFUSED and "no usable TRAIN events" in text


def test_the_script_never_names_the_holdout_root() -> None:
    """Besides the allowlist scan: the guard is an ALLOWLIST of the TRAIN root, so this
    script needs no other root's name."""
    text = (REPO / "scripts" / "hunt" / "crypto_block_rho.py").read_text()
    assert "holdout" + "_root" not in text and str(SPLIT.train_root) not in text
