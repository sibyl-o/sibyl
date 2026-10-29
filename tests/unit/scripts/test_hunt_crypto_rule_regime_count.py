"""scripts/hunt/crypto_rule_regime_count.py: the outcome-blind rule-regime counter tau runs on
gmk against the TRAIN root (tau rulings 2026-10-29).

Every store is a SYNTHETIC tmp-dir fixture in the backfill writer's layout
(``markets/<SERIES>/<EVENT>.parquet``) with invented ladders. The rows carry outcome fields
(``result``, ``expiration_value``, settlement fields, in the columns AND inside ``raw_json``)
with sentinel values, so a leak of any of them into the counter's output or its returned
structures is visible. No real store and no venue data is read.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sibyl.research import hunt_crypto
from sibyl.research import hunt_crypto_split as hcs
from unit.research.test_hunt_crypto import plain_market, plain_rp
from unit.scripts.test_hunt_look_reader import _load

rc = _load("hunt_crypto_rule_regime_count", "crypto_rule_regime_count.py")
SPLIT = hcs.load_crypto_split()
SECRET = "8888877777.66"  # the sentinel outcome value: must never leave the parquet
LEAK_KEYS = ("result", "expiration_value", "settlement_ts", "settlement_value_dollars",
             "settlement_value", "status")  # fmt: skip
TRIM = "the sixty seconds, excluding the highest and lowest 20% of values,"


def _rung_rows(event: str, close: datetime, *, window: str | None = None,
               bad_suffix: str | None = None, series: str = "KXBTC") -> list[dict[str, Any]]:  # fmt: skip
    """A 3-rung ladder (less / between / greater) of ``event`` closing at ``close``: its
    rules text plain, or with ``window`` as its averaging clause; ``bad_suffix`` gets an
    unrecognised clause. Every row and its raw_json carry the SECRET outcome fields."""
    rows = []
    for sfx, st, floor, cap in (("T80000", "less", None, "80000"),
                                ("B80050", "between", "80000", "80099.99"),
                                ("T80099.99", "greater", "80099.99", None)):  # fmt: skip
        ticker = f"{event}-{sfx}"
        w = "the thirty seconds" if sfx == bad_suffix else (window or "the sixty seconds")
        obj = plain_market(ticker, series, st, floor, cap,
                           rules_primary=plain_rp(series, st, floor, cap, window=w))  # fmt: skip
        obj.update({"result": "yes", "expiration_value": SECRET, "settlement_ts": SECRET,
                    "settlement_value_dollars": SECRET, "status": "finalized",
                    "event_ticker": event, "close_time": close.isoformat()})  # fmt: skip
        rows.append({
            "series": series, "event_ticker": event, "ticker": ticker, "strike_type": st,
            "floor_strike": floor, "cap_strike": cap, "result": "yes",
            "expiration_value": SECRET, "settlement_ts": SECRET,
            "settlement_value_dollars": SECRET, "status": "finalized",
            "open_time": close.replace(hour=close.hour - 1).isoformat(),
            "close_time": close.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "raw_json": json.dumps(obj, sort_keys=True),
        })  # fmt: skip
    return rows


def _write(root: Path, event: str, rows: list[dict[str, Any]]) -> Path:
    path = root / "markets" / event.split("-")[0] / f"{event}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path)
    return path


def _store(base: Path) -> Path:
    root = base / SPLIT.train_root
    _write(root, "KXBTC-25MAR0112", _rung_rows("KXBTC-25MAR0112",
                                                datetime(2025, 3, 1, 17, 0, tzinfo=UTC),
                                                window=TRIM))  # pre-start, old text  # fmt: skip
    _write(root, "KXBTC-25APR2723", _rung_rows("KXBTC-25APR2723",
                                                datetime(2025, 4, 28, 3, 59, 59, tzinfo=UTC)))  # fmt: skip
    _write(root, "KXBTC-25APR2800", _rung_rows("KXBTC-25APR2800",
                                                datetime(2025, 4, 28, 4, 0, tzinfo=UTC)))  # fmt: skip
    _write(root, "KXBTC-25JUN0112", _rung_rows("KXBTC-25JUN0112",
                                                datetime(2025, 6, 1, 16, 0, tzinfo=UTC),
                                                window=TRIM))  # fmt: skip
    _write(root, "KXBTC-25JUN0212", _rung_rows("KXBTC-25JUN0212",
                                                datetime(2025, 6, 2, 16, 0, tzinfo=UTC),
                                                bad_suffix="B80050"))  # fmt: skip
    _write(root, "KXETH-25JUN0312", _rung_rows("KXETH-25JUN0312",
                                                datetime(2025, 6, 3, 16, 0, tzinfo=UTC),
                                                series="KXETH"))  # fmt: skip
    return root


def _strings(obj: Any) -> list[str]:
    """Every key and scalar of a nested structure, as text."""
    if isinstance(obj, dict):
        return [s for k, v in obj.items() for s in [str(k), *_strings(v)]]
    if isinstance(obj, (list, tuple)):
        return [s for v in obj for s in _strings(v)]
    return [str(obj)]


def test_the_counts_per_series(tmp_path: Path) -> None:
    root = _store(tmp_path)
    counts = rc.count_root(root, data_base=tmp_path)
    assert counts == {
        "KXBTC": {"pre_start": 2, "plain": 1, "old_regime": 1, "unrecognised": 1, "total": 5},
        "KXETH": {"pre_start": 0, "plain": 1, "old_regime": 0, "unrecognised": 0, "total": 1},
    }
    lines = rc.report_lines(counts)
    assert "KXBTC: old_regime 1 of 3 events closing >= 2025-04-28T00:00:00-04:00" in lines
    assert "KXBTC: unrecognised 1 of 3 events closing >= 2025-04-28T00:00:00-04:00" in lines
    assert "KXBTC: plain 1 of 3 events closing >= 2025-04-28T00:00:00-04:00" in lines
    assert "KXBTC: pre_start 2 of 5 events" in lines
    assert "KXETH: old_regime 0 of 1 events closing >= 2025-04-28T00:00:00-04:00" in lines


def test_the_counter_classifies_exactly_as_build_view(tmp_path: Path) -> None:
    """The projected market object and build_view's decoded raw_json classify alike."""
    for event, close, kw in (("KXBTC-25JUN0112", datetime(2025, 6, 1, 16, tzinfo=UTC),
                              {"window": TRIM}),
                             ("KXBTC-25JUN0212", datetime(2025, 6, 2, 16, tzinfo=UTC),
                              {"bad_suffix": "B80050"}),
                             ("KXBTC-25JUN0312", datetime(2025, 6, 3, 16, tzinfo=UTC), {})):  # fmt: skip
        rows = _rung_rows(event, close, **kw)
        path = _write(tmp_path / SPLIT.train_root, event, rows)
        for got, raw in zip(rc.read_markets_file(path), rows, strict=True):
            full = json.loads(raw["raw_json"])
            assert hunt_crypto.rules_text_class(got["market"], "KXBTC", raw["strike_type"]) == (
                hunt_crypto.rules_text_class(full, "KXBTC", raw["strike_type"])
            )


