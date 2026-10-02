"""The build CLI driven through main(): needs, then build, on a one-event archive (the real
KXHIGHCHI-26MAY05 legs) with an IEM response file and no NBM files."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_PATH = Path(__file__).resolve().parents[3] / "scripts" / "weather_v4_build.py"
_spec = importlib.util.spec_from_file_location("weather_v4_build", _PATH)
wb = importlib.util.module_from_spec(_spec)
sys.modules["weather_v4_build"] = wb
_spec.loader.exec_module(wb)

FIX = (
    Path(__file__).resolve().parents[2]
    / "unit"
    / "research"
    / "weather_v4"
    / "fixtures"
    / "event_KXHIGHCHI-26MAY05.json"
)


def _archive(tmp_path: Path) -> tuple[Path, Path]:
    archive, iem = tmp_path / "archive", tmp_path / "iem"
    doc = json.loads(FIX.read_text())
    for leg in doc["legs"]:
        t = leg["market"]["ticker"]
        for kind, body in (
            ("markets", leg["market"]),
            ("candles", {"body": leg["candles"]["body"]}),
        ):
            p = archive / "train" / kind / "KXHIGHCHI" / f"{t}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(body))
    iem.mkdir()
    rows = ["station,valid,metar"] + [
        f"MDW,2026-05-05 {h:02d}:53,KMDW 05{h:02d}53Z 00000KT 10SM CLR 12/08 A3001 RMK AO2 T01{h:02d}0078"
        for h in range(6, 15)
    ]
    (iem / "20260505_1500Z.csv").write_text("\n".join(rows) + "\n")
    return archive, iem


def test_needs_lists_exactly_the_cycles_the_features_read(tmp_path, capsys) -> None:
    archive, iem = _archive(tmp_path)
    out = tmp_path / "needs.json"
    assert wb.main(["needs", "--archive", str(archive), "--iem", str(iem), "--out", str(out)]) == 0
    # t_c 15Z -> landed 13Z: NBS walks 13Z, 12Z. The last reading known by 15Z is 13:53Z -> NBH 12Z.
    assert json.loads(out.read_text()) == [
        {"product": "nbh", "cycle": "2026-05-05T12:00Z"},
        {"product": "nbs", "cycle": "2026-05-05T12:00Z"},
        {"product": "nbs", "cycle": "2026-05-05T13:00Z"},
    ]


def test_build_writes_both_files_and_a_label_blind_report(tmp_path) -> None:
    archive, iem = _archive(tmp_path)
    out = tmp_path / "built"
    args = [
        "build",
        "--archive",
        str(archive),
        "--iem",
        str(iem),
        "--nbm",
        str(tmp_path / "nbm"),
        "--out",
        str(out),
    ]
    assert wb.main(args) == 0
    rows = [json.loads(x) for x in (out / "train_prime.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["event"] == "KXHIGHCHI-26MAY05"
    # 2026-05-05 is excluded whole (correction (7)); its own reasons follow.
    assert rows[0]["reasons"] == ["bulletin_not_real_time", "no_txn", "a_unbracketed"]
    assert (out / "test.jsonl").read_text() == ""
    rep = json.loads((out / "build_report.json").read_text())["splits"]
    assert rep["train_prime"]["events"] == 1 and rep["train_prime"]["excluded_primary"] == {
        "bulletin_not_real_time": 1
    }
    assert rep["train_prime"]["a_unbracketed"] == "1 of 1"
    assert rep["train_prime"]["sha256"] == wb._sha(out / "train_prime.jsonl")
    assert rep["test"]["events"] == 0
    assert "result" not in json.dumps(rep)  # the report never carries a label
