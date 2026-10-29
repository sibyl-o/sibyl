"""scripts/hunt/run_spec.py: the CLI over sibyl.research.hunt, driven through main()."""

from __future__ import annotations

import importlib.util
import json
import logging
import math
import sys
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from sibyl.research import hunt
from unit.research.test_hunt import (
    _SHAPE,
    CARD,
    FWD_CARD,
    SHAPES,
    _book,
    _Db,
    _dom,
    _spec,
    no_sd_guard,
)

#: The real guard, before any fixture stubs it.
REAL_SD_GUARD = hunt.sd_guard
#: The real rule check, before the autouse fixture stubs it.
REAL_RULE_REF_PROBLEM = __import__("sibyl.research.hunt_forward", fromlist=["x"]).rule_ref_problem


@pytest.fixture(autouse=True)
def _bundles_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Registration bundles go to the test's tmp dir, never the repo's data/hunt/forward;
    the rule check is the real one only where a test says so (these CLI tests' rules are
    tmp files, which the daily look could never run)."""
    from sibyl.research import hunt_forward as hf

    out = tmp_path / "bundles"
    monkeypatch.setattr(hf, "BUNDLE_DIR", out)
    monkeypatch.setattr(hf, "rule_ref_problem", lambda ref, **k: None)
    return out


@pytest.fixture(autouse=True)
def _sd_guard_not_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    """These CLI tests run on synthetic TRAIN slices the one-price simulation cannot model
    (test_hunt.no_sd_guard); the guard's own CLI output is pinned in
    test_a_preflight_prints_the_sd_ratio_and_refuses_before_any_calibration."""
    no_sd_guard(monkeypatch)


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


def crash_on_holdout(rows):
    if rows and rows[0].decision_ts.month == 10:
        raise RuntimeError("an empty filter")
    return [(r.ticker, "YES", 1) for r in rows]
"""


def _write_slice(
    d: Path, part: str, n: int, seed: int, *, t0: datetime = T0, edge: bool = False
) -> dict[str, str]:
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
        coin = "YES" if rng.random() < 0.5 else "NO"
        out[t] = "YES" if edge else coin  # TRAIN carries an edge for buying YES (ADR-032 §6)
    (d / f"{part}_decisions.jsonl").write_text("\n".join(json.dumps(r) for r in dec))
    (d / f"{part}_snapshots.jsonl").write_text("\n".join(json.dumps(r) for r in snap))
    (d / f"{part}_outcomes.jsonl").write_text(
        "\n".join(json.dumps({"ticker": k, "settled_side": v}) for k, v in out.items())
    )
    return out  # fmt: skip


def _make_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from unit.research.test_hunt import CARD, _spec

    (tmp_path / "rules.py").write_text(RULES)
    (tmp_path / "spec.json").write_text(json.dumps(_spec()))
    (tmp_path / "card.json").write_text(json.dumps(CARD))
    _write_slice(
        tmp_path, "train", 50, 1, t0=T0 - timedelta(days=30), edge=True
    )  # before the holdout
    truth = _write_slice(tmp_path, "holdout", 50, 3)
    train_truth = {
        json.loads(line)["ticker"]: json.loads(line)["settled_side"]
        for line in (tmp_path / "train_outcomes.jsonl").read_text().splitlines()
    }  # fmt: skip
    (tmp_path / "truth.json").write_text(json.dumps({**train_truth, **truth}))
    monkeypatch.setenv("HUNT_TEST_TRUTH", str(tmp_path / "truth.json"))
    return tmp_path


@pytest.fixture(params=SHAPES)
def files(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The CLI's files in each canonical shape (PLAN §20): weather's trigger-quote,
    size-unverified fill and NFL's sized next-snapshot fill. The spec, the ledger seeds
    (``_Db``) and the keys follow the shape."""
    _SHAPE["domain"] = request.param
    try:
        yield _make_files(tmp_path, monkeypatch)
    finally:
        _SHAPE["domain"] = "weather"


@pytest.fixture()
def wx_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The CLI's files in weather's shape only."""
    return _make_files(tmp_path, monkeypatch)


def _args(d: Path, rule: str, *extra: str) -> list[str]:
    """The CLI's argv, with the spec declaring the rule it is run with (``signal.rule_ref``)."""
    ref = f"{d / 'rules.py'}:{rule}"
    spec_ = json.loads((d / "spec.json").read_text())
    spec_["signal"] = {**spec_["signal"], "rule_ref": ref}
    (d / "spec.json").write_text(json.dumps(spec_))
    base = [
        "--spec", str(d / "spec.json"), "--card", str(d / "card.json"),
        "--rule", f"{d / 'rules.py'}:{rule}", "--cache", str(d / "cache.json"),
        "--ledger", "dev",  # every write names its ledger (a preflight ignores it)
    ]  # fmt: skip
    for part in ("train", "holdout"):
        for what in ("decisions", "snapshots", "outcomes"):
            base += [f"--{part}-{what}", str(d / f"{part}_{what}.jsonl")]
    return [*base, *extra]


def test_a_preflight_runs_every_check_and_writes_nothing(files, capsys, monkeypatch) -> None:
    """No --validate: the refusals, (a), (b) and the REAL (c)/(d) at slot 1, no database.
    The capped 5¢ target at n=40 has no power: refused at freeze (exit 2).

    Test-sized simulation: at the production constants this ran ~9.5s at -n 0 on an M4
    (138 bootstraps at B ~ 329k plus ~238k simulated reps) and hit the 60s pytest-timeout
    under CI load (PR #2622, non-domains-1). The two module constants that size (c) are
    patched HERE, so preflight still runs every check through the live code at whatever
    the module says (no caller knob: ADR-032 A7); their production values are pinned by
    ``test_resample_counts`` in tests/unit/research/test_hunt.py. The bootstrap-t's size
    checks run on counts (PLAN §20), which draw every rep's B afresh (no multiset memo), so
    the constants are a fortieth and a hundredth (at a tenth: ~80s)."""
    monkeypatch.setattr(hunt, "SIZE_REPS_FLOOR", 50)  # production 2_000
    monkeypatch.setattr(hunt, "VALIDATE_B_NUMERATOR", 100)  # production 10_000
    rc = cli.main(
        _args(files, "buy_yes"), db_factory=lambda: pytest.fail("no db without --validate")
    )
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "preflight" and [c["name"] for c in out["controls"]] == [
        "a_venue_identity",
        "b_oracle",
    ]
    assert out["alpha"] == hunt.alpha_i(1)  # slot 1 (at production, reps = 65_798)
    kinds = [c["kind"] for c in out["calibration"]]
    assert kinds == ["size_smoke", "size", "size", "size", "power"]
    sizes = [c for c in out["calibration"] if c["kind"] == "size"]
    assert sorted(c["price"] for c in sizes) == [30, 51, 72]  # band low, mid and high
    for size in sizes:
        # the module's reps and B, read at call time: a caller-side shrink would differ
        assert (size["reps"], size["b"]) == (
            math.ceil(50 / out["alpha"]),
            math.ceil(100 / out["alpha"]),
        )
        assert size["method"] == "full_b_multinomial"
        assert size["ok"] is True  # the live test holds its size at alpha_1, at each price
    assert rc == 2 and "power" in out["refused"] and out["result"] is None
    assert len(out["digest"]) == 64 and len(out["fingerprint"]) == 64


def test_a_preflight_prints_the_sd_ratio_and_refuses_before_any_calibration(
    files, capsys, monkeypatch
) -> None:
    """The REAL guard: this TRAIN slice (every ticker settled YES, asks spread) is not a
    population the one-price simulation models, so preflight refuses
    SD_RATIO_UNMODELLED, runs no (c)/(d) check, and prints both sds and the ratio."""
    monkeypatch.setattr(hunt, "sd_guard", REAL_SD_GUARD)
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: pytest.fail("no calibration"))
    rc = cli.main(_args(files, "buy_yes"), db_factory=lambda: pytest.fail("no db"))
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["refused"].startswith(hunt.SD_RATIO_UNMODELLED)
    assert out["calibration"] == [] and out["n"] is None
    sd = out["sd_ratio"]
    assert sd["refused"] is True and sd["floor"] == hunt.SD_RATIO_FLOOR
    assert sd["ratio"] == sd["sd_sim_c"] / sd["sd_train_c"] < hunt.SD_RATIO_FLOOR
    assert (sd["seed"], sd["clusters"]) == (hunt.SD_GUARD_SEED, hunt.SD_GUARD_CLUSTERS)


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
    assert rc == 0 and out["result"] == {"pass": False}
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
    ("name", "ok"),
    [
        ("sibyl_gmk_test", True),
        ("sibyl_gmk", True),
        ("sibyl_gmk_canary", True),
        ("sibyl", False),
        ("", False),
    ],  # fmt: skip
)
def test_validate_writes_only_to_a_dev_database(monkeypatch, name, ok) -> None:
    import sibyl.db as sdb

    monkeypatch.setattr(sdb, "SibylDatabase",
                        type("F", (), {"from_env": staticmethod(lambda: _NamedDb(name))}))  # fmt: skip
    if ok:
        assert cli.dev_db().name == name
    else:
        with pytest.raises(SystemExit, match="not a dev copy"):
            cli.dev_db()


def _env_db(monkeypatch: pytest.MonkeyPatch, name: str, port: str = "5433") -> None:
    """The dev convention (DB_NAME is exported and wins over .env): the env names the
    copy; the real SibylDatabase.from_env builds it, and its current_database() is the
    name it was configured with (no connection is made)."""
    import sibyl.db as sdb

    monkeypatch.setenv("DB_HOST", "127.0.0.1")
    monkeypatch.setenv("DB_PORT", port)
    monkeypatch.setenv("DB_NAME", name)
    monkeypatch.setattr(sdb.SibylDatabase, "fetch_one_dict",
                        lambda self, sql, params=None: {"name": self.config.dbname})  # fmt: skip


