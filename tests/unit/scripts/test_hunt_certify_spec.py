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


def test_a_bad_rule_ref_is_refused() -> None:
    with pytest.raises(SystemExit, match="--rule must be"):
        cli._load_rule("no_colon")
