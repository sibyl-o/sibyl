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
    """A11 / F8: a module-level helper the rule calls is part of the identity through the
    module's AST (the bound globals skip functions: their code is not a value)."""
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
    assert cli.DEV_DATABASES == frozenset({"sibyl_gmk", "sibyl_gmk_test"})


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
