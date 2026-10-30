"""scripts/hunt/crypto_train_extract.py: the crypto TRAIN packet's read of gmk's backfill store
(crypto plan step 5a). The driver is executed in-process against a temporary data base laid out
as gmk's (``<base>/<split.train_root>/{markets,candles}/<S>/*.parquet``), with the committed
split; no ssh, no network. Fixture events are synthetic and dated inside TRAIN (2026-06)."""

from __future__ import annotations

import contextlib
import gzip
import importlib.util
import io
import json
import sys
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sibyl.research import crypto_backfill as cb
from sibyl.research import hunt_crypto
from sibyl.research import hunt_crypto_split as hcs

REPO = Path(__file__).resolve().parents[3]


def _load() -> Any:
    name = "hunt_crypto_train_extract"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, REPO / "scripts/hunt/crypto_train_extract.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


tx = _load()
SPLIT = hcs.load_crypto_split()
TE = "2026-06-20"


def _market(event: str, ticker: str, close: str, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {f.name: None for f in cb.MARKET_SCHEMA}
    row.update(series=event.split("-")[0], event_ticker=event, ticker=ticker,
               strike_type="between", close_time=close, open_time=close, result="no",
               raw_json="{}")  # fmt: skip
    row.update(over)
    return row


def _candle(event: str, ticker: str, end: int) -> dict[str, Any]:
    row: dict[str, Any] = {f.name: None for f in cb.CANDLE_SCHEMA}
    row.update(event_ticker=event, ticker=ticker, end_period_ts=end, period_interval=1,
               has_bid=True, has_ask=True)  # fmt: skip
    return row


def _write(path: Path, rows: list[dict[str, Any]], schema: pa.Schema) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)
    return path


def _store(base: Path) -> Path:
    """Two KXBTC events: 26JUN1912 closes in TRAIN, 26JUN2112 after the packet's TE."""
    root = base / SPLIT.train_root
    for ev, close in (("KXBTC-26JUN1912", "2026-06-19T16:00:00Z"),
                      ("KXBTC-26JUN2112", "2026-06-21T16:00:00Z")):  # fmt: skip
        t = f"{ev}-B100000"
        _write(root / "markets" / "KXBTC" / f"{ev}.parquet", [_market(ev, t, close)],
               cb.MARKET_SCHEMA)  # fmt: skip
        _write(root / "candles" / "KXBTC" / f"{ev}.parquet", [_candle(ev, t, 1781884800)],
               cb.CANDLE_SCHEMA)  # fmt: skip
    return root


def _run(base: Path, monkeypatch: pytest.MonkeyPatch, series: str = "KXBTC") -> tuple[int, str]:
    """Execute the driver as gmk would (argv: base train_end series)."""
    monkeypatch.setattr(sys, "argv", ["crypto_train_extract", str(base), TE, series,
                                      tx.determinations_rel()])  # fmt: skip
    out = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out):
        try:
            exec(compile(tx.DRIVER, "crypto_train_extract", "exec"), {"__name__": "__main__"})
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue()


def _lines(text: str) -> dict[str, list[dict[str, Any]]]:
    got: dict[str, list[dict[str, Any]]] = {"M": [], "C": [], "D": [], "S": []}
    for ln in text.splitlines():
        kind, _, body = ln.partition(",")
        got[kind].append(json.loads(body))
    return got


