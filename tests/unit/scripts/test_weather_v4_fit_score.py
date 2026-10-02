"""The fit and score CLIs driven through main() on SYNTHETIC rows (never TEST): the score's
unseal guard, its outputs, the era rule, and the fit's reports."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest


def _load(name: str):
    path = Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


fit = _load("weather_v4_fit")
sc = _load("weather_v4_score")

E = [70.5, 72.5, 74.5, 76.5, 78.5]


def _rows(month: int, n_days: int, start_day: int = 1) -> list[dict]:
    rows = []
    for d in range(start_day, start_day + n_days):
        for k in range(10):
            w = (d + k) % 6
            q = [0.05, 0.10, 0.30, 0.35, 0.15, 0.05]
            legs = [{"result": "yes" if i == w else "no", "bid": 10, "ask": 20} for i in range(6)]
            rows.append({"day": f"2026-{month:02d}-{d:02d}", "legs": legs, "q": q, "edges": E,
                         "A": math.sin(d + k), "N": math.cos(d * k), "floor_f": None,
                         "floor_tenths": True, "excluded": None, "floor_active": False})  # fmt: skip
    return rows


def test_the_score_refuses_without_the_test_files_own_sha(tmp_path) -> None:
    f = tmp_path / "test.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in _rows(8, 3)))
    args = ["--test", str(f), "--beta", "0", "0", "--out", str(tmp_path / "r.json")]
    assert sc.main([*args, "--confirm-unseal", "0" * 64]) == 1
    assert not (tmp_path / "r.json").exists()


def test_the_score_runs_on_purpose_and_reports_both_members_and_eras(tmp_path) -> None:
    f = tmp_path / "test.jsonl"
    rows = _rows(8, 13, 1) + _rows(8, 17, 14)  # 13 N dates + 17 T dates
    rows[0]["legs"][0]["result"] = "yes"  # one event with two "yes" legs
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    out = tmp_path / "r.json"
    assert (
        sc.main(
            ["--test", str(f), "--beta", "0.5", "-0.25", "--confirm-unseal", sha, "--out", str(out)]
        )
        == 0
    )
    r = json.loads(out.read_text())
    assert r["test_sha256"] == sha and r["label_not_unique"] == 1 and r["events"] == 299
    assert r["dates"] == 30 and set(r["members"]) == {"M1", "M2"}
    assert (
        r["members"]["M1"]["eras"]["N"]["dates"] == 13
        and r["members"]["M1"]["eras"]["T"]["dates"] == 17
    )
    assert r["decision"] == "NO-GO (insufficient sample)"  # 299 events < 300


def test_the_era_rule_downgrades_a_build_whose_t_era_misses_delta_min(monkeypatch) -> None:
    rows = _rows(8, 30, 1)
    monkeypatch.setattr(sc.st, "member_verdict", lambda boot, cost: "GO-BUILD")
    r = sc.score(rows, (0.0, 0.0), seed=1, reps=50)  # gains are 0: era T's mu < 0.010
    assert r["members"]["M1"]["verdict"] == "GO-BUILD, not established for the current source"
    assert (
        r["decision"] == "GO-BUILD"
    )  # the decision keeps its level; the reading carries the caveat


def test_the_fit_reports(tmp_path) -> None:
    f = tmp_path / "train.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in _rows(5, 10, 5)))
    out = tmp_path / "fit.json"
    assert fit.main(["--train", str(f), "--out", str(out)]) == 0
    r = json.loads(out.read_text())
    assert len(r["beta"]) == 2 and r["events"] == 100 and r["dates"] == 10
    assert [c["fold"] for c in r["cv_report_only"]] == [0, 1, 2, 3, 4]
    assert r["floor_active_kept"] == "0 of 100" and "block length 3" in r["bootstrap"]


def test_icc_and_lag1_by_hand() -> None:
    assert fit.icc([[1.0, 1.0], [3.0, 3.0]]) == pytest.approx(1.0)  # all variance between dates
    assert fit.icc([[1.0, 3.0], [1.0, 3.0]]) == pytest.approx(-1.0)  # all within, n0 = 2
    assert fit.lag1([1.0, 2.0, 3.0, 4.0]) == pytest.approx(1.0)
    assert fit.lag1([1.0, -1.0, 1.0, -1.0]) == pytest.approx(-1.0)
