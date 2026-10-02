"""The fit and the one scoring batch, driven through main() on SYNTHETIC rows (never TEST).

The score binds, BEFORE decoding a TEST row (corrections (8) and (8b)), to: a manifest whose bytes
hash to --confirm-manifest, with the frozen keyset and FROZEN's β; fresh bytecode
(PYTHONPYCACHEPREFIX outside the export, nothing stale); the TEST sha; the scoring files' git
blobs loaded from the frozen export; the uv.lock sha; and an exclusively created output. Here the
"frozen export" is this worktree, so manifests are built from the files the test loaded.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import sys
import time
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
FROZEN = sc.FROZEN_BETA


@pytest.fixture(autouse=True)
def _fresh_bytecode_prefix(tmp_path, monkeypatch):
    prefix = tmp_path / "pyc"
    prefix.mkdir()
    monkeypatch.setattr(sys, "pycache_prefix", str(prefix))


def _rows(month, n_days, start_day=1, split="test", a=None, n=None, per_day=10):
    rows = []
    for d in range(start_day, start_day + n_days):
        for k in range(per_day):
            w = (d + k) % 6
            q = [0.05, 0.10, 0.30, 0.35, 0.15, 0.05]
            legs = [{"result": "yes" if i == w else "no", "bid": 10, "ask": 20} for i in range(6)]
            rows.append({"event": f"EV-{month}-{d}-{k}", "split": split, "day": f"2026-{month:02d}-{d:02d}",
                         "legs": legs, "q": q, "edges": E,
                         "A": math.sin(d + k) if a is None else a, "N": math.cos(d * k) if n is None else n,
                         "floor_f": None, "floor_tenths": True, "excluded": None, "floor_active": False})  # fmt: skip
    return rows


def _write(path: Path, rows: list[dict]) -> str:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(tmp_path: Path, test_sha: str, **override) -> tuple[Path, str]:
    m = {
        "dataset_build_commit": "synthetic",
        "fit_sha256": "0" * 64,
        "train_sha256": "0" * 64,
        "frozen_dir": str(ROOT),
        "test_sha256": test_sha,
        "beta": list(FROZEN),
        "blob_sha": {
            rel: sc.git_blob_sha(locate().resolve()) for rel, locate in sc.BOUND_FILES.items()
        },
        "uv_lock_sha256": hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
    }
    m.update(override)
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(m))
    return p, hashlib.sha256(p.read_bytes()).hexdigest()


def _args(tmp_path, manifest, manifest_sha, confirm, test="test.jsonl", out="r.json"):
    return ["--test", str(tmp_path / test), "--manifest", str(manifest), "--confirm-manifest", manifest_sha,
            "--confirm-unseal", confirm, "--out", str(tmp_path / out)]  # fmt: skip


def _run_ok(tmp_path, rows):
    sha = _write(tmp_path / "test.jsonl", rows)
    m, msha = _manifest(tmp_path, sha)
    assert sc.main(_args(tmp_path, m, msha, sha)) == 0
    return json.loads((tmp_path / "r.json").read_text())


# ---------------------------------------------------------------- the manifest (8b)


def test_the_manifest_must_be_the_confirmed_bytes(tmp_path) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    m, _ = _manifest(tmp_path, sha)
    assert sc.main(_args(tmp_path, m, "0" * 64, sha)) == 1
    assert not (tmp_path / "r.json").exists()


@pytest.mark.parametrize("beta", [(0.10, 0.05), (-0.05, 0.10), (0.1, -0.050001), (1.5, 1.5)])
def test_the_manifest_beta_must_be_frozens(tmp_path, beta) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    m, msha = _manifest(tmp_path, sha, beta=list(beta))
    assert sc.main(_args(tmp_path, m, msha, sha)) == 1
    assert not (tmp_path / "r.json").exists()


@pytest.mark.parametrize("change", ["extra", "missing"])
def test_the_manifest_keyset_is_exact(tmp_path, change) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    m, _ = _manifest(tmp_path, sha)
    doc = json.loads(m.read_text())
    if change == "extra":
        doc["beta_override"] = [1.5, 1.5]
    else:
        del doc["train_sha256"]
    m.write_text(json.dumps(doc))
    assert sc.main(_args(tmp_path, m, hashlib.sha256(m.read_bytes()).hexdigest(), sha)) == 1


# ---------------------------------------------------------------- bytecode (8b)


def test_bytecode_must_be_fresh_and_outside_the_export(tmp_path, monkeypatch) -> None:
    assert sc.check_bytecode(ROOT) is None  # the fixture's empty prefix
    monkeypatch.setattr(sys, "pycache_prefix", None)
    assert "PYTHONPYCACHEPREFIX" in sc.check_bytecode(ROOT)
    monkeypatch.setattr(sys, "pycache_prefix", str(ROOT / "build_pyc"))
    assert "inside the frozen export" in sc.check_bytecode(ROOT)
    stale_dir = tmp_path / "stale"
    stale_dir.mkdir()
    old = stale_dir / "stats.cpython-313.pyc"
    old.write_bytes(b"x")
    then = time.time() - 3600
    os.utime(old, (then, then))
    monkeypatch.setattr(sys, "pycache_prefix", str(stale_dir))
    assert "not fresh" in sc.check_bytecode(ROOT)


def test_main_refuses_without_a_fresh_bytecode_prefix(tmp_path, monkeypatch) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    m, msha = _manifest(tmp_path, sha)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    assert sc.main(_args(tmp_path, m, msha, sha)) == 1


# ---------------------------------------------------------------- the binding (8)


def test_the_score_refuses_a_wrong_or_unconfirmed_test_file(tmp_path) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    m, msha = _manifest(tmp_path, sha)
    assert sc.main(_args(tmp_path, m, msha, "0" * 64)) == 1
    m2, msha2 = _manifest(tmp_path, "f" * 64)
    assert sc.main(_args(tmp_path, m2, msha2, sha)) == 1
    assert not (tmp_path / "r.json").exists()


def test_the_score_refuses_unfrozen_code_or_lock(tmp_path) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    good = json.loads(_manifest(tmp_path, sha)[0].read_text())
    blobs = {**good["blob_sha"], "src/sibyl/research/weather_v4/stats.py": "0" * 40}
    for override in (
        {"blob_sha": blobs},
        {"uv_lock_sha256": "0" * 64},
        {"frozen_dir": str(tmp_path)},
    ):
        m, msha = _manifest(tmp_path, sha, **override)
        assert sc.main(_args(tmp_path, m, msha, sha)) == 1
    assert not (tmp_path / "r.json").exists()


def test_the_score_refuses_code_loaded_outside_the_frozen_export(tmp_path) -> None:
    """A frozen_dir holding the right uv.lock but NOT the loaded modules."""
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    elsewhere = tmp_path / "other_export"
    elsewhere.mkdir()
    (elsewhere / "uv.lock").write_bytes((ROOT / "uv.lock").read_bytes())
    m, msha = _manifest(tmp_path, sha, frozen_dir=str(elsewhere))
    assert sc.main(_args(tmp_path, m, msha, sha)) == 1


def test_binding_happens_before_any_test_row_is_decoded(tmp_path) -> None:
    (tmp_path / "test.jsonl").write_bytes(b"{not json\n")
    sha = hashlib.sha256((tmp_path / "test.jsonl").read_bytes()).hexdigest()
    good = json.loads(_manifest(tmp_path, sha)[0].read_text())
    blobs = {**good["blob_sha"], "src/sibyl/research/weather_v4/members.py": "0" * 40}
    m, msha = _manifest(tmp_path, sha, blob_sha=blobs)
    assert sc.main(_args(tmp_path, m, msha, sha)) == 1  # refused, never decoded
    m, msha = _manifest(tmp_path, sha)
    with pytest.raises(json.JSONDecodeError):  # bound: only then is the garbage decoded
        sc.main(_args(tmp_path, m, msha, sha))


def test_the_score_never_overwrites_its_output(tmp_path) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    (tmp_path / "r.json").write_text("earlier")
    m, msha = _manifest(tmp_path, sha)
    assert sc.main(_args(tmp_path, m, msha, sha)) == 1
    assert (tmp_path / "r.json").read_text() == "earlier"


def test_the_output_is_created_exclusively_even_in_a_race(tmp_path, monkeypatch) -> None:
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    m, msha = _manifest(tmp_path, sha)

    def racer(rows):  # another writer appears after the early check, before the reservation
        (tmp_path / "r.json").write_text("raced")
        return None

    monkeypatch.setattr(sc, "preflight", racer)
    assert sc.main(_args(tmp_path, m, msha, sha)) == 1
    assert (tmp_path / "r.json").read_text() == "raced"


def test_the_preflight_refuses_a_kept_row_without_an_m1_forecast(tmp_path) -> None:
    rows = _rows(8, 3)
    rows[0] = {**rows[0], "q": [0.2, 0.2, 0.2, 0.2, 0.2, 0.0], "floor_f": 100.0}  # nothing survives
    sha = _write(tmp_path / "test.jsonl", rows)
    m, msha = _manifest(tmp_path, sha)
    assert sc.main(_args(tmp_path, m, msha, sha)) == 1
    assert not (tmp_path / "r.json").exists()


# ---------------------------------------------------------------- the run


def test_the_score_runs_on_purpose_and_reports_members_eras_reasons(tmp_path, capsys) -> None:
    rows = _rows(8, 13, 1) + _rows(8, 17, 14)  # 13 N dates + 17 T dates
    rows[0]["legs"][0]["result"] = "yes"  # one event with two "yes" legs
    r = _run_ok(tmp_path, rows)
    assert r["label_not_unique"] == 1 and r["events"] == 299 and r["beta"] == list(FROZEN)
    assert r["dates"] == 30 and set(r["members"]) == {"M1", "M2"}
    assert (
        r["members"]["M1"]["eras"]["N"]["dates"] == 13
        and r["members"]["M1"]["eras"]["T"]["dates"] == 17
    )
    assert r["decision"] == "NO-GO (insufficient sample)"
    assert r["decision_reason"] == "insufficient sample (30 dates, 299 events)"
    assert capsys.readouterr().out.strip() == r["decision_reading"]


def test_main_prints_the_qualified_reading(tmp_path, capsys, monkeypatch) -> None:
    """tau's B1 pin: when the reading differs from the bare decision, the reading is printed."""
    monkeypatch.setattr(sc.st, "member_verdict", lambda boot, cost: "GO-BUILD")
    rows = _rows(8, 30, 1, a=0.0, n=0.0)
    r = _run_ok(tmp_path, rows)
    assert r["decision"] == "GO-BUILD" and r["decision_reading"] != r["decision"]
    assert capsys.readouterr().out.strip() == r["decision_reading"]