def test_the_driver_checks_every_path_before_reading_and_cuts_rows_after_train_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path)
    checked: list[str] = []
    real = hcs.holdout_path_problem
    read = pq.read_table

    def spy(p: Any, split: Any, *, data_base: Path) -> str | None:
        checked.append(str(p))
        assert data_base == tmp_path
        return real(p, split, data_base=data_base)

    def reading(*a: Any, **k: Any) -> Any:
        assert len(checked) == 4, "a file was opened before every path was checked"
        return read(*a, **k)

    monkeypatch.setattr(hcs, "holdout_path_problem", spy)
    monkeypatch.setattr(pq, "read_table", reading)
    code, out = _run(tmp_path, monkeypatch)
    assert code == 0
    got = _lines(out)
    assert sorted(Path(p).name for p in checked) == ["KXBTC-26JUN1912.parquet",
                                                     "KXBTC-26JUN1912.parquet",
                                                     "KXBTC-26JUN2112.parquet",
                                                     "KXBTC-26JUN2112.parquet"]  # fmt: skip
    assert [m["event_ticker"] for m in got["M"]] == ["KXBTC-26JUN1912"]
    assert [c["event_ticker"] for c in got["C"]] == ["KXBTC-26JUN1912"]
    (s,) = got["S"]
    assert (s["train_end"], s["series"], s["train_root"]) == (TE, ["KXBTC"], str(SPLIT.train_root))
    assert (s["files_markets"], s["files_candles"], s["markets_rows"], s["candles_rows"]) == (
        2, 2, 1, 1)  # fmt: skip
    assert s["rows_after_train_end"] == 1 and s["split_sha256"] == SPLIT.sha256
    assert s["firewall_sha256"] == tx._local_firewall_sha()


def test_a_path_the_firewall_refuses_stops_the_extract_with_nothing_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _store(tmp_path)
    bad = str(root / "candles" / "KXBTC" / "KXBTC-26JUN2112.parquet")
    real = hcs.holdout_path_problem

    def firewall(p: Any, split: Any, *, data_base: Path) -> str | None:
        return "a refused path" if str(p) == bad else real(p, split, data_base=data_base)

    monkeypatch.setattr(hcs, "holdout_path_problem", firewall)
    code, out = _run(tmp_path, monkeypatch)
    assert (code, out) == (3, "")
    assert "REFUSED a refused path" in capsys.readouterr().err


def test_a_path_into_the_forward_backfill_root_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    target = _write(tmp_path / SPLIT.forward_backfill_root / "markets" / "KXBTC" / "x.parquet",
                    [_market("KXBTC-26JUN1912", "KXBTC-26JUN1912-B1", "2026-06-19T16:00:00Z")],
                    cb.MARKET_SCHEMA)  # fmt: skip
    (root / "markets" / "KXBTC" / "KXBTC-26JUN1913.parquet").symlink_to(target)
    code, out = _run(tmp_path, monkeypatch)
    assert (code, out) == (3, "")


def _extract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: Any = None) -> Path:
    _store(tmp_path / "base")
    code, out = _run(tmp_path / "base", monkeypatch)
    assert code == 0
    lines = out.splitlines()
    if edit is not None:
        lines = edit(lines)
    p = tmp_path / "x.jsonl.gz"
    with gzip.open(p, "wt", encoding="utf-8") as fh:
        fh.write("".join(f"{ln}\n" for ln in lines))
    return p


def _s(lines: list[str], **over: Any) -> list[str]:
    s = json.loads(lines[-1][2:])
    s.update(over)
    return [*lines[:-1], "S," + json.dumps(s)]


def test_read_extract_returns_the_checked_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    got = tx.read_extract(_extract(tmp_path, monkeypatch), train_end=TE, series=("KXBTC",))
    assert [m["ticker"] for m in got.markets] == ["KXBTC-26JUN1912-B100000"]
    assert len(got.candles) == 1 and got.summary["markets_rows"] == 1


@pytest.mark.parametrize(
    ("edit", "code"),
    [(lambda ls: _s(ls, split_sha256="0" * 64), "EXTRACT_SPLIT_SKEW"),
     (lambda ls: _s(ls, firewall_sha256="0" * 64), "EXTRACT_FIREWALL_SKEW"),
     (lambda ls: _s(ls, train_end="2026-06-19"), "EXTRACT_TRAIN_END_MISMATCH"),
     (lambda ls: _s(ls, series=["KXETH"]), "EXTRACT_SERIES_MISMATCH"),
     (lambda ls: _s(ls, train_root="data/elsewhere"), "EXTRACT_ROOT_MISMATCH"),
     (lambda ls: _s(ls, markets_rows=2), "EXTRACT_UNREADABLE"),
     (lambda ls: ls[:-1], "EXTRACT_UNREADABLE"),  # torn: no S line
     (lambda ls: [*ls, ls[-1]], "EXTRACT_UNREADABLE"),  # a second S line
     (lambda ls: [*ls[:-1], "M,{", ls[-1]], "EXTRACT_UNREADABLE"),
     (lambda ls: [*ls[:-1], 'X,{"a": 1}', ls[-1]], "EXTRACT_UNREADABLE")],
)  # fmt: skip
def test_read_extract_refuses_an_extract_it_cannot_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: Any, code: str
) -> None:
    with pytest.raises(tx.ExtractRefused) as exc:
        tx.read_extract(_extract(tmp_path, monkeypatch, edit), train_end=TE, series=("KXBTC",))
    assert exc.value.code == code


