"""The fit and the one scoring batch, driven through main() on SYNTHETIC rows (never TEST).

The score is bound to a frozen manifest (correction (8), H1): the TEST sha, the scoring files'
git blobs loaded from the frozen export, the uv.lock sha, and an --out it never overwrites.
Here the "frozen export" is this worktree, so the manifest is built from the files the test
actually loaded.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


fit = _load("weather_v4_fit")
sc = _load("weather_v4_score")

E = [70.5, 72.5, 74.5, 76.5, 78.5]


def _rows(month: int, n_days: int, start_day: int = 1, split: str = "test") -> list[dict]:
    rows = []
    for d in range(start_day, start_day + n_days):
        for k in range(10):
            w = (d + k) % 6
            q = [0.05, 0.10, 0.30, 0.35, 0.15, 0.05]
            legs = [{"result": "yes" if i == w else "no", "bid": 10, "ask": 20} for i in range(6)]
            rows.append({"event": f"EV-{month}-{d}-{k}", "split": split, "day": f"2026-{month:02d}-{d:02d}",
                         "legs": legs, "q": q, "edges": E, "A": math.sin(d + k), "N": math.cos(d * k),
                         "floor_f": None, "floor_tenths": True, "excluded": None, "floor_active": False})  # fmt: skip
    return rows


def _write(path: Path, rows: list[dict]) -> str:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(tmp_path: Path, test_sha: str, beta=(0.5, -0.25), **override) -> Path:
    m = {
        "frozen_dir": str(ROOT),
        "test_sha256": test_sha,
        "beta": list(beta),
        "blob_sha": {
            rel: sc.git_blob_sha(locate().resolve()) for rel, locate in sc.BOUND_FILES.items()
        },
        "uv_lock_sha256": hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
    }
    m.update(override)
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(m))
    return p


def _score_args(tmp_path, test, manifest, confirm, out="r.json"):
    return [
        "--test",
        str(test),
        "--manifest",
        str(manifest),
        "--confirm-unseal",
        confirm,
        "--out",
        str(tmp_path / out),
    ]


# ---------------------------------------------------------------- the binding (H1)


def test_the_score_refuses_a_wrong_or_unconfirmed_test_file(tmp_path) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    assert (
        sc.main(_score_args(tmp_path, tmp_path / "test.jsonl", _manifest(tmp_path, sha), "0" * 64))
        == 1
    )
    assert (
        sc.main(_score_args(tmp_path, tmp_path / "test.jsonl", _manifest(tmp_path, "f" * 64), sha))
        == 1
    )
    assert not (tmp_path / "r.json").exists()


def test_the_score_refuses_unfrozen_code_or_lock(tmp_path) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    good = json.loads(_manifest(tmp_path, sha).read_text())
    blobs = {**good["blob_sha"], "src/sibyl/research/weather_v4/stats.py": "0" * 40}
    for override in (
        {"blob_sha": blobs},
        {"uv_lock_sha256": "0" * 64},
        {"frozen_dir": str(tmp_path)},
    ):
        m = _manifest(tmp_path, sha, **override)
        assert sc.main(_score_args(tmp_path, tmp_path / "test.jsonl", m, sha)) == 1
    assert not (tmp_path / "r.json").exists()


def test_the_score_never_overwrites_its_output(tmp_path) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    (tmp_path / "r.json").write_text("earlier")
    assert (
        sc.main(_score_args(tmp_path, tmp_path / "test.jsonl", _manifest(tmp_path, sha), sha)) == 1
    )
    assert (tmp_path / "r.json").read_text() == "earlier"


# ---------------------------------------------------------------- the run


def test_the_score_runs_on_purpose_and_reports_members_eras_reasons(tmp_path, capsys) -> None:
    rows = _rows(8, 13, 1) + _rows(8, 17, 14)  # 13 N dates + 17 T dates
    rows[0]["legs"][0]["result"] = "yes"  # one event with two "yes" legs
    sha = _write(tmp_path / "test.jsonl", rows)
    assert (
        sc.main(_score_args(tmp_path, tmp_path / "test.jsonl", _manifest(tmp_path, sha), sha)) == 0
    )
    r = json.loads((tmp_path / "r.json").read_text())
    assert r["test_sha256"] == sha and r["label_not_unique"] == 1 and r["events"] == 299
    assert r["beta"] == [0.5, -0.25]  # from the manifest
    assert r["dates"] == 30 and set(r["members"]) == {"M1", "M2"}
    assert (
        r["members"]["M1"]["eras"]["N"]["dates"] == 13
        and r["members"]["M1"]["eras"]["T"]["dates"] == 17
    )
    assert r["decision"] == "NO-GO (insufficient sample)" and r["decision_reason"].startswith(
        "insufficient"
    )
    assert r["members"]["M2"]["excluded_zero_mass"] == 0 and "reason" in r["members"]["M1"]
    assert capsys.readouterr().out.strip() == r["decision_reading"]


def test_an_empty_test_file_is_a_clean_no_go(tmp_path) -> None:
    sha = _write(tmp_path / "test.jsonl", [])
    assert (
        sc.main(_score_args(tmp_path, tmp_path / "test.jsonl", _manifest(tmp_path, sha), sha)) == 0
    )
    r = json.loads((tmp_path / "r.json").read_text())
    assert (
        r["decision"] == "NO-GO (insufficient sample)" and r["members"]["M2"]["bootstrap"] is None
    )


def test_m2_excludes_and_counts_zero_mass_events_and_m1_keeps_them() -> None:
    rows = _rows(8, 30, 1)
    dead = {**rows[0], "event": "EV-DEAD", "A": 10.0, "floor_f": 100.0}  # top tail alone, s = -15
    r = sc.score([*rows, dead], (-1.5, 0.0), seed=1, reps=20)
    assert r["members"]["M2"]["excluded_zero_mass"] == 1 and r["members"]["M2"]["events"] == len(
        rows
    )
    assert (
        r["members"]["M1"]["excluded_zero_mass"] == 0
        and r["members"]["M1"]["events"] == len(rows) + 1
    )


def test_the_era_qualifier_reads_on_the_decision(monkeypatch) -> None:
    rows = _rows(8, 30, 1)
    monkeypatch.setattr(sc.st, "member_verdict", lambda boot, cost: "GO-BUILD")
    r = sc.score(rows, (0.0, 0.0), seed=1, reps=50)  # gains are 0: era T's mu < 0.010
    assert r["members"]["M1"]["verdict"] == "GO-BUILD"
    assert r["members"]["M1"]["reading"] == "GO-BUILD, not established for the current source"
    assert r["decision"] == "GO-BUILD"
    assert r["decision_reading"] == "GO-BUILD, not established for the current source"


# ---------------------------------------------------------------- the fit (H2)


def test_the_fit_refuses_anything_but_the_frozen_train_prime_file(tmp_path) -> None:
    rows = _rows(5, 10, 6, split="train_prime")
    sha = _write(tmp_path / "train.jsonl", rows)
    out = tmp_path / "fit.json"
    assert (
        fit.main(
            [
                "--train",
                str(tmp_path / "train.jsonl"),
                "--out",
                str(out),
                "--expect-sha256",
                "0" * 64,
            ]
        )
        == 1
    )
    late = _rows(6, 2, 8, split="train_prime")  # 2026-06-08: after TRAIN′
    sha2 = _write(tmp_path / "late.jsonl", rows + late)
    assert (
        fit.main(
            ["--train", str(tmp_path / "late.jsonl"), "--out", str(out), "--expect-sha256", sha2]
        )
        == 1
    )
    tst = _rows(5, 2, 6, split="test")
    sha3 = _write(tmp_path / "split.jsonl", tst)
    assert (
        fit.main(
            ["--train", str(tmp_path / "split.jsonl"), "--out", str(out), "--expect-sha256", sha3]
        )
        == 1
    )
    assert not out.exists()
    assert (
        fit.main(
            ["--train", str(tmp_path / "train.jsonl"), "--out", str(out), "--expect-sha256", sha]
        )
        == 0
    )


def test_the_fit_reports(tmp_path) -> None:
    sha = _write(tmp_path / "train.jsonl", _rows(5, 10, 6, split="train_prime"))
    out = tmp_path / "fit.json"
    assert (
        fit.main(
            ["--train", str(tmp_path / "train.jsonl"), "--out", str(out), "--expect-sha256", sha]
        )
        == 0
    )
    r = json.loads(out.read_text())
    assert len(r["beta"]) == 2 and r["events"] == 100 and r["dates"] == 10
    assert [c["fold"] for c in r["cv_report_only"]] == [0, 1, 2, 3, 4]
    assert r["m2_zero_mass_excluded_at_beta"] == 0 and r["m2_zero_mass_on_grid"]["of_betas"] == 3721
    assert r["floor_active_kept"] == "0 of 100" and "block length 3" in r["bootstrap"]


def test_icc_and_lag1_by_hand() -> None:
    assert fit.icc([[1.0, 1.0], [3.0, 3.0]]) == pytest.approx(1.0)  # all variance between dates
    assert fit.icc([[1.0, 3.0], [1.0, 3.0]]) == pytest.approx(-1.0)  # all within, n0 = 2
    assert fit.lag1([1.0, 2.0, 3.0, 4.0]) == pytest.approx(1.0)
    assert fit.lag1([1.0, -1.0, 1.0, -1.0]) == pytest.approx(-1.0)


def test_the_score_refuses_code_loaded_outside_the_frozen_export(tmp_path) -> None:
    """A frozen_dir holding the right uv.lock but NOT the loaded modules: only the path check
    can refuse this one."""
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    elsewhere = tmp_path / "other_export"
    elsewhere.mkdir()
    (elsewhere / "uv.lock").write_bytes((ROOT / "uv.lock").read_bytes())
    m = _manifest(tmp_path, sha, frozen_dir=str(elsewhere))
    assert sc.main(_score_args(tmp_path, tmp_path / "test.jsonl", m, sha)) == 1
    assert not (tmp_path / "r.json").exists()


def test_the_manifest_writer_produces_exactly_what_the_score_binds_to(tmp_path) -> None:
    mf = _load("weather_v4_manifest")
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    _write(tmp_path / "train.jsonl", _rows(5, 2, 6, split="train_prime"))
    (tmp_path / "fit.json").write_text(json.dumps({"beta": [0.1, -0.05]}))
    out = tmp_path / "manifest.json"
    args = ["--commit", "abc", "--frozen", str(ROOT), "--test", str(tmp_path / "test.jsonl"),
            "--train", str(tmp_path / "train.jsonl"), "--fit", str(tmp_path / "fit.json"), "--out", str(out)]  # fmt: skip
    assert mf.main(args) == 0 and mf.main(args) == 1  # never overwritten
    m = json.loads(out.read_text())
    assert set(m["blob_sha"]) == set(sc.BOUND_FILES) and m["beta"] == [0.1, -0.05]
    assert sc.check_binding(m, (tmp_path / "test.jsonl").read_bytes(), sha) is None
