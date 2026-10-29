"""scripts/hunt/crypto_holdout_exposure_scan.py: the REPO side of the crypto holdout exposure
audit (ADR-032 Amendment 2026-10-29 (c)). Every file here is a SYNTHETIC tmp-dir fixture
carrying sentinel outcome VALUES; the scan must print paths, counts and key names only."""

from __future__ import annotations

import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from unit.scripts.test_hunt_look_reader import _load

sc = _load("hunt_crypto_holdout_exposure_scan", "crypto_holdout_exposure_scan.py")

SECRETS = ("SECRET_OUTCOME_7f3a91", "98765.4321", "4242.4242", "77777.123", "SECRET_CSV_9z")
STRIKE = "B64875"  # a strike: never printed either


def _tree(tmp_path: Path) -> list[str]:
    fx = tmp_path / "tests" / "unit" / "fixtures"
    fx.mkdir(parents=True)
    (fx / "kxbtc_26jul0417.json").write_text(
        json.dumps(
            {
                "markets": [
                    {"ticker": f"KXBTC-26JUL0417-{STRIKE}", "result": SECRETS[0],
                     "expiration_value": SECRETS[1]},
                    {"ticker": "KXBTC-26JUL0417-B65000", "result": "no",
                     "settlement_value": SECRETS[2]},
                    {"ticker": "KXBTC-26JUL1517-B1", "result": "yes"},  # the excluded day
                    {"ticker": "KXBTC-26JUN2117-B1", "result": "yes"},  # TRAIN: not counted
                    {"ticker": "KXETH-26OCT2010-B1", "result": "yes"},  # forward
                ]
            }
        )
    )  # fmt: skip
    (fx / "eth.jsonl").write_text(
        json.dumps({"event_ticker": "KXETH-26OCT1923", "realized_value": SECRETS[3]}) + "\n"
    )
    (fx / "rows.csv").write_text(f"ticker,venue_result\nKXETH-26AUG0110-T1,{SECRETS[4]}\n")
    pq.write_table(
        pa.table({"ticker": ["KXBTC-26SEP0110-B1"], "result": [SECRETS[0]]}),
        fx / "m.parquet",
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "mod.py").write_text('X = "KXBTCD-26AUG0117"\nR = {"result": 1}\n')
    (tmp_path / "src" / "train.py").write_text('X = "KXBTC-25JUL0417-B1 KXBTC-26JUN2117"\n')
    (tmp_path / "src" / "weather.py").write_text('X = "KXHIGHNY-26JUL04-B80"\n')
    return sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())


def test_the_scan_prints_counts_and_key_names_never_a_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _tree(tmp_path)
    for as_json in (False, True):
        argv = ["--root", str(tmp_path), "--paths", *paths] + (["--json"] if as_json else [])
        assert sc.main(argv) == 0
        out = capsys.readouterr().out
        for secret in (*SECRETS, STRIKE, "KXBTC-26JUL0417", "26JUL04"):
            assert secret not in out.replace("kxbtc_26jul0417.json", ""), (as_json, secret)
    rep = json.loads(out)
    by = {f["path"]: f for f in rep["files"]}
    assert sorted(by) == [
        "src/mod.py",
        "tests/unit/fixtures/eth.jsonl",
        "tests/unit/fixtures/kxbtc_26jul0417.json",
        "tests/unit/fixtures/m.parquet",
        "tests/unit/fixtures/rows.csv",
    ]
    main = by["tests/unit/fixtures/kxbtc_26jul0417.json"]
    assert (main["tickers"], main["events"], main["days"]) == (3, 2, 2)
    assert main["excluded_day_tickers"] == 1 and main["name"] is True and main["fixture"]
    assert main["outcome_keys"] == {"expiration_value": 1, "result": 5, "settlement_value": 1}
    assert by["tests/unit/fixtures/eth.jsonl"]["outcome_keys"] == {"realized_value": 1}
    assert by["tests/unit/fixtures/rows.csv"]["outcome_keys"] == {"venue_result": 1}
    pqf = by["tests/unit/fixtures/m.parquet"]
    assert pqf["key_method"] == "parquet_schema" and pqf["outcome_keys"] == {"result": 1}
    assert by["src/mod.py"]["fixture"] is False and by["src/mod.py"]["key_method"] is None
    days = {d["et_day"]: d for d in rep["days"]}
    assert days["2026-07-15"]["excluded"] is True
    assert "2026-06-21" not in days and "2026-10-20" not in days
    assert set(days) == {"2026-07-04", "2026-07-15", "2026-08-01", "2026-09-01", "2026-10-19"}


def test_the_window_edges_both_sides(tmp_path: Path) -> None:
    f = tmp_path / "a.py"
    f.write_text("KXBTC-26JUN2123 KXBTC-26JUN2200 KXETH-26OCT1923 KXETH-26OCT2000")
    rep = sc.report(sc.scan(tmp_path, ["a.py"], sc.load_crypto_split()), sc.load_crypto_split(),
                    head="-")  # fmt: skip
    assert [d["et_day"] for d in rep["days"]] == ["2026-06-22", "2026-10-19"]


def test_a_path_the_split_firewall_refuses_is_skipped_unread(tmp_path: Path) -> None:
    split = sc.load_crypto_split()
    store = tmp_path / split.holdout_root
    store.mkdir(parents=True)
    (store / "x.json").write_text('{"ticker": "KXBTC-26JUL0417-B1", "result": "yes"}')
    rel = (store / "x.json").relative_to(tmp_path).as_posix()
    assert sc.scan(tmp_path, [rel], split) == []


# ── the DB side: the operator's count queries ───────────────────────────────────────────

REPO = Path(__file__).resolve().parents[3]
SQL = REPO / "docs" / "process" / "2026-10-29-crypto-holdout-exposure.sql"
DOC = REPO / "docs" / "process" / "2026-10-29-crypto-holdout-exposure.md"
OUTCOME_COLUMNS = ("outcome", "realized_value", "settled_price_cents", "realized_pnl_cents",
                   "gross_pnl_cents", "expiration_value", "settlement_value", "settle_reason")  # fmt: skip


def _queries() -> list[str]:
    return [ln for ln in SQL.read_text(encoding="utf-8").splitlines() if ln.startswith("SELECT")]


def test_the_queries_are_counts_only_and_fit_the_shell_command() -> None:
    import hashlib
    import re

    qs = _queries()
    assert len(qs) == 5
    doc = DOC.read_text(encoding="utf-8")
    for q in qs:
        assert q.endswith(";") and q.count(";") == 1  # one statement
        assert "'" not in q  # fits inside -c '...'
        assert not re.search(r"(?i)\b(insert|update|delete|drop|alter|create|truncate|grant|"
                             r"copy|into|set)\b", q)  # fmt: skip
        for col in OUTCOME_COLUMNS:
            assert not re.search(rf"\b{col}\b", q), col
        # venue_result is counted as PRESENT only
        assert (
            re.sub(r"venue_result IS NOT NULL AND venue_result <> \$\$\$\$", "", q).count(
                "venue_result"
            )
            == 0
        )
        assert "COUNT(*)" in q
        assert hashlib.sha256(q.encode()).hexdigest() in doc
        assert f"psql -U sibyl -d sibyl -c '{q}'" in doc
    assert "2026-06-22" in qs[0] and "2026-10-20" in qs[0]