def test_a_row_outside_train_is_refused_by_the_firewall_never_filtered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def holdout_dated(ls: list[str]) -> list[str]:
        m = json.loads(ls[0][2:])
        m.update(close_time=f"{SPLIT.holdout_start}T16:00:00Z")
        return ["M," + json.dumps(m), *ls[1:]]

    with pytest.raises(hunt_crypto.TrainOnlyRefused) as exc:
        tx.read_extract(_extract(tmp_path, monkeypatch, holdout_dated), train_end=TE,
                        series=("KXBTC",))  # fmt: skip
    assert exc.value.code == "ROW_NOT_TRAIN"


def test_candles_of_an_event_with_no_market_row_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stray(ls: list[str]) -> list[str]:
        c = json.loads(ls[1][2:])
        c.update(event_ticker="KXBTC-26JUN1812")
        return [ls[0], "C," + json.dumps(c), *_s(ls[2:], candles_rows=1)]

    with pytest.raises(tx.ExtractRefused) as exc:
        tx.read_extract(_extract(tmp_path, monkeypatch, stray), train_end=TE, series=("KXBTC",))
    assert exc.value.code == "EXTRACT_STRAY_CANDLES"


def test_the_remote_command_is_gmks_interpreter_over_batch_ssh_running_the_driver() -> None:
    import base64
    import shlex
    import zlib

    argv = tx.remote_argv(TE, ("KXBTC", "KXETH"), "gmk")
    assert argv[:4] == ["ssh", "-o", "BatchMode=yes", "gmk"]
    cmd = shlex.split(argv[4])
    assert cmd[:4] == ["nice", "-n", "19", tx._wx20().REMOTE_PYTHON]
    assert cmd[-4:] == [tx.REMOTE_BASE, TE, "KXBTC,KXETH", "determinations/determinations.jsonl"]
    blob = cmd[5].split("b64decode('")[1].split("')")[0]
    assert zlib.decompress(base64.b64decode(blob)).decode() == tx.DRIVER
    assert tx.remote_argv(TE, ("KXBTC",), None)[0] == "nice"


@pytest.mark.parametrize(
    "args",
    [["--train-end", "2026-06-20", "--series", "KXSOL"],
     ["--train-end", "2026-06-20", "--series", "KXBTC,KXBTC"],
     ["--train-end", str(SPLIT.holdout_start)],
     ["--train-end", "2024-10-24"]],
)  # fmt: skip
def test_main_refuses_bad_arguments_without_running(tmp_path: Path, args: list[str],
                                                    monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr(tx._wx20(), "write_extract", lambda *a, **k: pytest.fail("ran"))
    assert tx.main([*args, "--out", str(tmp_path / "o.gz")]) == 2


def test_main_refuses_an_existing_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tx._wx20(), "write_extract", lambda *a, **k: pytest.fail("ran"))
    out = tmp_path / "o.gz"
    out.write_text("theirs")
    assert tx.main(["--train-end", TE, "--out", str(out)]) == 2 and out.read_text() == "theirs"


def test_read_extract_checks_the_root_by_name_and_never_stats_gmks_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local firewall call gets the split's RELATIVE train_root and this checkout as its
    base: the inode check is the driver's, on gmk."""
    seen: list[tuple[str, Path]] = []
    real = hcs.holdout_path_problem
    p = _extract(tmp_path, monkeypatch)

    def spy(path: Any, split: Any, *, data_base: Path = hcs.REPO_ROOT) -> str | None:
        seen.append((str(path), data_base))
        return real(path, split, data_base=data_base)

    monkeypatch.setattr(hunt_crypto, "holdout_path_problem", spy)
    tx.read_extract(p, train_end=TE, series=("KXBTC",))
    assert seen == [(str(SPLIT.train_root), hcs.REPO_ROOT)]
    assert not any(tx.REMOTE_BASE in s for s, _ in seen)


