"""scripts/hunt/run_spec.py: the CLI over sibyl.research.hunt, driven through main()."""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from tests.unit.research.test_hunt import _Db

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "hunt" / "run_spec.py"

spec = importlib.util.spec_from_file_location("hunt_run_spec", SCRIPT)
assert spec is not None and spec.loader is not None
cli = importlib.util.module_from_spec(spec)
sys.modules["hunt_run_spec"] = cli
spec.loader.exec_module(cli)

T0 = datetime(2026, 10, 15, 18, 0, tzinfo=UTC)

RULES = """
def buy_yes(rows):
    return [(r.ticker, "YES", 1) for r in rows]


def oracle_from_file(rows):
    import json, os
    truth = json.load(open(os.environ["HUNT_TEST_TRUTH"]))
    out = []
    for r in rows:
        side = truth.get(r.ticker)
        ask, _ = r.quote.ask(side)
        if ask is not None and ask <= 95:
            out.append((r.ticker, side, 1))
    return out
"""


def _write_slice(d: Path, part: str, n: int, seed: int, *, t0: datetime = T0) -> dict[str, str]:
    rng = np.random.default_rng(seed)
    dec, snap, out = [], [], {}
    for i in range(n):
        t = f"{part}{i}"
        ts = t0 + timedelta(hours=i)
        price = int(rng.integers(30, 71))
        dec.append(
            {
                "decision_id": f"{part}d{i}",
                "decision_ts": ts.isoformat(),
                "cluster": f"{part}c{i}",
                "tickers": [t],
            }
        )
        for off in (-5, 1):
            snap.append(
                {
                    "ticker": t,
                    "observed_at": (ts + timedelta(seconds=off)).isoformat(),
                    "yes_bid": price - 1,
                    "yes_ask": price + 1,
                    "yes_bid_size": 5,
                    "yes_ask_size": 5,
                }
            )
        out[t] = "YES" if rng.random() < 0.5 else "NO"
    (d / f"{part}_decisions.jsonl").write_text("\n".join(json.dumps(r) for r in dec))
    (d / f"{part}_snapshots.jsonl").write_text("\n".join(json.dumps(r) for r in snap))
    (d / f"{part}_outcomes.jsonl").write_text(
        "\n".join(json.dumps({"ticker": k, "settled_side": v}) for k, v in out.items())
    )
    return out  # fmt: skip


@pytest.fixture()
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from tests.unit.research.test_hunt import CARD, _spec

    (tmp_path / "rules.py").write_text(RULES)
    (tmp_path / "spec.json").write_text(json.dumps(_spec()))
    (tmp_path / "card.json").write_text(json.dumps(CARD))
    _write_slice(tmp_path, "train", 50, 1, t0=T0 - timedelta(days=30))  # before the holdout
    truth = _write_slice(tmp_path, "holdout", 50, 3)
    train_truth = {
        json.loads(line)["ticker"]: json.loads(line)["settled_side"]
        for line in (tmp_path / "train_outcomes.jsonl").read_text().splitlines()
    }  # fmt: skip
    (tmp_path / "truth.json").write_text(json.dumps({**train_truth, **truth}))
    monkeypatch.setenv("HUNT_TEST_TRUTH", str(tmp_path / "truth.json"))
    return tmp_path


def _args(d: Path, rule: str, *extra: str) -> list[str]:
    base = [
        "--spec", str(d / "spec.json"), "--card", str(d / "card.json"),
        "--rule", f"{d / 'rules.py'}:{rule}", "--cache", str(d / "cache.json"),
    ]  # fmt: skip
    for part in ("train", "holdout"):
        for what in ("decisions", "snapshots", "outcomes"):
            base += [f"--{part}-{what}", str(d / f"{part}_{what}.jsonl")]
    return [*base, *extra]