def test_the_dev_ledger_is_the_copy_the_environment_names(monkeypatch) -> None:
    """The canary's bug: dev_db() built SibylDatabase() from the config DEFAULTS (5432,
    'sibyl'), so DB_NAME=sibyl_gmk_test reached a stray host postgres, not the container."""
    _env_db(monkeypatch, "sibyl_gmk_test")
    c = cli.dev_db().config
    assert (c.host, c.port, c.dbname) == ("127.0.0.1", 5433, "sibyl_gmk_test")


def test_an_environment_naming_a_non_dev_database_is_refused(monkeypatch) -> None:
    _env_db(monkeypatch, "sibyl", port="5432")
    with pytest.raises(SystemExit, match="'sibyl' is not a dev copy"):
        cli.dev_db()


def test_a_dev_write_goes_to_the_copy_the_environment_names(monkeypatch, capsys) -> None:
    """Driven through main(), with no db_factory: the ledger --open-season writes to is the
    env's copy."""
    from types import SimpleNamespace

    _env_db(monkeypatch, "sibyl_gmk_test")
    seen: list[Any] = []
    monkeypatch.setattr(hunt, "open_season", lambda db, **kw: seen.append(db.config)
                        or SimpleNamespace(season=kw["season"], clock_end=None))  # fmt: skip
    assert cli.main(["--open-season", "wx-fwd", "--domain", "weather", "--opened-by", "dro",
                     "--ledger", "dev"]) == 0  # fmt: skip
    assert [(c.port, c.dbname) for c in seen] == [(5433, "sibyl_gmk_test")]
    _env_db(monkeypatch, "sibyl", port="5432")
    with pytest.raises(SystemExit, match="not a dev copy"):
        cli.main(["--open-season", "wx-fwd", "--domain", "weather", "--opened-by", "dro",
                  "--ledger", "dev"])  # fmt: skip
    assert len(seen) == 1  # the refused copy got nothing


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
            "--opened-by", "operator", "--ledger", "dev"]  # fmt: skip
    assert cli.main(argv, db_factory=lambda: db) == 0
    assert json.loads(capsys.readouterr().out) == {
        "mode": "open_season",
        "season": "wx-2099",
        "clock_end": "2099-12-31",
    }
    assert cli.main(argv, db_factory=lambda: db) == 2  # one at a time
    assert "one at a time" in json.loads(capsys.readouterr().out)["refused"]


# ── #2621 panel round 1 ────────────────────────────────────────────────────────


def test_a_validate_prints_the_pass_bit_and_identity_only(files, capsys, calibrated) -> None:
    """A16 (§4): stdout on a validate is {mode, digest, fingerprint, result}: no slot, alpha,
    n, controls or calibration beside a non-PASS."""
    rc = cli.main(_args(files, "buy_yes", "--validate"), db_factory=_Db)
    out = json.loads(capsys.readouterr().out)
    # weather's spec also names its declared fill mode, a spec property (PLAN §20); the
    # sized NFL shape prints exactly the four
    extra = {"size_unverified"} if _dom() == "weather" else set()
    assert rc == 0 and set(out) == {"mode", "digest", "fingerprint", "result", *extra}
    assert out["result"] == {"pass": False}


def test_E9_a_malformed_holdout_after_the_charge_is_the_one_bit(files, capsys, calibrated) -> None:
    """A12: the holdout is built inside the look, so a crash loading it is the one non-PASS
    row, never a stranded charge."""
    (files / "holdout_decisions.jsonl").write_text(
        json.dumps(
            {"decision_id": "x", "decision_ts": "2026-10-15T18:00:00+00:00", "tickers": ["A"]}
        )
    )  # no "cluster"
    db = _Db()
    rc = cli.main(_args(files, "buy_yes", "--validate"), db_factory=lambda: db)
    assert rc == 0 and json.loads(capsys.readouterr().out)["result"] == {"pass": False}
    assert [(r["stage"], r["reason_code"]) for r in db.hunt] == [
        ("validate_charge", "BUDGET_CHARGED_PRE_READ"), ("validate", "HUNT_NON_PASS"),
    ]  # fmt: skip


def test_a_charged_unread_look_resumes_from_its_committed_charge(files, capsys, calibrated) -> None:
    """A12 (ii): a charge whose look never ran (the process died) is resumed by the next
    run from the committed charge, never refused forever as "already charged"."""
    args = _args(files, "buy_yes", "--validate")
    ref = f"{files / 'rules.py'}:buy_yes"
    db = _Db()
    hunt.freeze(
        json.loads((files / "spec.json").read_text()), json.loads((files / "card.json").read_text()),
        cli.load_rule(ref),
        train=cli.load_book(files / "train_decisions.jsonl", files / "train_snapshots.jsonl"),
        train_outcomes=cli.load_outcomes(files / "train_outcomes.jsonl"), db=db, cache=None,
        rule_ref=ref,
    )  # fmt: skip
    assert [r["stage"] for r in db.hunt] == ["validate_charge"]  # ...and then it died
    rc = cli.main(args, db_factory=lambda: db)
    assert rc == 0 and json.loads(capsys.readouterr().out)["result"] == {"pass": False}
    assert [r["stage"] for r in db.hunt] == ["validate_charge", "validate"]
    assert cli.main(args, db_factory=lambda: db) == 2  # and then one look: refused
    assert "one look" in json.loads(capsys.readouterr().out)["refused"]


def test_E18_a_crash_after_the_charge_leaks_nothing_beside_the_row(
    files, capsys, calibrated, caplog
) -> None:
    """A13: a rule that raises only on the holdout writes the same row as a plain FAIL and
    prints nothing else (no data-dependent warning on stderr or in the log)."""
    rows = {}
    for rule in ("buy_yes", "crash_on_holdout"):
        db = _Db()
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="sibyl.research.hunt"):
            rc = cli.main(_args(files, rule, "--validate"), db_factory=lambda: db)
        cap = capsys.readouterr()
        assert rc == 0 and json.loads(cap.out)["result"] == {"pass": False}
        hunt_logs = [r for r in caplog.records if r.name.startswith("sibyl.research")]
        assert cap.err == "" and hunt_logs == [], rule
        rows[rule] = [(r["stage"], r["outcome"], r["reason_code"], sorted(json.loads(r["reason_detail"])))
                      for r in db.hunt]  # fmt: skip
    assert rows["buy_yes"] == rows["crash_on_holdout"]


def test_the_operator_opens_a_window_from_the_cli(capsys) -> None:
    db = _Db(window=None)
    argv = ["--open-window", "wx-2026-11", "--domain", "weather", "--start", "2026-11-01",
            "--end", "2026-11-10", "--season", "wx-2026", "--units", "55",
            "--opened-by", "operator", "--ledger", "dev"]  # fmt: skip
    assert cli.main(argv, db_factory=lambda: db) == 0
    assert json.loads(capsys.readouterr().out) == {
        "mode": "open_window", "window": "wx-2026-11",
        "holdout": {"start": "2026-11-01", "end": "2026-11-10"}, "season": "wx-2026", "units": 55,
    }  # fmt: skip
    assert cli.main(argv, db_factory=lambda: db) == 2
    assert "already recorded" in json.loads(capsys.readouterr().out)["refused"]


def test_E17_a_module_constant_edit_is_a_new_fingerprint(tmp_path) -> None:
    """A11: a rule file's module constant is part of the rule's identity, so a constant
    fitted after registration is a new fingerprint (and its trades differ)."""
    src = textwrap.dedent("""
        THRESHOLD = {t}
        def rule(rows):
            return [(r.ticker, "YES", 1) for r in rows if r.quote.yes_ask < THRESHOLD]
    """)
    fps, trades = [], []
    book, _ = _book(50, seed=3)
    for i, t in enumerate((50, 90)):
        p = tmp_path / f"r{i}" / "myrule.py"
        p.parent.mkdir()
        p.write_text(src.format(t=t))
        rule = cli.load_rule(f"{p}:rule")
        fps.append(hunt.spec_fingerprint(_spec(), FWD_CARD, rule, "forward"))
        trades.append(len(hunt.run_rule(rule, book, quote_max_age_s=120, census={})))
    assert fps[0] != fps[1] and trades[0] != trades[1]
    # a formatting-only edit of the same module is the same identity
    p = tmp_path / "r0" / "myrule.py"
    p.write_text(src.format(t=50).replace("THRESHOLD = 50", "THRESHOLD   =   50  # fitted"))
    assert hunt.spec_fingerprint(_spec(), FWD_CARD, cli.load_rule(f"{p}:rule"), "forward") == fps[0]


def test_a_module_helper_function_edit_is_a_new_fingerprint(tmp_path) -> None:
    """A11 / F8: a module-level helper the rule calls is part of the identity, through the
    module's (docstring-blind) AST and, additively, by its own identity (tau ruling
    2026-10-25: the whole-module text stays; the narrowing was reverted)."""
    src = textwrap.dedent("""
        def _cut():
            return {t}
        def rule(rows):
            return [(r.ticker, "YES", 1) for r in rows if r.quote.yes_ask < _cut()]
    """)
    fps = []
    for i, t in enumerate((50, 90)):
        p = tmp_path / f"h{i}" / "helper_rule.py"
        p.parent.mkdir()
        p.write_text(src.format(t=t))
        fps.append(hunt.spec_fingerprint(_spec(), FWD_CARD, cli.load_rule(f"{p}:rule"), "forward"))
    assert fps[0] != fps[1]


def test_F6_a_string_holdout_is_a_refusal_never_a_traceback(files, capsys) -> None:
    (files / "card.json").write_text(json.dumps({**CARD, "holdout": "2026-10-10"}))
    rc = cli.main(_args(files, "buy_yes"), db_factory=lambda: pytest.fail("no db"))
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and "holdout" in out["refused"] and "not a mapping" in out["refused"]