def _det(ticker: str, **over: Any) -> dict[str, Any]:
    """A TRAIN determination record (crypto_train_determinations.TRAIN_COLUMNS' keys)."""
    from sibyl.research import crypto_train_determinations as ctd

    row: dict[str, Any] = dict.fromkeys(ctd.TRAIN_COLUMNS)
    row.update(requested_ticker=ticker, venue_ticker=ticker, domain="crypto", role=ctd.ROLE,
               split_sha256=SPLIT.sha256, venue_result="no")  # fmt: skip
    row.update(over)
    return row


def _dets(base: Path, text: str) -> Path:
    p = base / SPLIT.train_root / tx.determinations_rel()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_determinations_ship_verbatim_cut_by_train_end_and_series_through_the_path_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path)
    rows = [_det("KXBTC-26JUN1912-B100000"), _det("KXBTC-26JUN2112-B100000"),
            _det("KXETH-26JUN1912-B3000")]  # fmt: skip
    det = _dets(tmp_path, "".join(json.dumps(r) + "\n" for r in rows) + '{"torn')
    checked: list[str] = []
    real = hcs.holdout_path_problem

    def spy(p: Any, split: Any, *, data_base: Path) -> str | None:
        checked.append(str(p))
        return real(p, split, data_base=data_base)

    monkeypatch.setattr(hcs, "holdout_path_problem", spy)
    code, out = _run(tmp_path, monkeypatch)
    assert code == 0 and str(det) in checked and len(checked) == 5
    got = _lines(out)
    assert got["D"] == [rows[0]]  # 26JUN21 is after TE; KXETH is not a series asked
    (s,) = got["S"]
    assert (s["determinations_read"], s["determinations_rows"],
            s["determinations_after_train_end"]) == (3, 1, 1)  # fmt: skip
    assert s["determinations_path"] == "determinations/determinations.jsonl"


def test_no_determinations_file_is_recorded_as_none_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path)
    code, out = _run(tmp_path, monkeypatch)
    (s,) = _lines(out)["S"]
    assert code == 0 and s["determinations_read"] is None and s["determinations_rows"] == 0


def test_a_damaged_determinations_line_refuses_the_extract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path)
    _dets(tmp_path, json.dumps(_det("KXBTC-26JUN1912-B1")) + "\n{not json\n")
    code, out = _run(tmp_path, monkeypatch)
    assert (code, out) == (3, "")


def test_a_determinations_path_into_the_forward_root_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path)
    target = tmp_path / SPLIT.forward_backfill_root / "d.jsonl"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(_det("KXBTC-26JUN1912-B1")) + "\n")
    link = tmp_path / SPLIT.train_root / tx.determinations_rel()
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    code, out = _run(tmp_path, monkeypatch)
    assert (code, out) == (3, "")


def test_read_extract_returns_the_determination_records_and_counts_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dets(tmp_path / "base", json.dumps(_det("KXBTC-26JUN1912-B100000")) + "\n")
    p = _extract(tmp_path, monkeypatch)
    got = tx.read_extract(p, train_end=TE, series=("KXBTC",))
    assert [d["requested_ticker"] for d in got.determinations] == ["KXBTC-26JUN1912-B100000"]
    for edit, code in ((lambda ls: _s(ls, determinations_rows=0), "EXTRACT_UNREADABLE"),
                       (lambda ls: _s(ls, determinations_path="x/y.jsonl"),
                        "EXTRACT_ROOT_MISMATCH")):  # fmt: skip
        with gzip.open(p, "rt") as fh:
            lines = edit(fh.read().splitlines())
        q = tmp_path / f"{code}.gz"
        with gzip.open(q, "wt") as fh:
            fh.write("".join(f"{ln}\n" for ln in lines))
        with pytest.raises(tx.ExtractRefused) as exc:
            tx.read_extract(q, train_end=TE, series=("KXBTC",))
        assert exc.value.code == code