def test_a_preflight_runs_every_check_and_writes_nothing(files, capsys) -> None:
    """No --validate: the refusals, (a), (b) and the REAL (c)/(d) at slot 1, no database.
    The capped 5¢ target at n=40 has no power: refused at freeze (exit 2)."""
    rc = cli.main(
        _args(files, "buy_yes"), db_factory=lambda: pytest.fail("no db without --validate")
    )
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "preflight" and [c["name"] for c in out["controls"]] == [
        "a_venue_identity",
        "b_oracle",
    ]
    assert [c["kind"] for c in out["calibration"]] == ["size_smoke", "size", "power"]
    size = out["calibration"][1]
    assert (size["reps"], size["b"]) == (65_798, math.ceil(10_000 / out["alpha"]))
    assert size["ok"] is True  # the live test holds its size at alpha_1
    assert rc == 2 and "power" in out["refused"] and out["result"] is None
    assert len(out["digest"]) == 64 and len(out["fingerprint"]) == 64


@pytest.fixture()
def calibrated(monkeypatch):
    from sibyl.research import hunt

    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


def test_validate_freezes_charges_then_reads_and_a_fail_prints_one_bit(
    files, capsys, monkeypatch, calibrated
) -> None:
    db = _Db()
    real = cli.load_outcomes

    def logged(path):
        db.log.append(f"read:{Path(path).name}")
        return real(path)

    monkeypatch.setattr(cli, "load_outcomes", logged)
    rc = cli.main(_args(files, "buy_yes", "--validate"), db_factory=lambda: db)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["result"] == {"pass": False} and out["slot"] == 1
    assert [r["stage"] for r in db.hunt] == ["validate_charge", "validate"]
    # the TRAIN outcomes are read first; the holdout's only after the committed charge
    assert db.log.index("write:validate_charge:INSUFFICIENT") < db.log.index(
        "read:holdout_outcomes.jsonl"
    )


def test_validate_passes_the_oracle(files, capsys, calibrated) -> None:
    rc = cli.main(_args(files, "oracle_from_file", "--validate"), db_factory=_Db)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["result"]["pass"] is True and out["result"]["n_clusters"] == 50


def test_a_refused_freeze_charges_nothing(files, capsys, monkeypatch) -> None:
    from sibyl.research import hunt

    bad = [hunt.SimCheck("size", 0.03, 1, 1, 0.9, 0.03, 1, False)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: bad)
    db = _Db()
    rc = cli.main(_args(files, "buy_yes", "--validate"), db_factory=lambda: db)
    assert rc == 2 and json.loads(capsys.readouterr().out)["refused"]
    # undecidable at freeze: the graveyard row, never a charge
    assert [(r["stage"], r["reason_code"]) for r in db.hunt] == [
        ("freeze", "UNDECIDABLE_AT_FREEZE")
    ]


class _NamedDb:
    def __init__(self, name: str) -> None:
        self.name = name

    def fetch_one_dict(self, sql: str, params: Any = None) -> dict[str, Any]:
        return {"name": self.name}


@pytest.mark.parametrize(
    ("name", "ok"), [("sibyl_gmk_test", True), ("sibyl_gmk", True), ("sibyl", False), ("", False)]
)
def test_validate_writes_only_to_a_dev_database(monkeypatch, name, ok) -> None:
    import sibyl.db as sdb

    monkeypatch.setattr(sdb, "SibylDatabase", lambda: _NamedDb(name))
    if ok:
        assert cli.dev_db().name == name
    else:
        with pytest.raises(SystemExit, match="not a dev copy"):
            cli.dev_db()


def test_validate_needs_the_holdout_files(files) -> None:
    args = [a for a in _args(files, "buy_yes", "--validate") if "holdout" not in a]
    args = [a for i, a in enumerate(args) if not (i and args[i - 1].startswith("--holdout"))]
    with pytest.raises(SystemExit):
        cli.main(args, db_factory=_Db)


def test_a_timestamp_without_a_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="zone"):
        cli._ts("2026-10-15T18:00:00")


def test_the_operator_opens_a_season_from_the_cli(capsys) -> None:
    db = _Db(season=None)
    argv = ["--open-season", "wx-2099", "--domain", "weather", "--clock-end", "2099-12-31",
            "--opened-by", "operator"]  # fmt: skip
    assert cli.main(argv, db_factory=lambda: db) == 0
    assert json.loads(capsys.readouterr().out) == {
        "mode": "open_season",
        "season": "wx-2099",
        "clock_end": "2099-12-31",
    }
    assert cli.main(argv, db_factory=lambda: db) == 2  # one at a time
    assert "one at a time" in json.loads(capsys.readouterr().out)["refused"]