def test_a_plain_no_go_carries_each_members_reason(tmp_path) -> None:
    # A floor that kills all but the top cell: both members put all mass where the winner mostly
    # is not, so every member is clearly worse than the market (no float-noise LB > 0).
    rows = [{**r, "floor_f": 100.0} for r in _rows(8, 31, 1, a=0.0, n=0.0)]
    r = _run_ok(tmp_path, rows)
    assert r["decision"] == "NO-GO"
    assert r["members"]["M1"]["reason"] == "gain criterion unmet (LB <= 0)"
    assert r["members"]["M2"]["reason"] == "gain criterion unmet (LB <= 0)"
    assert (
        r["decision_reason"]
        == "M1: gain criterion unmet (LB <= 0); M2: gain criterion unmet (LB <= 0)"
    )


def test_the_sample_floor_applies_to_each_members_own_sample() -> None:
    rows = _rows(8, 30, 1, a=0.0, n=0.0)  # 30 dates, 300 events: the primary meets the floor
    rows[0] = {**rows[0], "A": 10.0, "floor_f": 100.0}  # one event M2 loses at beta (-1.5, 0)
    r = sc.score(rows, (-1.5, 0.0), seed=1, reps=20)
    assert r["members"]["M2"]["events"] == 299 and r["members"]["M2"]["excluded_zero_mass"] == 1
    assert r["members"]["M2"]["verdict"] == "NO-GO"
    assert r["members"]["M2"]["reason"] == "insufficient sample (30 dates, 299 events)"
    assert r["members"]["M1"]["events"] == 300