# ── a catalog rule_ref (sibyl.research.hunt_rules, PLAN §20 #1) ─────────────────

G1_SIGNAL = {
    "kind": "rule_ref",
    "rule_ref": "sibyl.research.hunt_rules:band_ttc_side",
    "params": {"side": "YES", "ask_lo_c": 41, "ask_hi_c": 60, "ttc_lo_h": 24, "ttc_hi_h": 48,
               "require_two_sided": True},
}  # fmt: skip


def _catalog_spec(**params: Any) -> dict[str, Any]:
    from unit.research.test_hunt import _spec

    signal = {**G1_SIGNAL, "params": {**G1_SIGNAL["params"], **params}}
    return _spec(signal=signal)


def test_the_loader_binds_a_catalog_rule_exactly_as_rule_for() -> None:
    """The cycle (``rule_for``) and the freeze (``--rule``) bind one spec to one identity."""
    from sibyl.research import hunt_rules

    ref = G1_SIGNAL["rule_ref"]
    loaded = cli.load_rule(ref, _catalog_spec())
    assert hunt.rule_ast_digest(loaded) == hunt.rule_ast_digest(
        hunt_rules.rule_for(_catalog_spec())
    )
    other = cli.load_rule(ref, _catalog_spec(ask_lo_c=61, ask_hi_c=80))
    assert hunt.rule_ast_digest(other) != hunt.rule_ast_digest(loaded)
    # freeze's byte-for-byte rule_ref check holds for the loaded catalog rule
    problems = hunt.freeze_problems(_catalog_spec(), CARD, loaded, ref)
    assert not [p for p in problems if "rule_ref" in p], problems


def test_a_catalog_rule_ref_needs_the_spec_and_must_be_the_specs() -> None:
    ref = G1_SIGNAL["rule_ref"]
    with pytest.raises(hunt.SpecRefused, match="needs the spec"):
        cli.load_rule(ref)
    with pytest.raises(hunt.SpecRefused, match="is not the spec's signal.rule_ref"):
        cli.load_rule("sibyl.research.hunt_rules:tail_geometry_side", _catalog_spec())


def test_a_bad_catalog_param_is_a_refusal_exit_2(files, capsys) -> None:
    spec_ = _catalog_spec(ask_lo_c=70)
    (files / "spec.json").write_text(json.dumps(spec_))
    argv = [
        "--spec", str(files / "spec.json"), "--card", str(files / "card.json"),
        "--rule", G1_SIGNAL["rule_ref"], "--cache", str(files / "cache.json"),
    ]  # fmt: skip
    for what in ("decisions", "snapshots", "outcomes"):
        argv += [f"--train-{what}", str(files / f"train_{what}.jsonl")]
    assert cli.main(argv, db_factory=lambda: pytest.fail("no database")) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "preflight"
    assert "ask band [70, 60] is inverted" in out["refused"]


@pytest.mark.parametrize(
    ("rule", "needle"),
    [
        ("no_colon_here", "--rule must be <file.py|module>:<function>"),
        ("missing_file.py:rule", "cannot load"),
        ("sibyl.research.no_such_module:rule", "cannot load"),
        ("sibyl.research.hunt:no_such_function", "has no"),
        ("sibyl.research.hunt:SLIPPAGE_BUFFER_CENTS", "is not callable"),
        ("sibyl.research.hunt_rules:band_ttc_rule", "not in the hunt_rules catalog"),
    ],
)
def test_a_bad_rule_ref_is_a_refusal_exit_2(files, capsys, rule: str, needle: str) -> None:
    """Every --rule the CLI cannot bind is a refusal (exit 2, a JSON reason), never exit 1."""
    spec_ = json.loads((files / "spec.json").read_text())
    if "hunt_rules" in rule:
        spec_ = _catalog_spec()
    spec_["signal"] = {**spec_["signal"], "rule_ref": rule}
    (files / "spec.json").write_text(json.dumps(spec_))
    argv = [
        "--spec", str(files / "spec.json"), "--card", str(files / "card.json"),
        "--rule", rule, "--cache", str(files / "cache.json"),
    ]  # fmt: skip
    for what in ("decisions", "snapshots", "outcomes"):
        argv += [f"--train-{what}", str(files / f"train_{what}.jsonl")]
    assert cli.main(argv, db_factory=lambda: pytest.fail("no database")) == 2
    out = json.loads(capsys.readouterr().out)
    assert needle in out["refused"], out


# ── PLAN §20: weather's size-unverified fill reaches the report ─────────────────


def _sizeless_files(d: Path) -> None:
    """Strip every displayed size, as a weather view writes it (load_book reads 0)."""
    for part in ("train", "holdout"):
        p = d / f"{part}_snapshots.jsonl"
        rows = [json.loads(line) for line in p.read_text().splitlines()]
        p.write_text("\n".join(json.dumps({k: v for k, v in r.items() if "size" not in k})
                               for r in rows))  # fmt: skip


def _as_nfl(d: Path) -> None:
    """The fixture spec in NFL's canonical (sized, next-snapshot) shape."""
    from unit.research.test_hunt import _nfl_spec

    (d / "spec.json").write_text(json.dumps(_nfl_spec()))


def test_a_weather_validate_reports_size_unverified_beside_the_identity(
    wx_files, capsys, calibrated
) -> None:
    _sizeless_files(wx_files)
    db = _Db()
    rc = cli.main(_args(wx_files, "oracle_from_file", "--validate"), db_factory=lambda: db)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["result"]["pass"] is True and out["size_unverified"] is True
    assert set(out) == {"mode", "digest", "fingerprint", "size_unverified", "result"}
    assert all(json.loads(r["reason_detail"])["size_unverified"] is True for r in db.hunt)


def test_a_weather_fail_reports_it_and_only_the_bit(wx_files, capsys, calibrated) -> None:
    _sizeless_files(wx_files)
    rc = cli.main(_args(wx_files, "buy_yes", "--validate"), db_factory=_Db)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["result"] == {"pass": False} and out["size_unverified"] is True


def test_a_sizeless_view_without_the_mode_is_refused_at_the_oracle(
    wx_files, capsys, calibrated
) -> None:
    """Never inferred: sizeless files under a sized spec fill nothing (control b fails)."""
    from unit.research.test_hunt import _nfl_db

    _sizeless_files(wx_files)
    _as_nfl(wx_files)
    db = _nfl_db()
    rc = cli.main(_args(wx_files, "oracle_from_file", "--validate"), db_factory=lambda: db)
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and "b_oracle" in out["refused"] and "size_unverified" not in out
    assert db.hunt == []


def test_a_weather_preflight_reports_it_and_an_nfl_one_does_not(
    wx_files, capsys, calibrated
) -> None:
    _sizeless_files(wx_files)
    rc = cli.main(_args(wx_files, "buy_yes"))
    out = json.loads(capsys.readouterr().out)
    assert out["size_unverified"] is True and out["refused"] is None and rc == 0
    _as_nfl(wx_files)
    cli.main(_args(wx_files, "buy_yes"))
    assert "size_unverified" not in json.loads(capsys.readouterr().out)


# ── PR B1 (tau 2026-10-23): --ledger, --forward-register, a forward-only season ──

import contextlib  # noqa: E402

from sibyl.research import hunt_ledger as hl  # noqa: E402
from unit.research.test_hunt import REG, _set_clock  # noqa: E402


def _no_ledger(argv: list[str]) -> list[str]:
    i = argv.index("--ledger")
    return argv[:i] + argv[i + 2 :]


def _fwd_files(d: Path) -> None:
    """A forward card naming no window, in a _Db(window=None) ledger: the span (REG's day
    through the clock) reads no recorded holdout."""
    card = {k: v for k, v in CARD.items() if k not in ("window_id", "holdout")}
    (d / "card.json").write_text(json.dumps(card))


