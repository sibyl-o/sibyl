"""PLAN §20, tau's rulings #2 and #8 (amended): the canonical per-domain ``decision_time``
and the fill each anchor implies.

* Weather: ``{"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": <= 120}``,
  the TRIGGERING quote's ask, and ``trade_rule = {"size": 1, "fill_mode":
  "size_unverified"}`` (the source records no displayed size). Only the size check is
  skipped; ``size_unverified: true`` reaches the charge, the verdict and the report.
* NFL: ``{"anchor": "kickoff", "offset_s": -7200, ...}``, the NEXT snapshot, sized: the
  default path, unchanged.

Also the TRAIN estimate (``hunt.train_estimate``), the one implementation
``train_problems`` uses."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research import hunt, hunt_nfl_props
from sibyl.research.hunt import Book, Decision, Snapshot, SpecRefused
from unit.research.test_hunt import (
    CARD,
    NFL_DT,
    RULE_REF,
    T0,
    TR,
    _book,
    _buy_yes,
    _d,
    _Db,
    _freeze,
    _nfl_db,
    _nfl_spec,
    _oracle,
    _s,
    _spec,
    _train,
    no_sd_guard,
)


@pytest.fixture(autouse=True)
def _sd_guard_not_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    """Synthetic TRAIN books the one-price simulation cannot model (test_hunt.no_sd_guard);
    the guard is pinned in test_hunt_sd_guard.py."""
    no_sd_guard(monkeypatch)


WX_DT = {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120}


def _s0(ticker: str, secs: float, bid: int | None, ask: int | None) -> Snapshot:
    """A weather-shaped snapshot: no displayed size (the loader's 0)."""
    return Snapshot(ticker, T0 + timedelta(seconds=secs), bid, ask, 0, 0)


def _sizeless(book: Book) -> Book:
    snaps = [
        Snapshot(s.ticker, s.observed_at, s.yes_bid, s.yes_ask, 0, 0)
        for ss in book.snapshots.values() for s in ss
    ]  # fmt: skip
    return Book.build(book.decisions, snaps)


def _sizeless_train() -> tuple[Book, dict[str, str]]:
    book, truth = _train()
    return _sizeless(book), truth


def _run(book: Book, rule: Any = _buy_yes, **kw: Any) -> tuple[list[hunt.Fill], dict[str, int]]:
    census: dict[str, int] = {}
    return hunt.run_rule(rule, book, quote_max_age_s=120, census=census, **kw), census


# ── the default (next-snapshot, sized) path is unchanged ──────────────────────


def test_the_default_path_is_the_next_snapshot_and_refuses_a_short_ask_size() -> None:
    book = Book.build([_d(1, ("A",))], [_s("A", -5, 38, 40), _s("A", 1, 43, 45),
                                        _s("A", 30, 50, 52)])  # fmt: skip
    fills, census = _run(book)
    assert [(f.ask, f.size, f.fee_cents) for f in fills] == [(45, 1, kalshi_fee_cents(45, 1))]
    assert census == {}
    assert _run(book, size_unverified=False, fill_at_trigger=False) == (fills, census)
    short = Book.build([_d(1, ("A",))], [_s0("A", -5, 38, 40), _s0("A", 1, 43, 45)])
    assert _run(short) == ([], {"ask_size_short": 1})
    assert _run(short, size_unverified=False) == ([], {"ask_size_short": 1})


# ── size_unverified: only the size check is skipped ───────────────────────────


def test_size_unverified_fills_a_sizeless_ask_and_counts_it() -> None:
    book = Book.build([_d(1, ("A",))], [_s0("A", -5, 38, 40), _s0("A", 1, 43, 45)])
    fills, census = _run(book, size_unverified=True, declared_size=1)
    assert [(f.ask, f.size) for f in fills] == [(45, 1)]
    assert census == {"filled_size_unverified": 1}


def test_size_unverified_refuses_a_rule_size_other_than_one() -> None:
    book = Book.build([_d(1, ("A",))], [_s0("A", -5, 38, 40), _s0("A", 1, 43, 45)])
    with pytest.raises(SpecRefused, match="size_unverified"):
        _run(book, lambda rows: [(r.ticker, "YES", 2) for r in rows], size_unverified=True)


# ── the trigger-quote fill ─────────────────────────────────────────────────────


def _trig(book: Book, rule: Any = _buy_yes, **kw: Any):
    return _run(book, rule, size_unverified=True, fill_at_trigger=True, **kw)


def test_the_trigger_fill_is_the_quote_the_rule_saw() -> None:
    # the trigger quote is observed AT decision_ts: visible, and the fill
    book = Book.build([_d(1, ("A",))], [_s0("A", -5, 38, 40), _s0("A", 0, 43, 45),
                                        _s0("A", 30, 50, 52)])  # fmt: skip
    fills, census = _trig(book)
    assert [(f.ask, f.fee_cents, f.buffer) for f in fills] == [(45, kalshi_fee_cents(45, 1), 1)]
    assert census == {"filled_size_unverified": 1}
    (no,), _ = _trig(book, lambda rows: [(r.ticker, "NO", 1) for r in rows])
    assert (no.side, no.ask) == ("NO", 57)


def test_a_later_quote_can_change_neither_the_decision_nor_the_fill() -> None:
    """Look-ahead: plant a later quote of the SAME ticker at another price and another
    ticker's later quote; what the rule saw and what it filled are identical."""
    seen: list[list[tuple[str, int | None]]] = []

    def rule(rows):
        seen.append([(r.ticker, r.quote.yes_ask) for r in rows])
        return [(r.ticker, "YES", 1) for r in rows if r.quote.yes_ask and r.quote.yes_ask < 50]

    base = [_s0("A", 0, 43, 45), _s0("B", -3, 20, 22)]
    planted = [*base, _s0("A", 0.001, 80, 99), _s0("A", 600, 1, 2), _s0("B", 0.5, 60, 61)]
    dec = [Decision("d1", T0, "c1", ("A", "B"))]
    a = _trig(Book.build(dec, base), rule)
    b = _trig(Book.build(dec, planted), rule)
    assert a == b and [(f.ticker, f.ask) for f in a[0]] == [("A", 45), ("B", 22)]
    assert seen[0] == seen[1] == [("A", 45), ("B", 22)]


def test_a_feature_stamped_at_the_trigger_is_allowed_and_one_after_it_refuses() -> None:
    q = [_s0("A", 0, 43, 45)]
    at = Decision("d1", T0, "c1", ("A",), {"ttc_h": {"A": 30.0}}, T0)
    assert len(_trig(Book.build([at], q))[0]) == 1
    late = Decision("d1", T0, "c1", ("A",), {"x": 1}, T0 + timedelta(microseconds=1))
    with pytest.raises(SpecRefused, match="look-ahead"):
        _trig(Book.build([late], q))
    with pytest.raises(SpecRefused, match="look-ahead"):  # the default path: strictly before
        _run(Book.build([at], q), size_unverified=True)


@pytest.mark.parametrize(
    ("snaps", "reason"),
    [
        ([_s0("A", -120.001, 43, 45)], "stale_quote"),
        ([_s0("A", 0.001, 43, 45)], "no_visible_quote"),
        ([_s0("A", 0, 43, None)], "no_ask"),
        ([_s0("A", 0, 43, 100)], "no_ask"),
        ([_s0("A", 0, 43, 0)], "no_ask"),
    ],
    ids=["stale", "only-later", "missing-ask", "ask-100", "ask-0"],
)
def test_the_trigger_fill_still_refuses_every_other_no_fill(snaps, reason) -> None:
    fills, census = _trig(Book.build([_d(1, ("A",))], snaps))
    assert fills == [] and census == {reason: 1}


def test_a_trigger_quote_exactly_at_the_age_cap_fills() -> None:
    fills, _ = _trig(Book.build([_d(1, ("A",))], [_s0("A", -120, 43, 45)]))
    assert [f.ask for f in fills] == [45]


# ── decision_time_problems: the one canonical check ───────────────────────────


def _dtp(**over: Any) -> list[str]:
    return hunt.decision_time_problems(_spec(**over))


def test_the_canonical_shapes_pass() -> None:
    assert _dtp() == [] and hunt.decision_time_problems(_nfl_spec()) == []
    assert hunt.NFL_OFFSET_S == -7200 == -round(hunt_nfl_props.ANCHOR_HOURS * 3600)
    assert hunt.DECISION_TIME_KEYS == {"anchor", "offset_s", "quote_max_age_s"}
    assert hunt.FILL_MODE_SIZE_UNVERIFIED == "size_unverified" and hunt.TRIGGER_MAX_AGE_S == 120
    assert hunt.fills_at_trigger(_spec()) and not hunt.fills_at_trigger(_nfl_spec())
    assert hunt.size_unverified(_spec()) and not hunt.size_unverified(_nfl_spec())


@pytest.mark.parametrize(("age", "ok"), [(0, False), (1, True), (120, True), (121, False),
                                         (-1, False), (60.0, False), (True, False), ("60", False),
                                         (None, False)])  # fmt: skip
def test_weathers_freshness_cap_from_both_sides(age, ok) -> None:
    problems = _dtp(decision_time={**WX_DT, "quote_max_age_s": age})
    assert (problems == []) is ok, problems
    assert ok or any("quote_max_age_s" in p for p in problems)


@pytest.mark.parametrize(("age", "ok"), [(0, False), (1, True), (121, True), (3600, True),
                                         (1.5, False)])  # fmt: skip
def test_nfls_freshness_cap_is_an_int_above_zero(age, ok) -> None:
    problems = hunt.decision_time_problems(
        _nfl_spec(decision_time={**NFL_DT, "quote_max_age_s": age})
    )
    assert (problems == []) is ok, problems


@pytest.mark.parametrize(("off", "ok"), [(0, True), (1, False), (-1, False), (0.0, False),
                                         (False, False), ("0s", False)])  # fmt: skip
def test_weathers_offset_is_zero(off, ok) -> None:
    problems = _dtp(decision_time={**WX_DT, "offset_s": off})
    assert (problems == []) is ok and (ok or any("offset_s" in p for p in problems)), problems


@pytest.mark.parametrize(("off", "ok"), [(-7200, True), (-7199, False), (-7201, False),
                                         (0, False), (-7200.0, False)])  # fmt: skip
def test_nfls_offset_is_minus_the_anchor_hours(off, ok) -> None:
    problems = hunt.decision_time_problems(_nfl_spec(decision_time={**NFL_DT, "offset_s": off}))
    assert (problems == []) is ok and (ok or any("offset_s" in p for p in problems)), problems


@pytest.mark.parametrize(
    ("spec", "needle"),
    [
        (_spec(decision_time={**WX_DT, "anchor": "kickoff"}), "anchor"),
        (_spec(decision_time={**WX_DT, "anchor": "predicted_at"}), "anchor"),
        (_nfl_spec(decision_time={**NFL_DT, "anchor": "quote_observed_at"}), "anchor"),
        (_spec(decision_time={"anchor": "quote_observed_at", "offset_s": 0}), "missing"),
        (_spec(decision_time={"quote_max_age_s": 120}), "missing"),
        (_spec(decision_time={**WX_DT, "fill_at": "trigger_quote_ask"}), "not implemented"),
        (_spec(decision_time={"anchor": "quote_observed_at", "fill_at": "yes_ask at "
                              "quote_observed_at", "offset": "0s", "quote_max_age_s": 120}),
         "not implemented"),  # attempt 2's shape
        (_spec(decision_time="quote_observed_at"), "mapping"),
        (_spec(domain="mlb"), "no decision_time shape"),
        (_spec(domain="crypto"), "pick_one"),
        (_spec(domain=None), "no decision_time shape"),
        (_spec(trade_rule={"size": 1}), "fill_mode"),
        (_nfl_spec(trade_rule=dict(TR)), "fill_mode"),
    ],
    ids=["wx-kickoff", "wx-predicted", "nfl-quote", "no-age", "no-anchor", "fill-at",
         "attempt-2", "not-mapping", "mlb", "crypto-no-pick-one", "no-domain", "wx-sized", "nfl-unverified"],
)  # fmt: skip
def test_every_other_shape_is_refused(spec, needle) -> None:
    problems = hunt.decision_time_problems(spec)
    assert any(needle in p for p in problems), problems


def test_freeze_runs_the_canonical_check() -> None:
    bad = _spec(decision_time={**WX_DT, "offset_s": 1})
    problems = hunt.freeze_problems(bad, CARD, _buy_yes, RULE_REF)
    assert any("offset_s" in p for p in problems)
    assert hunt.freeze_problems(_nfl_spec(), CARD, _buy_yes, RULE_REF) == []
    assert hunt.freeze_problems(_spec(), CARD, _buy_yes, RULE_REF) == []


# ── the fill_mode declaration ─────────────────────────────────────────────────


def _problems(trade: Any) -> list[str]:
    return hunt.freeze_problems(_spec(trade_rule=trade), CARD, _buy_yes, RULE_REF)


@pytest.mark.parametrize(
    "trade",
    [
        {"size": 2, "fill_mode": "size_unverified"},
        {"size": 0, "fill_mode": "size_unverified"},
        {"size": True, "fill_mode": "size_unverified"},
        {"size": 1.0, "fill_mode": "size_unverified"},
        {"fill_mode": "size_unverified"},  # size undeclared: the mode needs an explicit 1
    ],
    ids=["size-2", "size-0", "size-bool", "size-float", "size-absent"],
)
def test_the_mode_at_any_size_but_one_is_refused(trade) -> None:
    problems = _problems(trade)
    assert any("fill_mode" in p and "size" in p for p in problems), problems


@pytest.mark.parametrize("mode", ["", "size_agnostic", "SIZE_UNVERIFIED", True, None, 1])
def test_an_unknown_fill_mode_is_refused(mode) -> None:
    problems = _problems({"size": 1, "fill_mode": mode})
    assert any("fill_mode" in p for p in problems), problems
    assert hunt.size_unverified(_spec(trade_rule={"size": 1, "fill_mode": mode})) is False


def test_the_modes_are_in_the_fingerprint() -> None:
    fp = hunt.spec_fingerprint(_spec(), CARD, _buy_yes)
    assert "decision_time" in hunt.TRADE_FIELDS and "trade_rule" in hunt.TRADE_FIELDS
    assert fp != hunt.spec_fingerprint(_spec(trade_rule={"size": 1}), CARD, _buy_yes)
    assert fp != hunt.spec_fingerprint(_spec(decision_time={**WX_DT, "quote_max_age_s": 60}),
                                       CARD, _buy_yes)  # fmt: skip
    d = hunt.fingerprint_definition(_spec(), CARD, _buy_yes)
    assert d["trade_rule"] == TR and d["decision_time"] == WX_DT


# ── the controls, freeze and the verdict rows ─────────────────────────────────


def test_the_controls_run_in_the_specs_fill() -> None:
    book, truth = _sizeless_train()
    kw = {
        "quote_max_age_s": 120,
        "test": "bootstrap_t",
        "b": hunt.live_b(0.05),
        "domain": "weather",
    }
    without = {c.name: c.ok for c in hunt.controls_ab(book, truth, **kw)}
    assert without == {"a_venue_identity": True, "b_oracle": False}  # no size: no fill
    with_mode = {c.name: c.ok for c in hunt.controls_ab(
        book, truth, **kw, size_unverified=True, fill_at_trigger=True)}  # fmt: skip
    assert with_mode == {"a_venue_identity": True, "b_oracle": True}


@pytest.fixture()
def calibrated(monkeypatch):
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


def _look(db: _Db, spec: dict[str, Any], rule: Any, holdout: tuple[Book, dict[str, str]],
          train: tuple[Book, dict[str, str]] | None = None):  # fmt: skip
    r = _freeze(db, spec=spec, rule=rule, train=train or _sizeless_train())
    book, truth = holdout
    return hunt.validate(spec, CARD, rule, r, holdout=book, read_holdout_outcomes=lambda: truth,
                         db=db)  # fmt: skip


def test_a_weather_pass_carries_size_unverified_in_the_charge_and_the_verdict(calibrated) -> None:
    db = _Db()
    book, truth = _book(50, seed=3)
    v = _look(db, _spec(), _oracle(truth), (_sizeless(book), truth))
    assert v.passed and v.n_clusters == 50
    charge, verdict = db.hunt
    assert json.loads(charge["reason_detail"])["size_unverified"] is True
    assert verdict["outcome"] == "PASS"
    assert json.loads(verdict["reason_detail"])["size_unverified"] is True


def test_a_weather_fail_carries_size_unverified_and_nothing_else(calibrated) -> None:
    db = _Db()
    book, truth = _book(50, seed=3)
    v = _look(db, _spec(), _buy_yes, (_sizeless(book), truth))
    assert v.public() == {"pass": False}
    charge, verdict = db.hunt
    assert json.loads(verdict["reason_detail"]) == {
        "charge_verdict_id": charge["verdict_id"], "size_unverified": True,
        # the spec's generator fingerprint (audit gap 11): a property of the spec
        "generator_fingerprint": hunt.generator_fingerprint(_spec()),
    }  # fmt: skip


def test_a_sized_nfl_look_writes_no_size_unverified_anywhere(calibrated) -> None:
    db = _nfl_db()
    book, truth = _book(50, seed=3)
    spec = _nfl_spec()
    v = _look(db, spec, _oracle(truth), (book, truth), train=_train())
    assert v.passed
    for row in db.hunt:
        assert "size_unverified" not in json.loads(row["reason_detail"])
    db = _nfl_db()
    _look(db, spec, _buy_yes, (book, truth), train=_train())
    assert json.loads(db.hunt[-1]["reason_detail"]) == {
        "charge_verdict_id": db.hunt[0]["verdict_id"],
        "generator_fingerprint": hunt.generator_fingerprint(spec),
    }


def test_a_sized_spec_on_a_sizeless_source_fills_nothing(calibrated) -> None:
    """Never inferred: without the declared mode, a sizeless TRAIN fails control (b)."""
    db = _nfl_db()
    with pytest.raises(SpecRefused, match="b_oracle"):
        _freeze(db, spec=_nfl_spec(), rule=_buy_yes, train=_sizeless_train())
    assert db.hunt == []
    r = _freeze(_Db(), spec=_spec(), rule=_buy_yes, train=_sizeless_train())
    assert r.fingerprint == hunt.spec_fingerprint(_spec(), CARD, _buy_yes)


# ── the TRAIN estimate: one implementation ─────────────────────────────────────


def _r(fills: list[hunt.Fill], truth: dict[str, str]) -> float:
    per = hunt.cluster_pnl(fills, truth, {})
    return sum(per.values()) / sum(hunt.cluster_contracts(fills, truth).values())


def test_train_estimate_is_net_cents_per_settled_contract() -> None:
    book, truth = _train()
    fills = hunt.run_rule(_buy_yes, book, quote_max_age_s=120, census={}, declared_size=1)
    r = hunt.train_estimate(_nfl_spec(), _buy_yes, book, truth)
    assert r is not None and r == pytest.approx(_r(fills, truth)) and r > 0
    # by hand: YES at 45 that settles YES, 1 contract, the fee and the 1c buffer
    one = Book.build([_d(1, ("A",))], [_s("A", -5, 38, 40), _s("A", 1, 43, 45)])
    assert hunt.train_estimate(_nfl_spec(), _buy_yes, one, {"A": "YES"}) == (
        55 - kalshi_fee_cents(45, 1) - 1
    )
    assert hunt.train_estimate(_spec(), _buy_yes, one, {"A": "YES"}) == (
        60 - kalshi_fee_cents(40, 1) - 1  # weather: the trigger quote's ask, 40
    )
    slip = _nfl_spec(trade_rule={"size": 1, "slippage_c": 3})
    assert (
        hunt.train_estimate(slip, _buy_yes, one, {"A": "YES"}) == 55 - kalshi_fee_cents(45, 1) - 3
    )


def test_train_estimate_is_none_when_no_contract_settles() -> None:
    book, truth = _train()
    assert hunt.train_estimate(_nfl_spec(), _buy_yes, book, {}) is None
    assert hunt.train_estimate(_nfl_spec(), lambda rows: [], book, truth) is None
    one = Book.build([_d(1, ("A",))], [_s("A", -5, 38, 40), _s("A", 1, 43, 45)])
    assert hunt.train_estimate(_nfl_spec(), _buy_yes, one, {"A": "VOID"}) is None


def test_train_estimate_reads_the_fill() -> None:
    book, truth = _sizeless_train()
    assert hunt.train_estimate(_nfl_spec(), _buy_yes, book, truth) is None  # nothing fills
    # the _train fixture quotes one price before and after: the trigger fill is the same ask
    assert hunt.train_estimate(_spec(), _buy_yes, book, truth) == pytest.approx(
        hunt.train_estimate(_nfl_spec(), _buy_yes, *_train())
    )


def test_train_problems_uses_train_estimate(monkeypatch) -> None:
    book, truth = _train()
    assert hunt.train_problems(_spec(), _buy_yes, book, truth) == []
    monkeypatch.setattr(hunt, "train_estimate", lambda *a, **k: 1.0)
    (p,) = hunt.train_problems(_spec(), _buy_yes, book, truth)
    assert "0.5 x the TRAIN estimate 1c" in p
    monkeypatch.setattr(hunt, "train_estimate", lambda *a, **k: None)
    (p,) = hunt.train_problems(_spec(), _buy_yes, book, truth)
    assert "settles no TRAIN trade" in p


# ── the import direction (tau, PLAN §20): hunt_spec -> hunt, never the reverse ─────


def test_hunt_does_not_import_hunt_spec() -> None:
    """decision_time_problems lives in hunt.py and hunt_spec calls it, so hunt.py may never
    import hunt_spec (a cycle): neither in its own imports nor through any it makes."""
    import ast
    import subprocess
    import sys
    from pathlib import Path

    src = Path(hunt.__file__).read_text()
    names: list[str] = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names += [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
    assert not [n for n in names if "hunt_spec" in n], names
    code = "import sys, sibyl.research.hunt; print('sibyl.research.hunt_spec' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False", out


def test_an_ask_size_equal_to_the_size_fills_on_the_default_path() -> None:
    book = Book.build([_d(1, ("A",))], [_s("A", -5, 38, 40, size=2), _s("A", 1, 43, 45, size=2)])
    fills, census = _run(book, lambda rows: [(r.ticker, "YES", 2) for r in rows])
    assert [(f.ask, f.size) for f in fills] == [(45, 2)] and census == {}
    fills, census = _run(book, lambda rows: [(r.ticker, "YES", 3) for r in rows])
    assert fills == [] and census == {"ask_size_short": 1}


def test_control_a_runs_in_the_trigger_fill_too() -> None:
    """A crossed trigger quote AT decision_ts: the venue-identity control sees and fills it
    only in the trigger fill (so (a) fails loudly there, with its one trade)."""
    book = Book.build([_d(1, ("A",))], [_s0("A", 0, 60, 50)])
    kw = {
        "quote_max_age_s": 120,
        "test": "bootstrap_t",
        "b": hunt.live_b(0.05),
        "domain": "weather",
    }
    a = hunt.controls_ab(book, {"A": "YES"}, **kw, size_unverified=True, fill_at_trigger=True)[0]
    assert (a.name, a.ok, a.detail.split(",")[0]) == ("a_venue_identity", False, "1 trades")
    a = hunt.controls_ab(book, {"A": "YES"}, **kw, size_unverified=True)[0]
    assert (a.ok, a.detail.split(",")[0]) == (True, "0 trades")