def test_an_empty_test_file_is_a_clean_no_go(tmp_path) -> None:
    r = _run_ok(tmp_path, [])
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


@pytest.mark.parametrize("era_t", [True, False])
def test_the_era_qualifier_reads_on_the_decision(monkeypatch, era_t) -> None:
    """Correction (4); with (8b), a GO-BUILD member with no era-T sample also reads qualified."""
    rows = _rows(8, 30, 1) if era_t else _rows(8, 13, 1)  # era N only when era_t is False
    monkeypatch.setattr(sc.st, "member_verdict", lambda boot, cost: "GO-BUILD")
    r = sc.score(rows, (0.0, 0.0), seed=1, reps=50)  # gains are 0: era T's mu < 0.010
    assert r["members"]["M1"]["verdict"] == "GO-BUILD"
    assert r["members"]["M1"]["reading"] == "GO-BUILD, not established for the current source"
    assert (r["members"]["M1"]["eras"]["T"] is None) is (not era_t)


# ---------------------------------------------------------------- the fit (8b: H2)


@pytest.mark.parametrize("bad", ["sha", "late", "early", "split"])
def test_the_fit_refuses_anything_but_the_frozen_train_prime_file(tmp_path, bad) -> None:
    rows = _rows(5, 10, 6, split="train_prime")
    if bad == "late":
        rows += _rows(6, 1, 8, split="train_prime")  # 2026-06-08: after TRAIN′
    if bad == "early":
        rows += _rows(5, 1, 4, split="train_prime")  # 2026-05-04: before TRAIN′
    if bad == "split":
        rows[0] = {**rows[0], "split": "test"}
    sha = _write(tmp_path / "train.jsonl", rows)
    expect = "0" * 64 if bad == "sha" else sha
    out = tmp_path / "fit.json"
    assert (
        fit.main(
            ["--train", str(tmp_path / "train.jsonl"), "--out", str(out), "--expect-sha256", expect]
        )
        == 1
    )
    assert not out.exists()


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
    assert r["m2_zero_mass_on_grid"]["of_betas"] == 3721
    assert r["floor_active_kept"] == "0 of 100" and "block length 3" in r["bootstrap"]


