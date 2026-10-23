"""scripts/hunt/certify_spec.py: the overnight (c) certificate job, driven through main()."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_weather

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "hunt" / "certify_spec.py"

_spec = importlib.util.spec_from_file_location("hunt_certify_spec", SCRIPT)
assert _spec is not None and _spec.loader is not None
cli = importlib.util.module_from_spec(_spec)
sys.modules["hunt_certify_spec"] = cli
_spec.loader.exec_module(cli)

T = datetime(2026, 10, 22, 23, 0, tzinfo=UTC)


def _ev(event: str, **kw: Any) -> dict[str, Any]:
    base = {"kind": "size", "alpha": 0.0304, "price": 50, "method": "full_b_multinomial"}
    return {"event": event, **base, **kw}


def test_the_progress_log_throttles_reps_and_names_each_check() -> None:
    buf = io.StringIO()
    log = cli.ProgressLog(buf, every=100, clock=lambda: T)
    log(_ev("check_start"))
    for done in (40, 80, 120, 160, 250, 260):
        log({"event": "reps", "kind": "size", "done": done, "total": 260, "near_ties": 1,
             "elapsed_s": done / 10})  # fmt: skip
    log(_ev("check_done", rate=0.03, ok=True, near_ties=1))
    log(_ev("check_cached", rate=0.02))
    lines = buf.getvalue().splitlines()
    assert lines[0] == "2026-10-22T23:00:00+00:00 START size@0.0304 p=50 method=full_b_multinomial"
    reps = [ln for ln in lines if " REPS " in ln]
    assert [ln.split()[5] for ln in reps] == ["120/260", "250/260", "260/260"]  # every 100 + end
    assert "10.00 reps/s eta=0.2 min near_ties=1" in reps[0]
    assert lines[-2].endswith("rate=0.030000 ok=True near_ties=1")
    assert lines[-1].endswith("CACHED size@0.0304 p=50 method=full_b_multinomial rate=0.020000")


def test_main_runs_the_preflight_on_the_workers_and_writes_log_and_json(
    tmp_path, monkeypatch, capsys
) -> None:
    rule = tmp_path / "rules.py"
    rule.write_text("def buy_yes(rows):\n    return []\n")
    spec = {"signal": {"rule_ref": f"{rule}:buy_yes"}, "trade_rule": {"size": 1}}
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    (tmp_path / "card.json").write_text("{}")
    seen: dict[str, Any] = {}
    monkeypatch.setattr(hunt_weather, "train_book", lambda s, p: ("BOOK", {"T": "YES"}))

    def fake_preflight(spec, card, rule, *, train, train_outcomes, cache, slot, rule_ref):
        seen.update(train=train, slot=slot, rule_ref=rule_ref, cache=cache.path,
                    workers=hunt._RUNTIME.workers)  # fmt: skip
        hunt._emit(_ev("check_start"))
        hunt._emit({"event": "reps", "kind": "size", "done": 5, "total": 5, "near_ties": 0,
                    "elapsed_s": 1.0})  # fmt: skip
        check = hunt.SimCheck("size", 0.0304, 1, 5, 0.0, 0.0317, 1, True, 50,
                              hunt.SIZE_METHOD_MULTINOMIAL, 0)  # fmt: skip
        hunt._emit(_ev("check_done", rate=0.0, ok=True, near_ties=0))
        return hunt.Preflight("d" * 64, "f" * 64, slot, hunt.alpha_i(slot), [], [check], None, 563)

    monkeypatch.setattr(hunt, "preflight", fake_preflight)
    argv = ["--spec", str(tmp_path / "spec.json"), "--card", str(tmp_path / "card.json"),
            "--rule", f"{rule}:buy_yes", "--train-sqlite", str(tmp_path / "train.sqlite"),
            "--workers", "3", "--slot", "2", "--cache", str(tmp_path / "cal.json"),
            "--log", str(tmp_path / "logs" / "g1.log"), "--out", str(tmp_path / "o" / "g1.json"),
            "--log-every", "1"]  # fmt: skip
    assert cli.main(argv) == 0
    assert seen == {"train": "BOOK", "slot": 2, "rule_ref": f"{rule}:buy_yes",
                    "cache": tmp_path / "cal.json", "workers": 3}  # fmt: skip
    assert hunt._RUNTIME.workers == 1  # restored after the run
    out = json.loads((tmp_path / "o" / "g1.json").read_text())
    assert out == json.loads(capsys.readouterr().out)
    assert out["n"] == 563 and out["refused"] is None and out["workers"] == 3
    assert out["calibration"][0]["method"] == "full_b_multinomial"
    assert out["calibration"][0]["near_ties"] == 0
    log = (tmp_path / "logs" / "g1.log").read_text().splitlines()
    assert [ln.split()[1] for ln in log] == ["BEGIN", "START", "REPS", "DONE", "END"]


def test_a_refused_preflight_exits_2(tmp_path, monkeypatch) -> None:
    rule = tmp_path / "rules.py"
    rule.write_text("def r(rows):\n    return []\n")
    (tmp_path / "s.json").write_text("{}")
    monkeypatch.setattr(hunt_weather, "train_book", lambda s, p: ("B", {}))
    monkeypatch.setattr(hunt, "preflight", lambda *a, **k: hunt.Preflight(
        "d", "", 1, hunt.alpha_i(1), [], [], "calibration failed: size@0.0304", None))  # fmt: skip
    argv = ["--spec", str(tmp_path / "s.json"), "--card", str(tmp_path / "s.json"),
            "--rule", f"{rule}:r", "--train-sqlite", "x", "--log", str(tmp_path / "l"),
            "--out", str(tmp_path / "o.json")]  # fmt: skip
    assert cli.main(argv) == 2
    assert json.loads((tmp_path / "o.json").read_text())["refused"].startswith("calibration")


def test_a_bad_rule_ref_is_refused_exit_2(tmp_path, capsys) -> None:
    (tmp_path / "s.json").write_text("{}")
    argv = ["--spec", str(tmp_path / "s.json"), "--card", str(tmp_path / "s.json"),
            "--rule", "no_colon", "--train-sqlite", "x", "--log", str(tmp_path / "l"),
            "--out", str(tmp_path / "o.json")]  # fmt: skip
    assert cli.main(argv) == 2
    assert "--rule must be" in json.loads(capsys.readouterr().out)["refused"]


# ── a catalog rule_ref, end to end (the one loader: run_spec.load_rule) ──────────
#
# The overnight job's first real run (2026-10-23) died on its own copy of the loader:
# "module 'sibyl.research.hunt_rules' has no attribute 'band_ttc_side'". A catalog rule is
# bound to the spec's signal.params (hunt_rules.rule_for), which only run_spec.load_rule
# does; certify_spec now calls it. Driven through main() on the W43 fixture sandbox.

CATALOG_REF = "sibyl.research.hunt_rules:band_ttc_side"
WX_CARD = {"window_id": "wx-test", "season_id": "wx-2026",
           "holdout": {"start": "2026-10-22", "end": "2027-03-13"}}  # fmt: skip


def _catalog_files(tmp_path: Path, rule_ref: str = CATALOG_REF) -> list[str]:
    from unit.research.test_hunt import _spec
    from unit.research.test_hunt_rules import G1_PARAMS, _fixture_sandbox

    spec = _spec(
        signal={"kind": "rule_ref", "rule_ref": rule_ref,
                "params": {**G1_PARAMS, "require_two_sided": False}},
        calibration={"price_band": [41, 60], "rho": 0.0, "trades_per_cluster": 1},
        target_effect_c=0.5,
    )  # fmt: skip
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    (tmp_path / "card.json").write_text(json.dumps(WX_CARD))
    return ["--spec", str(tmp_path / "spec.json"), "--card", str(tmp_path / "card.json"),
            "--train-sqlite", str(_fixture_sandbox(tmp_path)),
            "--cache", str(tmp_path / "cal.json"), "--log", str(tmp_path / "c.log"),
            "--out", str(tmp_path / "c.json")]  # fmt: skip


def test_a_catalog_rule_spec_runs_the_certificate_end_to_end(tmp_path, monkeypatch, capsys) -> None:
    """Test-sized (the same two module constants test_hunt_run_spec patches). At 50 reps the
    checks cannot certify, so this pins that the catalog rule is bound and the preflight runs
    every check through the live code, not the verdict."""
    from sibyl.research import hunt_rules
    from unit.research.test_hunt import no_sd_guard

    no_sd_guard(monkeypatch)  # rho 0 cannot model G1: pinned by the test below
    monkeypatch.setattr(hunt, "SIZE_REPS_FLOOR", 50)  # production 2_000
    monkeypatch.setattr(hunt, "VALIDATE_B_NUMERATOR", 100)  # production 10_000
    bound: dict[str, Any] = {}
    real = hunt.preflight

    def spy(spec, card, rule, **kw):
        bound["digest"] = hunt.rule_ast_digest(rule)
        bound["want"] = hunt.rule_ast_digest(hunt_rules.rule_for(spec))
        return real(spec, card, rule, **kw)

    monkeypatch.setattr(hunt, "preflight", spy)
    rc = cli.main([*_catalog_files(tmp_path), "--rule", CATALOG_REF])
    out = json.loads(capsys.readouterr().out)
    assert bound["digest"] == bound["want"]  # the spec's params, bound by rule_for
    assert [c["name"] for c in out["controls"]] == ["a_venue_identity", "b_oracle"]
    assert [c["kind"] for c in out["calibration"]] == [
        "size_smoke", "size", "size", "size", "power"]  # fmt: skip
    assert sorted(c["price"] for c in out["calibration"] if c["kind"] == "size") == [41, 50, 60]
    assert out["refused"] is None or out["refused"].startswith("calibration failed")
    assert rc == (2 if out["refused"] else 0)
    assert out["size_unverified"] is True


def test_the_sd_guard_refuses_g1_at_rho_zero_before_any_calibration(
    tmp_path, monkeypatch, capsys
) -> None:
    """The REAL guard on the W43 fixture sandbox's G1 population at the spec's rho 0.0:
    with no within-cluster correlation the simulated sd is below TRAIN's, so the
    certificate refuses SD_RATIO_UNMODELLED, runs no (c)/(d) check, and the final JSON
    carries both sds and the ratio."""
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: pytest.fail("no calibration"))
    rc = cli.main([*_catalog_files(tmp_path), "--rule", CATALOG_REF])
    out = json.loads(capsys.readouterr().out)
    assert out == json.loads((tmp_path / "c.json").read_text())
    assert rc == 2 and out["refused"].startswith(hunt.SD_RATIO_UNMODELLED)
    assert out["calibration"] == [] and out["n"] is None
    sd = out["sd_ratio"]
    assert sd["rho"] == 0.0 and sd["refused"] is True
    assert sd["ratio"] == sd["sd_sim_c"] / sd["sd_train_c"] < hunt.SD_RATIO_FLOOR


def test_a_rule_that_is_not_the_specs_rule_ref_is_refused_exit_2(tmp_path, capsys) -> None:
    other = "sibyl.research.hunt_rules:tail_geometry_side"
    rc = cli.main([*_catalog_files(tmp_path), "--rule", other])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and "is not the spec's signal.rule_ref" in out["refused"]
    assert json.loads((tmp_path / "c.json").read_text()) == out