def test_the_column_and_raw_json_allowlists_are_exact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert rc.ROW_COLUMNS == ("ticker", "event_ticker", "series", "close_time", "strike_type")
    assert rc.READ_COLUMNS == (*rc.ROW_COLUMNS, "raw_json")
    assert rc.RAW_KEYS == ("rules_primary", "rules_secondary", "custom_strike",
                           "settlement_timer_seconds", "price_level_structure")  # fmt: skip
    asked: list[Any] = []
    real = pq.read_table

    def spy(path: Any, *a: Any, **kw: Any) -> Any:
        asked.append(kw.get("columns"))
        return real(path, *a, **kw)

    monkeypatch.setattr(rc.pq, "read_table", spy)
    root = _store(tmp_path)
    rc.count_root(root, data_base=tmp_path)
    assert asked and all(c == list(rc.READ_COLUMNS) for c in asked)
    got = rc.read_markets_file(root / "markets" / "KXBTC" / "KXBTC-25JUN0112.parquet")
    assert all(set(r) == {*rc.ROW_COLUMNS, "market"} for r in got)
    assert all(set(r["market"]) == set(rc.RAW_KEYS) for r in got)


def test_no_outcome_field_reaches_any_output_or_returned_structure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _store(tmp_path)
    path = root / "markets" / "KXBTC" / "KXBTC-25JUN0112.parquet"
    projected = rc.read_markets_file(path)
    raw = {"result": "yes", "expiration_value": SECRET, "settlement_ts": SECRET, "x": 1}
    one = rc.project_raw(json.dumps(raw))
    counts = rc.count_root(root, data_base=tmp_path)
    assert rc.main(["--root", str(root), "--data-base", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    for structure in (projected, one, counts, rc.report_lines(counts)):
        text = _strings(structure)
        assert not any(SECRET in t for t in text), structure
        assert not any(k in LEAK_KEYS for k in text), structure
        assert "raw_json" not in text
    assert one == dict.fromkeys(rc.RAW_KEYS)
    assert SECRET not in out and '"result"' not in out and "expiration_value" not in out
    assert "KXBTC-25JUN0112" not in out  # no ticker, no event: counts only


def test_a_raw_json_that_is_not_an_object_projects_to_nothing() -> None:
    for raw in ("null", "[1]", '"text"', None, "{bad"):
        assert rc.project_raw(raw) == dict.fromkeys(rc.RAW_KEYS)


@pytest.mark.parametrize("event", ["KXBTC-26AUG1012", "KXBTC-26JUN2200", "KXBTC-26OCT2512"])
def test_a_file_dated_in_the_holdout_or_after_train_end_refuses_before_its_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    root = _store(tmp_path)
    _write(root, event, _rung_rows(event, datetime(2025, 6, 4, 16, tzinfo=UTC)))
    read: list[Any] = []
    real = pq.read_table

    def spy(p: Any, *a: Any, **k: Any) -> Any:
        read.append(p)
        return real(p, *a, **k)

    monkeypatch.setattr(rc.pq, "read_table", spy)
    with pytest.raises(hunt_crypto.TrainOnlyRefused) as exc:
        rc.count_root(root, data_base=tmp_path)
    assert exc.value.code == "ROW_NOT_TRAIN"
    assert not any(Path(p).name == f"{event}.parquet" for p in read)


def test_a_train_named_file_with_a_holdout_dated_row_refuses(tmp_path: Path) -> None:
    root = _store(tmp_path)
    rows = _rung_rows("KXBTC-25JUN0412", datetime(2026, 8, 10, 16, tzinfo=UTC))
    _write(root, "KXBTC-25JUN0412", rows)
    with pytest.raises(hunt_crypto.TrainOnlyRefused) as exc:
        rc.count_root(root, data_base=tmp_path)
    assert exc.value.code == "ROW_NOT_TRAIN"


def test_train_end_is_counted_and_holdout_start_is_not(tmp_path: Path) -> None:
    root = _store(tmp_path)
    _write(root, "KXBTC-26JUN2123", _rung_rows("KXBTC-26JUN2123",
                                                datetime(2026, 6, 22, 3, 0, tzinfo=UTC)))  # fmt: skip
    assert rc.count_root(root, data_base=tmp_path)["KXBTC"]["total"] == 6


def test_the_holdout_root_refuses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    hold = tmp_path / SPLIT.holdout_root
    (hold / "markets").mkdir(parents=True)
    with pytest.raises(hunt_crypto.TrainOnlyRefused) as exc:
        rc.count_root(hold, data_base=tmp_path)
    assert exc.value.code == "HOLDOUT_PATH"
    assert rc.main(["--root", str(hold), "--data-base", str(tmp_path)]) == 2
    assert "HOLDOUT_PATH" in capsys.readouterr().err


def test_a_root_without_markets_refuses(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        rc.count_root(tmp_path / "nothing", data_base=tmp_path)


def test_the_script_never_names_the_holdout_root() -> None:
    """Besides the allowlist scan: the script refuses through the split's own guard
    (``hunt_crypto.assert_train_only``), so it needs no holdout name of its own."""
    text = (Path(rc.__file__)).read_text()
    assert "holdout" + "_root" not in text and "crypto" + "_holdout" not in text
    assert "result" not in rc.READ_COLUMNS and "expiration_value" not in rc.RAW_KEYS