def test_the_fit_counts_zero_mass_events_at_the_fitted_beta(tmp_path) -> None:
    warm = _rows(5, 10, 6, split="train_prime", a=2.0, n=0.0)
    for r in warm:
        for i, leg in enumerate(r["legs"]):
            leg["result"] = "yes" if i == 4 else "no"  # a warm anomaly, a warm outcome: beta1 > 0
    cold = {**warm[0], "event": "EV-COLD", "A": -10.0, "floor_f": 100.0}  # empties at beta1 >= 0.3
    sha = _write(tmp_path / "train.jsonl", [*warm, cold])
    out = tmp_path / "fit.json"
    assert (
        fit.main(
            ["--train", str(tmp_path / "train.jsonl"), "--out", str(out), "--expect-sha256", sha]
        )
        == 0
    )
    r = json.loads(out.read_text())
    assert r["beta"][0] >= 0.3 and r["m2_zero_mass_excluded_at_beta"] == 1


def test_icc_and_lag1_by_hand() -> None:
    assert fit.icc([[1.0, 1.0], [3.0, 3.0]]) == pytest.approx(1.0)
    assert fit.icc([[1.0, 3.0], [1.0, 3.0]]) == pytest.approx(-1.0)
    assert fit.lag1([1.0, 2.0, 3.0, 4.0]) == pytest.approx(1.0)
    assert fit.lag1([1.0, -1.0, 1.0, -1.0]) == pytest.approx(-1.0)


def test_the_manifest_writer_produces_exactly_what_the_score_binds_to(tmp_path) -> None:
    mf = _load("weather_v4_manifest")
    sha = _write(tmp_path / "test.jsonl", _rows(8, 3))
    _write(tmp_path / "train.jsonl", _rows(5, 2, 6, split="train_prime"))
    (tmp_path / "fit.json").write_text(json.dumps({"beta": list(FROZEN)}))
    out = tmp_path / "manifest.json"
    args = ["--commit", "abc", "--frozen", str(ROOT), "--test", str(tmp_path / "test.jsonl"),
            "--train", str(tmp_path / "train.jsonl"), "--fit", str(tmp_path / "fit.json"), "--out", str(out)]  # fmt: skip
    assert mf.main(args) == 0 and mf.main(args) == 1  # never overwritten
    raw = out.read_bytes()
    manifest, why = sc.check_manifest(raw, hashlib.sha256(raw).hexdigest())
    assert why is None and set(manifest) == sc.MANIFEST_KEYS
    assert sc.check_binding(manifest, (tmp_path / "test.jsonl").read_bytes(), sha) is None