@pytest.fixture()
def on_reg(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_clock(monkeypatch, REG)


SEASON = ["--open-season", "wx-fwd", "--domain", "weather", "--opened-by", "dro"]
WINDOW = ["--open-window", "wx-2026-11", "--domain", "weather", "--start", "2026-11-01",
          "--end", "2026-11-10", "--season", "wx-2026", "--units", "55", "--opened-by", "dro"]  # fmt: skip


@pytest.mark.parametrize("write", ["--validate", "--forward-register", "season", "window"])
def test_every_write_names_its_ledger(files, write, capsys) -> None:
    argv = {"season": SEASON, "window": WINDOW}.get(write) or _no_ledger(
        _args(files, "buy_yes", write)
    )
    with pytest.raises(SystemExit) as exc:
        cli.main(argv, db_factory=lambda: pytest.fail("no ledger was named"))
    assert exc.value.code == 2
    assert "--ledger" in capsys.readouterr().err


def test_a_preflight_takes_no_ledger(files, capsys, calibrated) -> None:
    rc = cli.main(_no_ledger(_args(files, "buy_yes")), db_factory=lambda: pytest.fail("no db"))
    assert json.loads(capsys.readouterr().out)["mode"] == "preflight" and rc in (0, 2)


def test_a_bad_ledger_name_is_refused(files) -> None:
    argv = _args(files, "buy_yes", "--validate")
    argv[argv.index("--ledger") + 1] = "prod"
    with pytest.raises(SystemExit):
        cli.main(argv, db_factory=lambda: pytest.fail("no db"))


@pytest.mark.parametrize(("ledger", "host"), [("dev", None), ("gmk", "gmk"), ("gmk", "gmk-ts")])
def test_the_named_ledger_is_the_one_written(monkeypatch, capsys, ledger, host) -> None:
    opened: list[Any] = []
    db = _Db(season=None, window=None)
    monkeypatch.setattr(cli, "dev_db", lambda: opened.append("dev") or db)
    monkeypatch.setattr(cli, "gmk_db", lambda h: opened.append(("gmk", h)) or db)
    argv = [*SEASON, "--clock-end", "2099-12-31", "--ledger", ledger]
    if host and host != "gmk":
        argv += ["--ssh-host", host]
    assert cli.main(argv) == 0
    assert opened == (["dev"] if ledger == "dev" else [("gmk", host)])
    assert [r["stage"] for r in db.rows] == ["season_open"]


def test_the_gmk_ledger_is_the_hunt_ledger_over_ssh() -> None:
    db = cli.gmk_db("gmk-ts")
    assert isinstance(db, hl.GmkLedger) and db._argv == hl.psql_argv("gmk-ts")
    assert db._argv[:4] == ["ssh", "-o", "BatchMode=yes", "gmk-ts"] and db._session is None


def test_the_dev_ledger_is_unchanged() -> None:
    assert cli.DEV_DATABASES == frozenset({"sibyl_gmk", "sibyl_gmk_test", "sibyl_gmk_canary"})


def test_an_open_season_with_no_clock_is_forward_only(capsys) -> None:
    db = _Db(season=None, window=None)
    assert cli.main([*SEASON, "--ledger", "dev"], db_factory=lambda: db) == 0
    assert json.loads(capsys.readouterr().out) == {
        "mode": "open_season", "season": "wx-fwd", "clock_end": None,
    }  # fmt: skip
    detail = json.loads(db.rows[0]["reason_detail"])
    assert detail["clock_end"] is None and detail["forward_only"] is True


def test_forward_register_charges_the_forward_slot_and_reads_nothing(
    wx_files, capsys, calibrated, on_reg
) -> None:
    _fwd_files(wx_files)
    db = _Db(window=None)
    # the holdout files are never opened: a registration reads nothing after the charge
    for what in ("decisions", "snapshots", "outcomes"):
        (wx_files / f"holdout_{what}.jsonl").unlink()
    rc = cli.main(_args(wx_files, "buy_yes", "--forward-register"), db_factory=lambda: db)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["mode"] == "forward_register" and out["already_registered"] is False
    assert (out["ledger"], out["slot"], out["alpha"]) == ("dev", 1, hunt.alpha_i(1))
    (charge,) = db.hunt
    assert charge["stage"] == "forward_charge"
    assert charge["subject_fingerprint"] == out["fingerprint"]
    detail = json.loads(charge["reason_detail"])
    assert detail["registered"] == "2026-10-19" and detail["cluster_partition"]["name"] == "nws"


def test_forward_register_applies_the_freeze_guards(wx_files, capsys, calibrated, on_reg) -> None:
    card = {k: v for k, v in CARD.items() if k not in ("window_id", "holdout", "cluster_partition")}
    (wx_files / "card.json").write_text(json.dumps(card))
    db = _Db(window=None)
    rc = cli.main(_args(wx_files, "buy_yes", "--forward-register"), db_factory=lambda: db)
    assert rc == 2 and "no cluster_partition" in json.loads(capsys.readouterr().out)["refused"]
    assert db.hunt == []


def test_validate_and_forward_register_are_one_kind_per_run(files) -> None:
    with pytest.raises(SystemExit):
        cli.main(_args(files, "buy_yes", "--validate", "--forward-register"), db_factory=_Db)


class _AckLost(_Db):
    """research_verdicts that COMMITS the first transaction writing ``stage`` and then
    loses its acknowledgement (the ssh drops after COMMIT reached the server)."""

    def __init__(self, stage: str, **kw: Any) -> None:
        super().__init__(**kw)
        self.lose_on, self.lost = stage, False

    @contextlib.contextmanager
    def transaction(self):
        before = len(self.rows)
        with super().transaction() as conn:
            yield conn
        if not self.lost and any(r["stage"] == self.lose_on for r in self.rows[before:]):
            self.lost = True
            raise hl.CommitUnacknowledged("COMMIT sent; the stream ended before its sentinel")


def test_a_lost_commit_ack_on_a_forward_registration_recovers_with_one_charge(
    wx_files, capsys, calibrated, on_reg
) -> None:
    _fwd_files(wx_files)
    db = _AckLost("forward_charge", window=None)
    argv = _args(wx_files, "buy_yes", "--forward-register")
    assert cli.main(argv, db_factory=lambda: db) == 1
    lost = json.loads(capsys.readouterr().out)
    assert lost["commit_unacknowledged"] is True and "ledger_error" in lost
    assert [r["stage"] for r in db.hunt] == ["forward_charge"]  # it DID commit
    assert cli.main(argv, db_factory=lambda: db) == 0  # the re-run finds it by its key
    out = json.loads(capsys.readouterr().out)
    assert out["already_registered"] is True and out["slot"] == 1
    assert [r["stage"] for r in db.hunt] == ["forward_charge"]  # never a second charge


def test_a_lost_commit_ack_on_a_validate_charge_resumes_its_look_once(
    files, capsys, calibrated
) -> None:
    db = _AckLost("validate_charge")
    argv = _args(files, "buy_yes", "--validate")
    assert cli.main(argv, db_factory=lambda: db) == 1
    assert json.loads(capsys.readouterr().out)["commit_unacknowledged"] is True
    assert [r["stage"] for r in db.hunt] == ["validate_charge"]
    assert cli.main(argv, db_factory=lambda: db) == 0  # AlreadyCharged -> receipt_for -> look
    assert json.loads(capsys.readouterr().out)["result"] == {"pass": False}
    assert [r["stage"] for r in db.hunt] == ["validate_charge", "validate"]


def test_a_ledger_session_failure_is_exit_1_with_its_reason(files, capsys) -> None:
    def broken() -> Any:
        raise hl.LedgerError("ssh: connect to host gmk port 22: Operation timed out")

    assert cli.main([*SEASON, "--ledger", "gmk"], db_factory=broken) == 1
    out = json.loads(capsys.readouterr().out)
    assert out == {"ledger_error": "ssh: connect to host gmk port 22: Operation timed out",
                   "commit_unacknowledged": False}  # fmt: skip


# ── PR B2 (tau 2026-10-23): --forward-look, and its outcome-blind --dry-run ─────

import dataclasses  # noqa: E402
from datetime import timedelta as _td  # noqa: E402

from sibyl.research import hunt_weather  # noqa: E402

LATER = REG + _td(days=3)  # 2026-10-22: the look instant, after the registration


class _LookRunner:
    """The look's read path, printing what psql would: the ledger is ``db``'s committed
    rows (as gmk would print them), each export its canned rows, the wx20 table probe one
    present row; ``fail`` makes the exports raise."""

    def __init__(self, db: Any, quotes: list[list[Any]], verdicts: list[list[Any]],
                 fail: bool = False) -> None:  # fmt: skip
        self.db, self.quotes, self.verdicts, self.fail = db, quotes, verdicts, fail
        self.names: list[str] = []
        self.sqls: list[str] = []

    def __call__(self, *, name: str, sql: str, variables: Any, timeout_s: int) -> str:
        lr = cli._look_reader()
        self.names.append(name)
        self.sqls.append(sql)
        if name == lr.LEDGER_QUERY:
            rows = []
            for r in self.db.rows:
                if r["stage"] in (hunt.STAGE_FWD_CHARGE, hunt.STAGE_FORWARD):
                    rows.append({
                        "subject_fingerprint": r["subject_fingerprint"], "stage": r["stage"],
                        "verdict_id": r["verdict_id"],
                        "reason_detail": json.loads(r["reason_detail"] or "{}"),
                        "bar": json.loads(r["bar"] or "{}"),
                    })  # fmt: skip
            return _psql(sql, rows)
        if self.fail:
            raise lr.bp.BuildError(f"{name}: ssh: connection reset")
        if name == lr.bp.WX20_VERDICT_TABLE_SQL:
            return _psql(sql, [{"present": True, "train_end_bound": variables["train_end"],
                                "as_of_bound": variables["as_of"]}])  # fmt: skip
        out = self.verdicts if "verdicts" in name else self.quotes
        return _psql(sql, out)


#: The json projections a look's query must arrive in (build_packets.Session's and
#: look_reader's): only these make psql print one JSON text per row.
_JSON_PROJECTIONS = ("SELECT row_to_json(z)::text FROM (", "SELECT json_build_array(")


def _cell(v: Any) -> str:
    if isinstance(v, bool):
        return "t" if v else "f"
    return "" if v is None else str(v)


def _psql(sql: str, rows: list[Any]) -> str:
    """What ``psql -X -q -A -t`` prints for ``rows``: one JSON text per row when the query
    is wrapped in a json projection; a bare SELECT prints its columns '|'-separated, a bool
    as t/f (the canary's 10-25 dry run read 't|2029-01-22|2026-10-25 12:34:27+00')."""
    if sql.lstrip().startswith(_JSON_PROJECTIONS):
        return "".join(json.dumps(r) + "\n" for r in rows)
    return "".join("|".join(_cell(v) for v in (r.values() if isinstance(r, dict) else r)) + "\n"
                   for r in rows)  # fmt: skip


def _look_rows() -> tuple[list[list[Any]], list[list[Any]]]:
    from unit.scripts.test_hunt_look_reader import _quote, _verdict

    qs = [_quote(td="2026-10-21", qo=f"2026-10-21T{h:02d}:00:00.000000Z",
                 pa=f"2026-10-21T{h:02d}:00:00.000000Z", pid=f"p{h}") for h in (14, 15)]  # fmt: skip
    return qs, [_verdict("2026-10-21")]


class _DevDb(_Db):
    """A dev copy that answers ``current_database()`` (the read/write-copy guard asks)."""

    name = "sibyl_gmk"

    def fetch_one_dict(self, sql: str, params: Any = None) -> dict[str, Any]:
        assert sql == "SELECT current_database() AS name"
        return {"name": self.name}


def _registered(files: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str]:
    """A forward charge committed through the CLI, then the clock moved to LATER."""
    _fwd_files(files)
    db = _DevDb(window=None)
    assert cli.main(_args(files, "buy_yes", "--forward-register"), db_factory=lambda: db) == 0
    (charge,) = db.hunt
    _set_clock(monkeypatch, LATER)
    return db, charge["subject_fingerprint"]


def _look_argv(files: Path, fp: str, *extra: str) -> list[str]:
    return ["--forward-look", fp, "--spec", str(files / "spec.json"),
            "--card", str(files / "card.json"), "--rule", f"{files / 'rules.py'}:buy_yes",
            "--ledger", "dev", *extra]  # fmt: skip


def _look(files, fp, db, runner, *extra):
    return cli.forward_look_main(_look_argv(files, fp, *extra), db_factory=lambda: db,
                                 runner_factory=lambda a: runner)  # fmt: skip


def test_a_forward_look_reads_inside_the_look_and_writes_one_verdict(
    wx_files, capsys, calibrated, on_reg, monkeypatch
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    capsys.readouterr()
    runner = _LookRunner(db, *_look_rows())
    assert _look(wx_files, fp, db, runner) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mode"] == "forward_look" and out["fingerprint"] == fp
    assert out["result"] == {"pass": False}  # 1 cluster of the charged n: a shortfall
    assert out["read"] == {"kind": "ledger_export", "verdicts_sql": "wx_export_verdicts.sql"}
    assert set(out) == {"mode", "ledger", "digest", "fingerprint", "size_unverified", "result",
                        "read", "routing"}  # fmt: skip
    assert [r["stage"] for r in db.hunt] == ["forward_charge", "forward"]
    assert db.hunt[-1]["reason_code"] == "HUNT_NON_PASS"
    lr = cli._look_reader()
    assert runner.names == [lr.LEDGER_QUERY, lr.LEDGER_QUERY, "wx_export_quotes.sql",
                            "wx_export_verdicts.sql"]  # fmt: skip
    assert _look(wx_files, fp, db, runner) == 2  # one look
    assert "one look" in json.loads(capsys.readouterr().out)["refused"]


def test_a_read_failure_inside_the_look_is_the_one_non_pass_bit(
    wx_files, capsys, calibrated, on_reg, monkeypatch
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    capsys.readouterr()
    assert _look(wx_files, fp, db, _LookRunner(db, *_look_rows(), fail=True)) == 0
    assert json.loads(capsys.readouterr().out)["result"] == {"pass": False}
    assert [r["stage"] for r in db.hunt] == ["forward_charge", "forward"]


def test_a_wrong_fingerprint_refuses_before_any_read(
    wx_files, capsys, calibrated, on_reg, monkeypatch
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    capsys.readouterr()
    rc = cli.forward_look_main(_look_argv(wx_files, "0" * 64), db_factory=lambda: db,
                               runner_factory=lambda a: pytest.fail("no read"))  # fmt: skip
    assert (
        rc == 2 and "is not this spec/card/rule's" in json.loads(capsys.readouterr().out)["refused"]
    )
    assert [r["stage"] for r in db.hunt] == ["forward_charge"]


def test_a_source_mismatch_refuses_with_no_data_read_and_no_row(
    wx_files, capsys, calibrated, on_reg, monkeypatch, tmp_path
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    capsys.readouterr()
    runner = _LookRunner(db, *_look_rows())
    rc = _look(wx_files, fp, db, runner, "--wx-quotes-v4", str(tmp_path / "x.csv.gz"))
    assert rc == 2 and "QUOTE_SOURCE_MISMATCH" in json.loads(capsys.readouterr().out)["refused"]
    assert runner.names == [cli._look_reader().LEDGER_QUERY]
    assert [r["stage"] for r in db.hunt] == ["forward_charge"]


def test_forward_look_names_its_ledger(wx_files) -> None:
    argv = [a for a in _look_argv(wx_files, "f" * 64) if a not in ("--ledger", "dev")]
    with pytest.raises(SystemExit) as exc:
        cli.main(argv, db_factory=lambda: pytest.fail("no ledger"))
    assert exc.value.code == 2


# -- one dev copy (tau 2026-10-24, the canary): the look READS the ledger from
# --dev-database and WRITES through dev_db() (DB_NAME); they must be the same copy --


def test_a_dev_look_on_the_copy_it_reads_proceeds(
    wx_files, capsys, calibrated, on_reg, monkeypatch
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    db.name = "sibyl_gmk_test"
    capsys.readouterr()
    runner = _LookRunner(db, *_look_rows())
    assert _look(wx_files, fp, db, runner, "--dev-database", "sibyl_gmk_test") == 0
    assert json.loads(capsys.readouterr().out)["result"] == {"pass": False}
    assert [r["stage"] for r in db.hunt] == ["forward_charge", "forward"]


@pytest.mark.parametrize("dry", [False, True])
def test_a_dev_look_whose_write_copy_is_not_its_read_copy_refuses_with_no_write(
    wx_files, capsys, calibrated, on_reg, monkeypatch, dry: bool
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    db.name = "sibyl_gmk_test"  # DB_NAME's copy; --dev-database left at its sibyl_gmk default
    capsys.readouterr()
    before = list(db.rows)
    extra = ("--dry-run",) if dry else ()
    rc = cli.forward_look_main(_look_argv(wx_files, fp, *extra), db_factory=lambda: db,
                               runner_factory=lambda a: pytest.fail("no read"))  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["result"] is None
    assert out["refused"] == ("DEV_COPY_MISMATCH: the ledger is 'sibyl_gmk_test', the look reads"
                              " --dev-database 'sibyl_gmk'")  # fmt: skip
    assert db.rows == before  # no INSERT


def test_a_gmk_look_never_asks_the_dev_copy_question(
    wx_files, capsys, calibrated, on_reg, monkeypatch
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    db.fetch_one_dict = lambda *a, **k: pytest.fail("gmk is not a dev copy")  # type: ignore[method-assign]
    capsys.readouterr()
    argv = [*_look_argv(wx_files, fp)[:-2], "--ledger", "gmk", "--dev-database", "elsewhere"]
    runner = _LookRunner(db, *_look_rows())
    assert cli.forward_look_main(argv, db_factory=lambda: db, runner_factory=lambda a: runner) == 0
    assert [r["stage"] for r in db.hunt] == ["forward_charge", "forward"]


def test_the_look_runner_is_gmks_read_only_ssh_path(monkeypatch) -> None:
    bp = cli._look_reader().bp
    seen: list[Any] = []
    monkeypatch.setattr(bp, "ssh_runner", lambda host: seen.append(("ssh", host)) or "R")
    monkeypatch.setattr(bp, "psql_runner", lambda prefix, **kw: seen.append((prefix, kw)) or "L")
    import argparse

    gmk = cli.look_runner(argparse.Namespace(ledger="gmk", ssh_host="gmk-ts", data_ssh_host=None,
                                             dev_database="sibyl_gmk"))  # fmt: skip
    assert (gmk.ledger, gmk.data) == ("R", "R")  # one runner serves both, as before
    dev = cli.look_runner(argparse.Namespace(ledger="dev", dev_database="sibyl_gmk",
                                             ssh_host="gmk", data_ssh_host=None))  # fmt: skip
    assert (dev.ledger, dev.data) == ("L", "L")
    assert seen == [("ssh", "gmk-ts"),
                    ([], {"container": "sibyl-mac-db-1", "database": "sibyl_gmk"})]  # fmt: skip


# -- the dry run: outcome-blind (tau: a repeatable peek would break one look) --


class _Poisoned(dict):
    """A verdict row whose RESULT cannot be read: any access to a value column raises."""

    VALUES = ("venue_result", "venue_expiration_value", "venue_value_label")

    def __getitem__(self, k: str) -> Any:
        if k in self.VALUES:
            raise AssertionError(f"the dry run read the verdict value {k}")
        return super().__getitem__(k)

    def get(self, k: str, default: Any = None) -> Any:
        if k in self.VALUES:
            raise AssertionError(f"the dry run read the verdict value {k}")
        return super().get(k, default)

    def values(self):  # type: ignore[override]
        raise AssertionError("the dry run read every verdict value")

    def items(self):  # type: ignore[override]
        raise AssertionError("the dry run read every verdict value")


def _blind(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """From here on every outcome, P&L, bound and look path raises; the verdict rows are
    poisoned and reach the census only through ``settled_tickers`` (stubbed to the settled
    set). Applied AFTER the registration (freeze runs the rule on TRAIN outcomes)."""
    lr = cli._look_reader()
    for name in (
        "cluster_pnl",
        "cluster_costs",
        "cluster_contracts",
        "trade_pnl_cents",
        "live_bound",
        "bootstrap_t_lb",
        "forward_look",
        "_judge_once",
        "validate",
    ):
        monkeypatch.setattr(hunt, name, lambda *a, _n=name, **k: pytest.fail(f"{_n} called"))
    real_read, real_view = lr.read_look_rows, hunt_weather.build_view
    seen: dict[str, Any] = {}

    def read(*a: Any, **k: Any) -> Any:
        got = real_read(*a, **k)
        return dataclasses.replace(got, verdicts=[_Poisoned(v) for v in got.verdicts])

    def view(spec: Any, quotes: Any, verdicts: Any) -> Any:
        assert verdicts is None, "the dry run built a view with verdicts"
        return real_view(spec, quotes, None)

    def settled(verdicts: Any) -> frozenset[str]:
        seen["settled_rows"] = len(verdicts)
        return frozenset(dict.get(v, "ticker") for v in verdicts)

    monkeypatch.setattr(lr, "read_look_rows", read)
    monkeypatch.setattr(hunt_weather, "build_view", view)
    monkeypatch.setattr(lr, "settled_tickers", settled)
    return seen


def test_a_dry_run_is_outcome_blind_and_writes_nothing(
    wx_files, capsys, calibrated, on_reg, monkeypatch
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    blind = _blind(monkeypatch)
    capsys.readouterr()
    before = list(db.rows)
    assert _look(wx_files, fp, db, _LookRunner(db, *_look_rows()), "--dry-run") == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"mode", "ledger", "fingerprint", "readiness", "read", "routing"}
    assert out["mode"] == "forward_look_dry_run"
    n = json.loads(db.hunt[0]["reason_detail"])["n"]
    assert out["readiness"] == {"n": n, "decisions": 2, "clusters_filled": 1,
                                "clusters_settled": 1, "ready": n <= 1}  # fmt: skip
    assert blind["settled_rows"] == 1
    assert db.rows == before  # nothing written
    text = json.dumps(out).lower()
    assert all(w not in text for w in ('"pass"', '"lb"', '"yes"', '"no"', "pnl"))


def test_a_dry_run_leaves_the_one_look_unspent(
    wx_files, capsys, calibrated, on_reg, monkeypatch
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    runner = _LookRunner(db, *_look_rows())
    for _ in range(3):
        assert _look(wx_files, fp, db, runner, "--dry-run") == 0
    assert [r["stage"] for r in db.hunt] == ["forward_charge"]
    capsys.readouterr()
    assert _look(wx_files, fp, db, runner) == 0  # the one look is still there
    assert [r["stage"] for r in db.hunt] == ["forward_charge", "forward"]
    assert _look(wx_files, fp, db, runner, "--dry-run") == 2  # and after it, nothing


def test_the_readiness_census_counts_what_the_look_counts(calibrated, monkeypatch) -> None:
    """The census and the look share hunt._forward_counts: a decision at or before the
    registration, or after the clock, counts in neither."""
    from datetime import date

    from unit.research.test_hunt import T0, _book, _freeze, _oracle

    _set_clock(monkeypatch, T0 + _td(hours=60))  # 10-18 ET
    db = _Db(window=None)
    early, truth_e = _book(50, seed=3)
    late, truth = _book(50, seed=4, start_h=100)
    rule = _oracle({**truth_e, **truth})
    r = _freeze(db, kind="forward", rule=rule, today=date(2026, 10, 18))
    both = hunt.Book.build(early.decisions + late.decisions,
                           [s for b in (early, late) for v in b.snapshots.values() for s in v])  # fmt: skip
    got = hunt.forward_readiness(_spec(), FWD_CARD, rule, r, book=both,
                                 settled=frozenset(truth), db=db)  # fmt: skip
    assert got["decisions"] == 50 and got["clusters_settled"] <= got["clusters_filled"] <= 50
    none = hunt.forward_readiness(_spec(), FWD_CARD, rule, r, book=both, settled=frozenset(),
                                  db=db)  # fmt: skip
    assert none["clusters_settled"] == 0 and none["ready"] is False


def _census_setup(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, Any, Any, frozenset[str]]:
    from datetime import date

    from unit.research.test_hunt import T0, _book, _freeze, _oracle

    _set_clock(monkeypatch, T0 + _td(hours=60))  # 10-18 ET
    db = _Db(window=None)
    early, truth_e = _book(50, seed=3)
    late, truth = _book(50, seed=4, start_h=100)
    rule = _oracle({**truth_e, **truth})
    r = _freeze(db, kind="forward", rule=rule, today=date(2026, 10, 18))
    both = hunt.Book.build(early.decisions + late.decisions,
                           [s for b in (early, late) for v in b.snapshots.values() for s in v])  # fmt: skip
    return db, r, rule, both, frozenset(truth)


def _set_n(db: Any, n: int) -> None:
    (charge,) = [r for r in db.rows if r["stage"] == hunt.STAGE_FWD_CHARGE]
    detail = json.loads(charge["reason_detail"])
    charge["reason_detail"] = json.dumps({**detail, "n": n})


def test_the_census_is_ready_at_exactly_n_settled_clusters(calibrated, monkeypatch) -> None:
    db, r, rule, both, settled = _census_setup(monkeypatch)
    k = hunt.forward_readiness(_spec(), FWD_CARD, rule, r, book=both, settled=settled,
                               db=db)["clusters_settled"]  # fmt: skip
    assert k > 0
    for n, ready in ((k, True), (k + 1, False), (k - 1, True)):
        _set_n(db, n)
        got = hunt.forward_readiness(_spec(), FWD_CARD, rule, r, book=both, settled=settled, db=db)
        assert (got["n"], got["ready"]) == (n, ready)


def test_the_census_refuses_a_changed_spec_and_a_spent_look(calibrated, monkeypatch) -> None:
    from unit.research.test_hunt import _tr

    db, r, rule, both, settled = _census_setup(monkeypatch)
    with pytest.raises(hunt.SpecRefused, match="changed since freeze"):
        hunt.forward_readiness(_spec(trade_rule=_tr(variant=9)), FWD_CARD, rule, r, book=both,
                               settled=settled, db=db)  # fmt: skip
    db.add(stage=hunt.STAGE_FORWARD, outcome="FAIL", reason_code="HUNT_NON_PASS",
           subject_fingerprint=r.fingerprint, idempotency_key="look")  # fmt: skip
    with pytest.raises(hunt.SpecRefused, match="one look"):
        hunt.forward_readiness(_spec(), FWD_CARD, rule, r, book=both, settled=settled, db=db)


# ── the daily look (tau 2026-10-23, gap 10): the registration bundle, --ssh-host local ──


def test_forward_register_writes_the_bundle_and_charges_its_sha(
    wx_files, capsys, calibrated, on_reg, _bundles_in_tmp
) -> None:
    from sibyl.research import hunt_forward as hf

    _fwd_files(wx_files)
    db = _Db(window=None)
    assert cli.main(_args(wx_files, "buy_yes", "--forward-register"), db_factory=lambda: db) == 0
    out = json.loads(capsys.readouterr().out)
    (charge,) = db.hunt
    fp = charge["subject_fingerprint"]
    path = hf.bundle_path(fp, _bundles_in_tmp)
    data = path.read_bytes()
    assert out["bundle"] == {"path": str(path), "sha256": hf.sha256(data)}
    assert json.loads(charge["reason_detail"])["registration_bundle_sha256"] == hf.sha256(data)
    body, _ = hf.load_bundle(path)
    assert body["spec"] == json.loads((wx_files / "spec.json").read_text())
    assert body["card"] == json.loads((wx_files / "card.json").read_text())
    assert body["rule_ref"] == f"{wx_files / 'rules.py'}:buy_yes" and body["fingerprint"] == fp
    # the bundle's own spec/card/rule recompute the charged fingerprint
    assert hunt.spec_fingerprint(body["spec"], body["card"], cli.load_rule(body["rule_ref"],
                                 body["spec"]), "forward") == fp  # fmt: skip
    assert not list(_bundles_in_tmp.glob("*.partial"))


def test_a_rerun_after_a_lost_ack_writes_the_same_bundle_once(
    wx_files, capsys, calibrated, on_reg, _bundles_in_tmp
) -> None:
    _fwd_files(wx_files)
    db = _AckLost("forward_charge", window=None)
    argv = _args(wx_files, "buy_yes", "--forward-register")
    assert cli.main(argv, db_factory=lambda: db) == 1  # committed, ack lost: no bundle yet
    assert list(_bundles_in_tmp.glob("*.json")) == []
    assert cli.main(argv, db_factory=lambda: db) == 0  # already registered: written now
    (bundle,) = list(_bundles_in_tmp.glob("*.json"))
    detail = json.loads(db.hunt[0]["reason_detail"])
    from sibyl.research import hunt_forward as hf

    assert detail["registration_bundle_sha256"] == hf.sha256(bundle.read_bytes())
    assert [r["stage"] for r in db.hunt] == ["forward_charge"]


def test_a_different_bundle_on_disk_refuses_before_any_charge(
    wx_files, capsys, calibrated, on_reg, _bundles_in_tmp
) -> None:
    from sibyl.research import hunt_forward as hf

    _fwd_files(wx_files)
    spec = json.loads((wx_files / "spec.json").read_text())
    card = json.loads((wx_files / "card.json").read_text())
    ref = f"{wx_files / 'rules.py'}:buy_yes"
    spec["signal"] = {**spec["signal"], "rule_ref": ref}
    fp = hunt.spec_fingerprint(spec, card, cli.load_rule(ref), "forward")
    _bundles_in_tmp.mkdir(parents=True)
    hf.bundle_path(fp, _bundles_in_tmp).write_bytes(b"{}\n")
    db = _Db(window=None)
    rc = cli.main(_args(wx_files, "buy_yes", "--forward-register"), db_factory=lambda: db)
    assert rc == 2 and "other bytes" in json.loads(capsys.readouterr().out)["refused"]
    assert db.hunt == []


def test_a_rule_the_daily_look_cannot_run_refuses_registration(
    wx_files, capsys, calibrated, on_reg, monkeypatch, _bundles_in_tmp
) -> None:
    """The real check (the autouse fixture stubs it): a tmp file rule is an absolute path."""
    from sibyl.research import hunt_forward as hf

    monkeypatch.setattr(hf, "rule_ref_problem", REAL_RULE_REF_PROBLEM)
    _fwd_files(wx_files)
    db = _Db(window=None)
    rc = cli.main(_args(wx_files, "buy_yes", "--forward-register"), db_factory=lambda: db)
    assert rc == 2 and "relative" in json.loads(capsys.readouterr().out)["refused"]
    assert db.hunt == [] and list(_bundles_in_tmp.glob("*")) == []


@pytest.mark.parametrize(("kind", "sha"), [("validate", "a" * 64), ("forward", "A" * 64),
                                         ("forward", "a" * 63), ("forward", 7)])  # fmt: skip
def test_bundle_sha256_is_a_forward_charges_sha256_only(calibrated, kind, sha) -> None:
    from unit.research.test_hunt import CARD as C
    from unit.research.test_hunt import RULE_REF, _buy_yes, _train
    from unit.research.test_hunt import _spec as tspec

    tr, out = _train()
    db = _Db(window=None)
    with pytest.raises(hunt.SpecRefused, match="bundle_sha256"):
        hunt.freeze(tspec(), C, _buy_yes, train=tr, train_outcomes=out, db=db, cache=None,
                    kind=kind, rule_ref=RULE_REF, bundle_sha256=sha)  # fmt: skip
    assert db.hunt == []


@pytest.mark.parametrize(("host", "argv"), [
    ("local", ["docker", "exec", "-i", "sibyl-db-1", "psql"]),
    ("gmk-ts", ["ssh", "-o", "BatchMode=yes", "gmk-ts"]),
])  # fmt: skip
def test_ssh_host_local_is_gmk_without_ssh(host: str, argv: list[str]) -> None:
    db = cli.gmk_db(host)
    assert db._argv[: len(argv)] == argv


def test_the_local_look_runner_is_the_containers_psql(monkeypatch) -> None:
    import argparse

    bp = cli._look_reader().bp
    seen: list[Any] = []
    monkeypatch.setattr(bp, "ssh_runner", lambda h: pytest.fail("no ssh on gmk"))
    monkeypatch.setattr(bp, "psql_runner", lambda prefix, **kw: seen.append((prefix, kw)) or "L")
    got = cli.look_runner(argparse.Namespace(ledger="gmk", ssh_host="local", data_ssh_host=None,
                                             dev_database="sibyl_gmk"))  # fmt: skip
    assert (got.ledger, got.data) == ("L", "L")
    assert seen == [([], {})]  # the defaults: container sibyl-db-1, database sibyl


# -- the ledger and the data are two targets (--data-ssh-host): a dev look reads its
# ledger from the dev copy and its rows from gmk, never a stale copy's --

_GMK_TARGET = {"host": "gmk", "container": "sibyl-db-1", "database": "sibyl"}
_DEV_TARGET = {"host": "local", "container": "sibyl-mac-db-1", "database": "sibyl_gmk"}


def _look_targets(monkeypatch: pytest.MonkeyPatch, db: Any) -> dict[Any, Any]:
    """A recording look runner per target, made by run_spec's own look_runner (the
    default runner_factory): ``("psql", container, database)`` or ``("ssh", host)``."""
    bp = cli._look_reader().bp
    made: dict[Any, Any] = {}

    def psql(prefix: Any, **kw: Any) -> Any:
        key = ("psql", kw.get("container", "sibyl-db-1"), kw.get("database", "sibyl"))
        assert list(prefix) == [] and key not in made
        made[key] = _LookRunner(db, *_look_rows())
        return made[key]

    def ssh(host: str) -> Any:
        assert ("ssh", host) not in made
        made[("ssh", host)] = _LookRunner(db, *_look_rows())
        return made[("ssh", host)]

    monkeypatch.setattr(bp, "psql_runner", psql)
    monkeypatch.setattr(bp, "ssh_runner", ssh)
    return made


@pytest.mark.parametrize("dry", [False, True])
def test_a_dev_look_with_a_data_host_reads_the_ledger_from_the_copy_and_the_rows_from_gmk(
    wx_files, capsys, calibrated, on_reg, monkeypatch, dry: bool
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    capsys.readouterr()
    made = _look_targets(monkeypatch, db)
    extra = ("--data-ssh-host", "gmk-ts", *(("--dry-run",) if dry else ()))
    assert cli.forward_look_main(_look_argv(wx_files, fp, *extra), db_factory=lambda: db) == 0
    out = json.loads(capsys.readouterr().out)
    assert list(made) == [("psql", "sibyl-mac-db-1", "sibyl_gmk"), ("ssh", "gmk-ts")]
    ledger, data = made.values()
    lr = cli._look_reader()
    assert ledger.names == [lr.LEDGER_QUERY, lr.LEDGER_QUERY]  # the pre-check, then the look
    assert data.names == ["wx_export_quotes.sql", "wx_export_verdicts.sql"]
    assert out["routing"] == {"ledger": _DEV_TARGET, "data": {**_GMK_TARGET, "host": "gmk-ts"}}
    stages = ["forward_charge"] if dry else ["forward_charge", "forward"]
    assert [r["stage"] for r in db.hunt] == stages  # the verdict went to the dev ledger


def test_a_dev_look_without_a_data_host_reads_everything_from_the_copy(
    wx_files, capsys, calibrated, on_reg, monkeypatch
) -> None:
    """Backward compatible (the choice, documented in run_spec): no --data-ssh-host, the
    dev copy serves the rows too."""
    db, fp = _registered(wx_files, monkeypatch)
    capsys.readouterr()
    made = _look_targets(monkeypatch, db)
    assert cli.forward_look_main(_look_argv(wx_files, fp, "--dry-run"), db_factory=lambda: db) == 0
    assert list(made) == [("psql", "sibyl-mac-db-1", "sibyl_gmk")]
    lr = cli._look_reader()
    (dev,) = made.values()
    assert dev.names == [lr.LEDGER_QUERY, lr.LEDGER_QUERY, "wx_export_quotes.sql",
                         "wx_export_verdicts.sql"]  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert out["routing"] == {"ledger": _DEV_TARGET, "data": _DEV_TARGET}


@pytest.mark.parametrize("dry", [False, True])
def test_a_gmk_look_without_a_data_host_is_unchanged(
    wx_files, capsys, calibrated, on_reg, monkeypatch, dry: bool
) -> None:
    """--ledger gmk, no --data-ssh-host: ONE ssh_runner(--ssh-host), made once, reads the
    ledger and the rows in the order it did before; the output gains only ``routing``."""
    db, fp = _registered(wx_files, monkeypatch)
    db.fetch_one_dict = lambda *a, **k: pytest.fail("gmk is not a dev copy")  # type: ignore[method-assign]
    capsys.readouterr()
    made = _look_targets(monkeypatch, db)
    argv = [*_look_argv(wx_files, fp)[:-2], "--ledger", "gmk", "--ssh-host", "gmk-ts",
            *(("--dry-run",) if dry else ())]  # fmt: skip
    assert cli.forward_look_main(argv, db_factory=lambda: db) == 0
    assert list(made) == [("ssh", "gmk-ts")]
    lr = cli._look_reader()
    (gmk,) = made.values()
    assert gmk.names == [lr.LEDGER_QUERY, lr.LEDGER_QUERY, "wx_export_quotes.sql",
                         "wx_export_verdicts.sql"]  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    target = {**_GMK_TARGET, "host": "gmk-ts"}
    assert out.pop("routing") == {"ledger": target, "data": target}
    keys = ({"mode", "ledger", "fingerprint", "readiness", "read"} if dry else
            {"mode", "ledger", "digest", "fingerprint", "size_unverified", "result", "read"})  # fmt: skip
    assert set(out) == keys  # the pre-routing output, key for key


def test_a_look_query_on_neither_list_is_refused_before_any_read(
    wx_files, capsys, calibrated, on_reg, monkeypatch
) -> None:
    """Fail closed: a query name neither list holds runs on no target."""
    db, fp = _registered(wx_files, monkeypatch)
    capsys.readouterr()
    made = _look_targets(monkeypatch, db)
    lr = cli._look_reader()
    monkeypatch.setattr(lr, "LEDGER_QUERY", "look_mystery")
    before = list(db.rows)
    rc = cli.forward_look_main(_look_argv(wx_files, fp, "--data-ssh-host", "gmk-ts"),
                               db_factory=lambda: db)  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["result"] is None
    assert out["refused"].startswith("UNROUTED_QUERY: UNROUTED look_mystery")
    assert all(r.names == [] for r in made.values())
    assert db.rows == before


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize(
    "dropped", ["wx_export_quotes.sql", "wx_export_verdicts.sql", "wx20_export_verdicts.sql",
                "wx20_verdict_table.sql"],
)  # fmt: skip
def test_a_data_query_on_neither_list_refuses_before_the_look_never_spends_it(
    wx_files, capsys, calibrated, on_reg, monkeypatch, dropped: str, dry: bool
) -> None:
    """The data reads run INSIDE hunt.forward_look, where any exception is the one non-PASS
    bit (ADR-032 A12): an unroutable data name found there would SPEND the look. So every
    name the look can send is routed before the look, and a gap refuses (exit 2)."""
    db, fp = _registered(wx_files, monkeypatch)
    capsys.readouterr()
    made = _look_targets(monkeypatch, db)
    bp = cli._look_reader().bp
    monkeypatch.setattr(bp, "DATA_SQL_NAMES", bp.DATA_SQL_NAMES - {dropped})
    before = list(db.rows)
    extra = ("--dry-run",) if dry else ()
    rc = cli.forward_look_main(_look_argv(wx_files, fp, "--data-ssh-host", "gmk-ts", *extra),
                               db_factory=lambda: db)  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["refused"].startswith(f"UNROUTED_QUERY: UNROUTED {dropped}")
    assert all(r.names == [] for r in made.values())  # nothing read
    assert db.rows == before  # and the look is unspent


def test_the_look_routes_every_name_its_reader_can_send() -> None:
    """The pre-look check covers what read_look_rows sends: the ledger read, every weather
    export, the wx20 verdict export and its table probe, and the crypto verdict export."""
    lr = cli._look_reader()
    assert set(lr.look_query_names()) == {
        lr.LEDGER_QUERY, *(s.sql for s in lr.WEATHER_EXPORTS), hunt.VERDICT_SQL_WX20,
        lr.bp.WX20_VERDICT_TABLE_SQL, hunt.VERDICT_SQL_CRYPTO,
    }  # fmt: skip
    assert {lr.bp.route_class(n) for n in lr.look_query_names()} == {"ledger", "data"}


# ── PR (C) (the dev canary, tau 2026-10-25): a v4 look's queries reach psql wrapped ──


def _registered_v4(files: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[
    Any, str, Path
]:  # fmt: skip
    """A forward charge whose card declares the v4 book and the wx20 verdict union (as the
    canary's does), committed through the CLI, and a v4 extract over its look."""
    from sibyl.research.weather_v4 import hunt_quotes as hq
    from unit.scripts.test_hunt_look_reader_v4 import _extract

    lr = cli._look_reader()
    _fwd_files(files)
    card = json.loads((files / "card.json").read_text())
    card["wx_quotes_source"] = {
        "kind": hunt.QUOTE_SOURCE_V4, "extract_file": "train.csv.gz",
        "extract_sha256": "a" * 64, "cadence_s": 3600, "max_ttc_h": hq.MAX_TTC_H,
        "clock_source_sha256": lr.clock_source_sha256(),
    }  # fmt: skip
    card["wx_verdicts_source"] = {"sql": hunt.VERDICT_SQL_WX20,
                                  "research_table": lr.bp.WX20_VERDICT_TABLE}  # fmt: skip
    (files / "card.json").write_text(json.dumps(card))
    db = _DevDb(window=None)
    assert cli.main(_args(files, "buy_yes", "--forward-register"), db_factory=lambda: db) == 0
    (charge,) = db.hunt
    assert json.loads(charge["reason_detail"])["wx_quotes_source"]["kind"] == "v4_book_replay"
    _set_clock(monkeypatch, LATER)
    ex = _extract(tmp_path / "look.csv.gz",
                  [("KXHIGHNY-26OCT21-B70.5", "2026-10-21T15:00:00+00:00", 300_000, 500_000)])  # fmt: skip
    return db, charge["subject_fingerprint"], ex


@pytest.mark.parametrize("dry", [True, False])
def test_a_v4_look_reads_past_its_table_probe_through_the_routed_runner(
    wx_files, capsys, calibrated, on_reg, monkeypatch, tmp_path, dry: bool
) -> None:
    """The canary's 10-25 dry run: the wx20 table probe went to psql BARE, psql printed
    't|…|…', and the look died parsing it. Inside the real look that crash is the one
    non-PASS bit (hunt.forward_look), so the look is SPENT without reading a verdict: the
    real look must reach the union export, not just return {pass: false}."""
    db, fp, ex = _registered_v4(wx_files, monkeypatch, tmp_path)
    capsys.readouterr()
    made = _look_targets(monkeypatch, db)
    extra = ("--dry-run",) if dry else ()
    rc = cli.forward_look_main(
        _look_argv(wx_files, fp, "--data-ssh-host", "gmk-ts", "--wx-quotes-v4", str(ex), *extra),
        db_factory=lambda: db,
    )  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert rc == 0, out
    bp = cli._look_reader().bp
    data = made[("ssh", "gmk-ts")]
    assert data.names == [bp.WX20_VERDICT_TABLE_SQL, hunt.VERDICT_SQL_WX20]  # past the probe
    assert all(s.lstrip().startswith(_JSON_PROJECTIONS) for r in made.values() for s in r.sqls)
    assert out["read"]["verdicts_sql"] == hunt.VERDICT_SQL_WX20
    if dry:
        assert out["mode"] == "forward_look_dry_run" and [r["stage"] for r in db.hunt] == [
            "forward_charge"
        ]
    else:
        assert out["mode"] == "forward_look" and [r["stage"] for r in db.hunt] == [
            "forward_charge", "forward"
        ]  # fmt: skip


def test_the_psql_model_prints_a_bare_select_as_pipe_text() -> None:
    """The fake above is only a guard while it prints what psql prints."""
    row = {"present": True, "train_end_bound": "2029-01-22", "as_of_bound": "x"}
    assert _psql("SELECT to_regclass('x') IS NOT NULL AS present", [row]) == "t|2029-01-22|x\n"
    wrapped = "SELECT row_to_json(z)::text FROM (\nSELECT 1\n) z"
    assert json.loads(_psql(wrapped, [row])) == row


# ── thread (b) (tau 2026-10-27): a bare or unroutable look query refuses BEFORE the look ──


def _bare_exports(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every export body the look renders loses its json projection: the defect class of
    the canary's 10-25 probe, on the export path."""
    lr = cli._look_reader()
    real = lr.export_sql

    def bare(spec: Any, bounds: Any) -> str:
        return real(spec, bounds).replace("SELECT json_build_array(", "SELECT (", 1)

    monkeypatch.setattr(lr, "export_sql", bare)


@pytest.mark.parametrize("dry", [True, False])
def test_a_bare_look_query_refuses_before_the_look_and_leaves_it_unspent(
    wx_files, capsys, calibrated, on_reg, monkeypatch, dry: bool
) -> None:
    """Inside hunt.forward_look any exception is the one non-PASS bit: the router's
    BARE_QUERY raised there SPENDS the look. Every body the look will send is checked after
    the ledger read and before the look, so a bare one refuses (exit 2), nothing read past
    the ledger, nothing written."""
    db, fp = _registered(wx_files, monkeypatch)
    capsys.readouterr()
    made = _look_targets(monkeypatch, db)
    _bare_exports(monkeypatch)
    before = list(db.rows)
    rc = cli.forward_look_main(
        _look_argv(wx_files, fp, "--data-ssh-host", "gmk-ts", *(("--dry-run",) if dry else ())),
        db_factory=lambda: db,
    )  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["refused"].startswith("BARE_QUERY wx_export_quotes.sql"), out
    assert db.rows == before  # the look is unspent
    lr = cli._look_reader()
    assert {k: r.names for k, r in made.items()} == {
        ("psql", "sibyl-mac-db-1", "sibyl_gmk"): [lr.LEDGER_QUERY],  # the ledger read only
        ("ssh", "gmk-ts"): [],
    }


@pytest.mark.parametrize("dry", [True, False])
def test_an_unroutable_look_body_refuses_before_the_look(
    wx_files, capsys, calibrated, on_reg, monkeypatch, dry: bool
) -> None:
    db, fp = _registered(wx_files, monkeypatch)
    capsys.readouterr()
    made = _look_targets(monkeypatch, db)
    lr = cli._look_reader()
    real = lr.look_query_bodies
    monkeypatch.setattr(lr, "look_query_bodies", lambda b, s: [
        *real(b, s), ("x.sql", lr.bp.json_objects_sql("SELECT 1"))])  # fmt: skip
    before = list(db.rows)
    rc = cli.forward_look_main(
        _look_argv(wx_files, fp, "--data-ssh-host", "gmk-ts", *(("--dry-run",) if dry else ())),
        db_factory=lambda: db,
    )  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["refused"].startswith("UNROUTED x.sql"), out
    assert db.rows == before and made[("ssh", "gmk-ts")].names == []


@pytest.mark.parametrize("v4", [False, True])
def test_the_look_sends_exactly_the_bodies_the_pre_look_check_saw(
    wx_files, capsys, calibrated, on_reg, monkeypatch, tmp_path, v4: bool
) -> None:
    """One renderer for the check and the read: what was checked is what is sent."""
    if v4:
        db, fp, ex = _registered_v4(wx_files, monkeypatch, tmp_path)
        extra: tuple[str, ...] = ("--wx-quotes-v4", str(ex))
    else:
        db, fp = _registered(wx_files, monkeypatch)
        extra = ()
    capsys.readouterr()
    made = _look_targets(monkeypatch, db)
    lr = cli._look_reader()
    real, seen = lr.look_query_bodies, []

    def record(b: Any, s: Any) -> Any:
        got = real(b, s)
        seen.append(got)
        return got

    monkeypatch.setattr(lr, "look_query_bodies", record)
    rc = cli.forward_look_main(
        _look_argv(wx_files, fp, "--data-ssh-host", "gmk-ts", *extra), db_factory=lambda: db
    )  # fmt: skip
    assert rc == 0, capsys.readouterr().out
    checked = seen[0]  # the pre-look check's render
    data = made[("ssh", "gmk-ts")]
    assert list(zip(data.names, data.sqls, strict=True)) == checked
    assert [r["stage"] for r in db.hunt] == ["forward_charge", "forward"]


# ── #2721 (tau 2026-10-27): a charge written under another Python minor ────────


@pytest.mark.parametrize("dry", [True, False])
def test_a_look_under_another_python_minor_refuses_by_name_before_any_read(
    wx_files, capsys, calibrated, on_reg, monkeypatch, dry: bool
) -> None:
    """The identities hash ast.dump text, stable within a minor only: a look under another
    minor would recompute another fingerprint and refuse "no committed charge" or "changed
    since freeze", saying nothing of why. It refuses by name instead, reading nothing and
    writing nothing (the look is not spent)."""
    db, fp = _registered(wx_files, monkeypatch)
    assert json.loads(db.hunt[0]["reason_detail"])[hunt.PYTHON_MINOR] == hunt.python_minor()
    capsys.readouterr()
    monkeypatch.setattr(hunt, "python_minor", lambda: "3.99")
    # and the drift itself: another minor's ast.dump gives another fingerprint, so the
    # refusal must come BEFORE the look recomputes one ("no committed charge" otherwise)
    monkeypatch.setattr(hunt, "spec_fingerprint", lambda *a, **k: "e" * 64)
    before = list(db.rows)
    rc = cli.forward_look_main(
        _look_argv(wx_files, fp, *(("--dry-run",) if dry else ())), db_factory=lambda: db,
        runner_factory=lambda a: pytest.fail("no read"),
    )  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert rc == 2 and out["refused"].startswith("PYTHON_MINOR_CHANGED:"), out
    assert db.rows == before
