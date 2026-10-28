"""The RSI hunt harness (``sibyl.research.hunt``, PLAN.md PR1): its guards, each pinned
from both sides.

The guards: look-ahead is strict (a quote at decision_ts is not visible), the fill is the
NEXT snapshot's ask, the fee is charged at the declared size, the α charge is written
before the holdout is read, a FAIL reveals the pass bit only, the ledger counts by stage,
and controls (a)-(d) run before any charge.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import inspect
import json
import math
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research import hunt, hunt_clusters
from sibyl.research.hunt import Book, Decision, DecisionRow, Snapshot, SpecRefused
from sibyl.research.verdicts import _INSERT

REPO = Path(__file__).resolve().parents[3]
T0 = datetime(2026, 10, 15, 18, 0, tzinfo=UTC)


def _s(ticker: str, secs: float, bid: int | None, ask: int | None, size: int = 5) -> Snapshot:
    return Snapshot(ticker, T0 + timedelta(seconds=secs), bid, ask, size, size)


def _d(
    i: int, tickers: tuple[str, ...], *, secs: float = 0.0, cluster: str | None = None
) -> Decision:
    return Decision(f"d{i}", T0 + timedelta(seconds=secs), cluster or f"c{i}", tickers)


def _buy_yes(rows):
    return [(r.ticker, "YES", 1) for r in rows]


# ── the schedule ───────────────────────────────────────────────────────────────


def test_alpha_schedule_is_the_plan_values() -> None:
    assert round(hunt.alpha_i(1), 4) == 0.0304
    assert round(hunt.alpha_i(2), 4) == 0.0076
    assert round(hunt.alpha_i(5), 4) == 0.0012
    assert round(hunt.alpha_i(10), 4) == 0.0003
    assert math.isclose(sum(hunt.alpha_i(i) for i in range(1, 200_000)), 0.05, rel_tol=1e-4)
    with pytest.raises(ValueError):
        hunt.alpha_i(0)


def test_resample_counts() -> None:
    assert hunt.b_for(hunt.alpha_i(1), hunt.VALIDATE_B_NUMERATOR) == math.ceil(
        10_000 / hunt.alpha_i(1)
    )
    assert (hunt.SIZE_REPS_FLOOR, hunt.POWER_REPS, hunt.POWER_FLOOR) == (2_000, 500, 0.80)
    assert (hunt.QUOTE_MAX_AGE_S_DEFAULT, hunt.TARGET_CAP_C) == (120, 5.0)


def test_the_buffer_is_the_nfl_scorers() -> None:
    """PLAN §6 reuse: the 1¢ buffer is score_nfl_prop_history's pre-registered one."""
    path = REPO / "scripts" / "score_nfl_prop_history.py"
    spec = importlib.util.spec_from_file_location("_snph", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_snph"] = mod  # its dataclasses resolve their module at decoration time
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop("_snph", None)
    assert hunt.SLIPPAGE_BUFFER_CENTS == mod.SLIPPAGE_BUFFER_CENTS == 1


# ── look-ahead ─────────────────────────────────────────────────────────────────


def test_a_quote_at_decision_ts_is_not_visible_and_one_just_before_is() -> None:
    book = Book.build([_d(1, ("A", "B"))], [_s("A", 0.0, 40, 42), _s("B", -0.001, 40, 42)])
    census: dict[str, int] = {}
    rows = hunt.visible_rows(book, book.decisions[0], quote_max_age_s=120, census=census)
    assert [r.ticker for r in rows] == ["B"]
    assert census == {"no_visible_quote": 1}


def test_features_stamped_at_decision_ts_refuse_the_run() -> None:
    d = Decision("d1", T0, "c1", ("A",), {"x": 1}, features_as_of=T0)
    book = Book.build([d], [_s("A", -10, 40, 42)])
    with pytest.raises(SpecRefused, match="look-ahead"):
        hunt.visible_rows(book, d, quote_max_age_s=120, census={})
    ok = Decision("d1", T0, "c1", ("A",), {"x": 1}, features_as_of=T0 - timedelta(microseconds=1))
    assert hunt.visible_rows(
        Book.build([ok], [_s("A", -10, 40, 42)]), ok, quote_max_age_s=120, census={}
    )


@pytest.mark.parametrize(("age", "visible"), [(120.0, True), (120.001, False)])
def test_a_quote_older_than_quote_max_age_is_stale(age: float, visible: bool) -> None:
    book = Book.build([_d(1, ("A",))], [_s("A", -age, 40, 42)])
    census: dict[str, int] = {}
    rows = hunt.visible_rows(book, book.decisions[0], quote_max_age_s=120, census=census)
    assert bool(rows) is visible
    assert census == ({} if visible else {"stale_quote": 1})


# ── fills ──────────────────────────────────────────────────────────────────────


def test_the_fill_is_the_next_snapshots_ask_never_the_visible_one() -> None:
    book = Book.build(
        [_d(1, ("A",))], [_s("A", -5, 38, 40), _s("A", 0.0, 43, 45), _s("A", 30, 50, 52)]
    )
    (fill,) = hunt.run_rule(_buy_yes, book, quote_max_age_s=120, census={})
    assert (fill.ask, fill.fee_cents) == (45, kalshi_fee_cents(45, 1))


def test_a_no_is_bought_at_100_minus_the_yes_bid_with_its_size() -> None:
    s = Snapshot("A", T0, 60, 63, yes_bid_size=7, yes_ask_size=2)
    assert s.ask("NO") == (40, 7) and s.ask("YES") == (63, 2)
    assert Snapshot("A", T0, None, 63).ask("NO") == (None, 0)


def test_the_fee_is_charged_once_at_the_declared_size() -> None:
    def buy3(rows):
        return [(r.ticker, "YES", 3) for r in rows]

    book = Book.build([_d(1, ("A",))], [_s("A", -5, 48, 50), _s("A", 1, 48, 50)])
    (fill,) = hunt.run_rule(buy3, book, quote_max_age_s=120, census={})
    assert fill.fee_cents == kalshi_fee_cents(50, 3) == 6  # ceil(7*3*50*50/10000) = ceil(5.25)
    assert hunt.trade_pnl_cents(fill, "YES") == 3 * (100 - 50) - 6 - 3
    assert hunt.trade_pnl_cents(fill, "NO") == 3 * (0 - 50) - 6 - 3

    def buy10(rows):
        return [(r.ticker, "YES", 10) for r in rows]

    book10 = Book.build(
        [_d(1, ("A",))], [_s("A", -5, 48, 50, size=20), _s("A", 1, 48, 50, size=20)]
    )
    (fill10,) = hunt.run_rule(buy10, book10, quote_max_age_s=120, census={})
    # ceil ONCE on the aggregate: 18¢, never 10 x ceil(1.75) = 20¢
    assert fill10.fee_cents == kalshi_fee_cents(50, 10) == 18


@pytest.mark.parametrize(
    ("snaps", "reason"),
    [
        ([_s("A", -5, 40, 42)], "no_next_snapshot"),
        ([_s("A", -5, 40, 42), _s("A", 1, 40, None)], "no_ask"),
        (
            [_s("A", -5, 40, 42), Snapshot("A", T0 + timedelta(seconds=1), 40, 42, 5, 0)],
            "ask_size_short",
        ),
    ],
    ids=["no-next", "no-ask", "short-size"],
)
def test_every_no_fill_reason_is_counted_on_its_own(snaps, reason) -> None:
    book = Book.build([_d(1, ("A",))], snaps)
    census: dict[str, int] = {}
    assert hunt.run_rule(_buy_yes, book, quote_max_age_s=120, census=census) == []
    assert census == {reason: 1}


def test_an_unsettled_fill_is_counted_and_excluded() -> None:
    book = Book.build([_d(1, ("A",))], [_s("A", -5, 40, 42), _s("A", 1, 40, 42)])
    census: dict[str, int] = {}
    fills = hunt.run_rule(_buy_yes, book, quote_max_age_s=120, census=census)
    assert hunt.cluster_pnl(fills, {}, census) == {} and census == {"unsettled": 1}


@pytest.mark.parametrize(
    "bad",
    [lambda rows: [("Z", "YES", 1)], lambda rows: [(r.ticker, "yes", 1) for r in rows],
     lambda rows: [(r.ticker, "YES", 0) for r in rows], lambda rows: [(r.ticker, "YES", 1.0) for r in rows]],
    ids=["unseen-ticker", "bad-side", "zero-size", "float-size"],
)  # fmt: skip
def test_a_rule_bug_refuses_the_run_never_reads_as_no_trade(bad) -> None:
    book = Book.build([_d(1, ("A",))], [_s("A", -5, 40, 42), _s("A", 1, 40, 42)])
    with pytest.raises(SpecRefused):
        hunt.run_rule(bad, book, quote_max_age_s=120, census={})


# ── the statistics ─────────────────────────────────────────────────────────────


def test_with_constant_contracts_the_ratio_is_the_plain_mean_per_contract() -> None:
    """SUM_VS_MEAN: one cell per game (m_g constant) reduces R to mean(T)/m, the same
    bound as the plain per-cluster mean path, divided by m."""
    t = np.array([30.0, -12.0, 45.0, 6.0, -3.0, 51.0, 18.0, -27.0])
    for m0 in (1, 3):
        lb = hunt.ratio_bootstrap_t_lb(t, np.full(t.size, m0, dtype=float), 0.05, b=2000, seed=5)
        assert lb == hunt.bootstrap_t_lb(t, 0.05, b=2000, seed=5) / m0


def test_the_ratio_weights_clusters_by_their_contracts() -> None:
    """Varying m_g: the estimate is sum T / sum m (cents per contract), never the mean of
    the per-cluster sums; at alpha 0.5 the bound sits on R."""
    rng = np.random.default_rng(3)
    m = rng.integers(1, 6, size=60).astype(float)
    t = m * 4.0 + rng.normal(0, 3, size=60) * np.sqrt(m)  # about +4¢ per contract
    r = t.sum() / m.sum()
    lb = hunt.ratio_bootstrap_t_lb(t, m, 0.5, b=20_000, seed=0)
    assert lb is not None and abs(lb - r) < 0.15 and abs(r - t.mean()) > 1.0
    tight = hunt.ratio_bootstrap_t_lb(t, m, 0.05, b=20_000, seed=0)
    assert tight is not None and tight < lb
    # a function of the (T, m) multiset: any order, the same bound
    perm = rng.permutation(60)
    assert hunt.ratio_bootstrap_t_lb(t[perm], m[perm], 0.05, b=20_000, seed=0) == tight
    with pytest.raises(ValueError):
        hunt.ratio_bootstrap_t_lb(t, np.where(m > 4, 0.0, m), 0.05, b=100, seed=0)


def test_judge_tests_cents_per_contract_when_sizes_vary() -> None:
    """A rule trading 1 or 3 contracts per cluster: the judged bound is per contract."""
    book, truth = _book_sizes()
    rule = _oracle_sized(truth)
    j = hunt.judge(rule, book, truth, test="bootstrap_t", alpha=0.5, b=4000, lb_gt_c=0.0,
                   quote_max_age_s=120, domain="weather")  # fmt: skip
    fills = hunt.run_rule(rule, book, quote_max_age_s=120, census={})
    per = hunt.cluster_pnl(fills, truth, {})
    m = hunt.cluster_contracts(fills, truth)
    r = sum(per.values()) / sum(m.values())
    assert j.lb is not None and abs(j.lb - r) < 1.5 and j.passed


@pytest.mark.parametrize(("k", "n"), [(0, 100), (0, 40), (2, 50), (10, 300)])
def test_clopper_pearson_matches_the_beta_quantile(k: int, n: int) -> None:
    from scipy.stats import beta

    assert math.isclose(
        hunt.clopper_pearson_upper(k, n, 0.05), beta.ppf(0.95, k + 1, n - k), rel_tol=1e-6
    )


def test_zero_failures_bound_is_about_three_over_n() -> None:
    assert math.isclose(
        hunt.clopper_pearson_upper(0, 100, 0.05), 1 - 0.05 ** (1 / 100), rel_tol=1e-6
    )


def test_bootstrap_t_needs_two_clusters_and_matches_the_gate_statistic() -> None:
    assert hunt.bootstrap_t_lb(np.array([5.0]), 0.05, b=100, seed=0) is None
    g = np.array([3.0, -1.0, 4.0, 1.0, 5.0, 9.0, -2.0, 6.0])
    from sibyl.research.weather_paired_gate import own_bootstrap_t_lb

    idx = np.random.default_rng(7).integers(0, g.size, size=(500, g.size))
    assert hunt.bootstrap_t_lb(g, 0.05, b=500, seed=7) == own_bootstrap_t_lb(np.sort(g), idx, 0.05)
    # a function of the multiset: any order of the same gains gives the same bound
    assert hunt.bootstrap_t_lb(g[::-1].copy(), 0.05, b=500, seed=7) == hunt.bootstrap_t_lb(
        g, 0.05, b=500, seed=7
    )


# ── freeze refusals and the fingerprint ───────────────────────────────────────


#: The rule reference every test spec declares (``signal.rule_ref``, required) and every
#: test freeze loads.
RULE_REF = "tests/unit/research/test_hunt.py:rule"


def _problems(spec: Any, card: Any = None, rule: Any = None) -> list[str]:
    return hunt.freeze_problems(spec, card or CARD, rule or _buy_yes, RULE_REF)


#: Weather's canonical trade rule (PLAN §20): one contract, size unverified (no displayed
#: size on the source). ``_spec(trade_rule=_tr(...))`` varies the current shape's.
TR = {"size": 1, "fill_mode": "size_unverified"}
#: NFL's canonical decision_time (the next-snapshot fill, sized, no fill_mode).
NFL_DT = {"anchor": "kickoff", "offset_s": hunt.NFL_OFFSET_S, "quote_max_age_s": 120}
#: The canonical shape every test spec, ledger seed and key defaults to. Each test that runs
#: the harness's fill path (freeze, a look, preflight, TRAIN checks) runs once per shape
#: (``pytest_generate_tests`` below): weather's trigger-quote, size-unverified fill and
#: NFL's sized next-snapshot fill, so neither path loses the coverage the other has.
SHAPES = ("weather", "nfl")
_SHAPE = {"domain": "weather"}


def _dom() -> str:
    """The current shape's domain (the ledger's, the keys', the lock's)."""
    return _SHAPE["domain"]


def _unverified() -> dict[str, Any]:
    """What weather's charge and verdict rows add (PLAN §20); nothing for NFL."""
    return {"size_unverified": True} if _dom() == "weather" else {}


def _clusters() -> dict[str, Any]:
    """What a weather charge records for the card's partition (tau 2026-10-23) and sources
    (B2); nothing for NFL."""
    if _dom() != "weather":
        return {}
    return {
        "cluster_partition": hunt_clusters.record(hunt_clusters.load("nws")),
        # and the sources the look reads from (B2): CARD is a ledger-export packet's
        "wx_quotes_source": {"kind": "ledger_export"},
        "wx_verdicts_source": {"sql": "wx_export_verdicts.sql"},
    }


def _tr(**kw: Any) -> dict[str, Any]:
    """The current shape's trade rule, varied by ``kw``."""
    return {**(TR if _dom() == "weather" else {"size": 1}), **kw}


_FILL_PATH = ("_freeze(", "_validate(", "hunt.validate(", "hunt.freeze(", "hunt.preflight(",
              "train_problems(", "forward_look(")  # fmt: skip


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if metafunc.module.__name__ != __name__ or not metafunc.function.__name__.startswith("test_"):
        return
    try:
        src = inspect.getsource(metafunc.function)
    except (OSError, TypeError):
        return
    if any(k in src for k in _FILL_PATH) and "_shape" in metafunc.fixturenames:
        metafunc.parametrize("_shape", SHAPES, indirect=True)


@pytest.fixture(autouse=True)
def _shape(request: pytest.FixtureRequest):
    """Set the default shape for one test (see SHAPES); weather unless parametrized."""
    _SHAPE["domain"] = getattr(request, "param", "weather")
    yield _SHAPE["domain"]
    _SHAPE["domain"] = "weather"


def _spec(**over: Any) -> dict[str, Any]:
    if _dom() == "nfl":
        over = {"domain": "nfl", "decision_time": dict(NFL_DT), "trade_rule": {"size": 1}, **over}
    spec = {
        "spec_version": "hunt-spec-1",
        "name": "test-spec",
        "domain": "weather",
        "venue_terms_checked": {"source": "venue_determination.rules", "by": "test"},
        "population": {"view": "test_view"},
        # weather's canonical shape (PLAN §20): the trigger-quote fill, size 1 unverified
        "decision_time": {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120},
        "signal": {"kind": "rule_ref", "rule_ref": RULE_REF},
        "trade_rule": {"size": 1, "fill_mode": "size_unverified"},
        "unit": {"cluster": "series×target_date", "stat": "ratio_per_contract"},
        "bar": {"name": "venue-net-v1", "test": "bootstrap_t", "lb_gt_c": 0.0},
        "detectable_effect": [{"n_clusters": 50, "decidable": True, "date_reached": "2026-11-30"}],
        "target_effect_c": 5.0,
        # the fixtures' asks run 31-71c (a 30-70c mid, 2c wide)
        "calibration": {"price_band": [30, 72], "rho": 0.0, "trades_per_cluster": 1},
        "mechanism": "prose",
        "provenance": {"inspired_by_data_seen": []},
    }
    spec.update(over)
    return spec


def _nfl_spec(**over: Any) -> dict[str, Any]:
    """A sized NFL spec (the next-snapshot fill, the harness's default path)."""
    return _spec(**{"domain": "nfl", "decision_time": dict(NFL_DT), "trade_rule": {"size": 1},
                    **over})  # fmt: skip


CARD = {
    "window_id": "wx-2026-10",
    "season_id": "wx-2026",
    "holdout": {"start": "2026-10-10", "end": "2026-10-20"},
    "numbers": [{"value": 3, "cite": "P001"}],
    # the packet data card's block: a weather freeze refuses without it (tau 2026-10-23)
    "cluster_partition": hunt_clusters.load("nws").card(),
}


@pytest.mark.parametrize(
    ("over", "card", "needle"),
    [
        ({"venue_terms_checked": {}}, CARD, "venue_terms_checked"),
        ({"bar": {"test": "bootstrap_t", "incumbent": "weather_v2"}}, CARD, "incumbent"),
        ({}, {**CARD, "numbers": [{"value": 3}]}, "uncited"),
        ({"detectable_effect": [{"n_clusters": 50, "decidable": "marginal"}]}, CARD, "decidable"),
        ({"detectable_effect": [{"n_clusters": 40, "decidable": True}]}, CARD, "50-cluster floor"),
        ({"signal": {"rule_digest": "0" * 64}}, CARD, "rule_digest"),
        ({"bar": {"test": "t_test"}}, CARD, "bar.test"),
        ({"spec_version": "hunt-spec-0"}, CARD, "spec_version"),
        ({"domain": "meta"}, CARD, "closed domain set"),
        ({"unit": {}}, CARD, "unit.cluster"),
        ({"unit": {"cluster": "game"}}, CARD, "unit.stat"),
        ({"unit": {"cluster": "game", "stat": "mean_of_sums"}}, CARD, "unit.stat"),
        ({"target_effect_c": 6.0}, CARD, "target_effect_c"),
        ({"target_effect_c": 0}, CARD, "target_effect_c"),
        ({}, {**CARD, "holdout": {}}, "holdout"),
    ],
    ids=["no-terms", "incumbent", "uncited", "no-decidable",
        "below-floor", "digest-mismatch", "bad-test",
         "version", "domain", "no-cluster", "no-stat", "mean-of-sums", "target-over-5", "target-zero", "no-holdout"],
)  # fmt: skip
def test_freeze_refuses(over, card, needle) -> None:
    problems = _problems(_spec(**over), card)
    assert problems and any(needle in p for p in problems), problems


def test_a_clean_spec_freezes_and_a_matching_rule_digest_is_accepted() -> None:
    assert _problems(_spec()) == []
    sig = {"kind": "rule_ref", "rule_ref": RULE_REF, "rule_digest": hunt.rule_digest(_buy_yes)}
    assert _problems(_spec(signal=sig)) == []


def _buy_yes_reformatted(rows):
    # a comment, and other formatting: the same rule
    return [ (r.ticker,  "YES", 1)   for r in rows ]  # fmt: skip


def _buy_yes_reformatted_inner(rows):
    return [(r.ticker, "YES", 1) for r in rows]


#: The HARNESS fingerprint of the W43 attempt-3 specs (catalog rule) on one card, per kind,
#: computed from origin/main's bytes (92ff82e94) before the generator fingerprint moved into
#: hunt (audit gap 11): moving that code must not move this key.
#:
#: RE-PINNED (2026-10-25: whole-module docstring-blind identity after the narrowing was
#: reverted, tau ruling). Versus b7776d164's code on the same specs, exactly two identity
#: fields moved: "module" is the WHOLE hunt_rules module AST with its docstrings stripped
#: (b7776d164 hashed it with its 7 docstrings), and "globals" ADDS the same-module helpers
#: the rule reaches (two_sided, ttc_hours -> _close) by their own identity; "function",
#: "closure", "defaults" and "kwdefaults" are byte-identical. Was G1 (3228f5ca...,
#: c14d2a6b...), G2 (c5355fa7..., e764af0e...) at b7776d164; the interim narrow-identity pins
#: (G1 5e5f96bf..., c3d48c5c...; G2 38eb85d4..., 41eb5ed4...) are void.
#:
#: RE-PINNED ONCE MORE (2026-10-27, #2716: one rule per module). Versus 80b8817c2 on the
#: same specs: "function", "closure", "defaults" and "kwdefaults" are byte-identical;
#: "module" is now band_ttc_side's OWN module (hunt_rules/band_ttc_side.py), "globals" binds
#: the same two helpers (two_sided, ttc_hours), now written in hunt_rules._common, and the
#: new "imports" field is ["._common"] (its docstring-blind text: a shared helper's CODE
#: joins its importers' identity, tau ruling 2026-10-27). Was G1 (dee2d52a..., a4b62104...),
#: G2 (3bf70d46..., 54958c67...). From here on, adding a catalog rule (a new module and one
#: _ENTRIES line) must NOT move these; an edit to band_ttc_side.py or _common.py code DOES.
_HARNESS_FP_PINS = {
    "G1": ("6df8ecd81b8f7e0bc452b257621fffd56d6592d0e11aa2572cde457c4c09c2c0",
           "5bab25be34386171d98f64b6a410f941641349889bcb43ac4b47b1df42468215"),
    "G2": ("f4211d4c3e77268ac8e7ef8226e8868c8514e9d1694d20d1666eedcc83fcbeaf",
           "9710cf5bcfc85b6d2c2495dd6df213ae061b7e73906cf6a861bb0fd07ee3b20a"),
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(_HARNESS_FP_PINS))
def test_gap11_the_harness_fingerprint_values_did_not_move(name: str) -> None:
    from sibyl.research import hunt_rules

    path = Path(__file__).resolve().parent / "fixtures/hunt_weather_w43_attempt3/specs.json"
    spec = json.loads(path.read_text())["specs"][name]
    card = {"window_id": "wx-2026-w44", "season_id": "wx-2026",
            "holdout": {"start": "2026-10-25", "end": "2026-11-01"}}  # fmt: skip
    rule = hunt_rules.rule_for(spec)
    got = tuple(hunt.spec_fingerprint(spec, card, rule, k) for k in ("validate", "forward"))
    assert got == _HARNESS_FP_PINS[name]


def test_the_fingerprint_is_every_trade_field_and_never_formatting() -> None:
    fp = hunt.spec_fingerprint(_spec(), CARD, _buy_yes)
    assert fp == hunt.spec_fingerprint(
        _spec(name="renamed", mechanism="other prose"), CARD, _buy_yes
    )
    assert fp == hunt.spec_fingerprint(_spec(), {**CARD, "numbers": []}, _buy_yes)
    assert fp != hunt.spec_fingerprint(_spec(trade_rule={"size": 2}), CARD, _buy_yes)
    assert fp != hunt.spec_fingerprint(
        _spec(unit={"cluster": "game", "stat": "ratio_per_contract"}), CARD, _buy_yes
    )
    assert fp != hunt.spec_fingerprint(_spec(), {**CARD, "window_id": "w2"}, _buy_yes)

    def _sell(rows):
        return [(r.ticker, "NO", 1) for r in rows]

    assert fp != hunt.spec_fingerprint(_spec(), CARD, _sell)
    # the AST ignores comments, whitespace and the function's own name
    a = hunt.rule_ast_digest(_buy_yes_reformatted)
    b = hunt.rule_ast_digest(_buy_yes_reformatted_inner)
    assert a != b  # the name is part of the AST...
    import ast as _ast
    import inspect as _inspect
    import textwrap as _tw

    def _body(f):
        tree = _ast.parse(_tw.dedent(_inspect.getsource(f)))
        return _ast.dump(tree.body[0].body[-1], include_attributes=False)

    assert _body(_buy_yes_reformatted) == _body(
        _buy_yes_reformatted_inner
    )  # ...the body is formatting-free


def test_the_digest_is_byte_identity() -> None:
    base = hunt.spec_digest(_spec(), CARD, _buy_yes)
    assert hunt.spec_digest(_spec(), CARD, _buy_yes) == base
    assert hunt.spec_digest(_spec(name="x"), CARD, _buy_yes) != base


# ── controls (a) and (b) ───────────────────────────────────────────────────────


def _book(n_clusters: int, *, seed: int = 0, start_h: int = 0) -> tuple[Book, dict[str, str]]:
    """``n_clusters`` decisions, one ticker each, quoted (bid/ask 2¢ wide) at a mid drawn
    from 30-70¢ before and after; outcomes a fair coin, so buying YES has no edge."""
    rng = np.random.default_rng(seed)
    decisions, snaps, outcomes = [], [], {}
    for i in range(n_clusters):
        t = f"T{seed}_{i}"
        price = int(rng.integers(30, 71))
        secs = (start_h + i) * 3600
        decisions.append(
            Decision(f"d{seed}_{i}", T0 + timedelta(seconds=secs), f"c{seed}_{i}", (t,))
        )
        snaps += [_s(t, secs - 5, price - 1, price + 1), _s(t, secs + 1, price - 1, price + 1)]
        outcomes[t] = "YES" if rng.random() < 0.5 else "NO"
    return Book.build(decisions, snaps), outcomes


def _book_sizes() -> tuple[Book, dict[str, str]]:
    book, truth = _book(50, seed=9)
    return book, truth


def _oracle_sized(truth: dict[str, str]):
    def rule(rows):
        out = []
        for r in rows:
            side = truth[r.ticker]
            ask, size = r.quote.ask(side)
            if ask is not None and ask <= 95:
                out.append((r.ticker, side, 3 if int(r.ticker.rsplit("_", 1)[1]) % 2 else 1))
        return out

    return rule


def _train() -> tuple[Book, dict[str, str]]:
    """A TRAIN slice dated before the holdout (T0 is 2026-10-15; shift back 30 days) that
    carries an edge for the test rule (buying YES): every TRAIN ticker settled YES, so the
    ADR-032 §6 plausibility cap (0.5 x the TRAIN estimate) admits a 5c target."""
    book, coin = _train_coin()
    return book, dict.fromkeys(coin, "YES")


def _train_coin() -> tuple[Book, dict[str, str]]:
    """The TRAIN slice with fair-coin outcomes: buying YES has no edge on it."""
    book, out = _book(50, seed=1)
    early = [
        Decision(d.decision_id, d.decision_ts - timedelta(days=30), d.cluster, d.tickers)
        for d in book.decisions
    ]
    snaps = [Snapshot(s.ticker, s.observed_at - timedelta(days=30), s.yes_bid, s.yes_ask, s.yes_bid_size, s.yes_ask_size)
             for v in book.snapshots.values() for s in v]  # fmt: skip
    return Book.build(early, snaps), out


def test_control_a_venue_identity_makes_no_trade_and_fails() -> None:
    book, outcomes = _book(50)
    a, _ = hunt.controls_ab(
        book, outcomes, quote_max_age_s=120, test="bootstrap_t", b=4000, domain="weather"
    )
    assert a.name == "a_venue_identity" and a.ok and a.detail.startswith("0 trades")


def test_control_b_the_oracle_passes() -> None:
    book, outcomes = _book(50)
    _, b = hunt.controls_ab(
        book, outcomes, quote_max_age_s=120, test="bootstrap_t", b=4000, domain="weather"
    )
    assert b.name == "b_oracle" and b.ok


def test_control_b_fails_when_the_slice_cannot_show_even_an_oracle() -> None:
    book, outcomes = _book(1)
    _, b = hunt.controls_ab(
        book, outcomes, quote_max_age_s=120, test="bootstrap_t", b=4000, domain="weather"
    )
    assert not b.ok


# ── calibration (c) and (d) ────────────────────────────────────────────────────


def test_the_size_check_parameters_are_the_adrs() -> None:
    assert hunt.size_reps(0.05) == 40_000 and hunt.size_reps(hunt.alpha_i(1)) == 65_798
    assert math.isclose(hunt.size_limit(0.05), 0.05 * (1 + 2 / math.sqrt(2000)))
    assert hunt.live_b(hunt.alpha_i(1)) == math.ceil(10_000 / hunt.alpha_i(1))
    # the window bound closes with the slack (ADR-032 A2)
    assert sum(hunt.size_limit(hunt.alpha_i(i)) for i in range(1, 11)) <= 0.05


def test_boundary_null_is_net_zero() -> None:
    p = hunt.breakeven_p(50, 1)
    assert math.isclose(100 * p - 50 - kalshi_fee_cents(50, 1) - 1, 0.0, abs_tol=1e-9)


def test_the_size_check_holds_on_boundary_nulls_with_the_live_test() -> None:
    c = hunt.size_check(
        test="bootstrap_t", n=20, price=50, size=1, rho=0.0, trades_per_cluster=1,
        alpha=0.05, reps=400,
    )  # fmt: skip
    assert c.kind == "size" and c.b == hunt.live_b(0.05) and c.reps == 400
    assert c.distinct <= 21  # one trade per cluster: at most n + 1 multisets, memoized
    assert c.ok, c


def test_the_size_check_catches_a_test_that_is_too_liberal(monkeypatch) -> None:
    """It bites: a bound that ignores its alpha (always the mean) passes far more than
    alpha of the boundary nulls."""
    monkeypatch.setattr(hunt, "live_bound", lambda test, g, c, m, a: float(g.mean()))
    c = hunt.size_check(
        test="bootstrap_t", n=20, price=50, size=1, rho=0.0, trades_per_cluster=1,
        alpha=0.05, reps=400,
    )  # fmt: skip
    assert not c.ok and c.rate > 0.3


def test_power_plants_the_specs_own_target(monkeypatch) -> None:
    """(d) at the capped 5¢ target and n=40 has no power: refused. The planted probability
    is the boundary plus the target (never a fixed +3¢)."""
    seen: list[float] = []
    real = hunt._simulated_rate

    def spy(**kw):
        seen.append(kw["p_win"])
        return real(**kw)

    monkeypatch.setattr(hunt, "_simulated_rate", spy)
    c = hunt.power_check(
        test="bootstrap_t", n=40, price=50, size=1, rho=0.0, trades_per_cluster=1,
        alpha=hunt.alpha_i(1), target_c=5.0, reps=60,
    )  # fmt: skip
    assert not c.ok and c.kind == "power"
    assert math.isclose(seen[0], hunt.breakeven_p(50, 1) + 0.05)


def test_power_passes_at_or_above_eighty_percent(monkeypatch) -> None:
    monkeypatch.setattr(hunt, "live_bound", lambda test, g, c, m, a: 1.0)
    c = hunt.power_check(
        test="bootstrap_t", n=10, price=50, size=1, rho=0.0, trades_per_cluster=1,
        alpha=hunt.alpha_i(1), target_c=5.0, reps=20,
    )  # fmt: skip
    assert c.ok and c.rate == 1.0


def test_calibration_runs_smoke_certificate_and_power_and_is_cached(tmp_path, monkeypatch) -> None:
    # Test-sized B: at production (B ~ 329k at alpha_1) this ran ~4.1s at -n 0; the cache
    # keys carry live_b() at call time, so the pin is unchanged. Production B is pinned by
    # test_resample_counts.
    monkeypatch.setattr(hunt, "VALIDATE_B_NUMERATOR", 1_000)  # production 10_000
    cache = hunt.CalibrationCache(tmp_path / "cal.json")
    key = hunt.calibration_key(_spec())
    a = hunt.alpha_i(1)
    first = hunt.calibrate(key, alpha=a, target_c=5.0, cache=cache, reps_override=60, power_reps=20)
    assert [(c.kind, c.alpha, c.price) for c in first] == [
        ("size_smoke", 0.05, 51), ("size", a, 30), ("size", a, 51), ("size", a, 72), ("power", a, 51),
    ]  # fmt: skip

    class _Ran(Exception):
        pass

    def _ran(**kw: Any) -> Any:
        raise _Ran

    assert [c.method for c in first] == [hunt.SIZE_METHOD_MULTINOMIAL] * 4 + [
        hunt.SIZE_METHOD_INDEX
    ]  # the bootstrap-t's size checks by counts (tpc 1: K = 2), power by index
    monkeypatch.setattr(hunt, "size_check", _ran)
    monkeypatch.setattr(hunt, "size_certificate", _ran)  # (not in the count digest)
    monkeypatch.setattr(hunt, "power_check", _ran)
    assert (
        hunt.calibrate(key, alpha=a, target_c=5.0, cache=cache, reps_override=60, power_reps=20)
        == first
    )
    with pytest.raises(_Ran):  # another level: its own certificate
        hunt.calibrate(
            key, alpha=hunt.alpha_i(2), target_c=5.0, cache=cache, reps_override=60, power_reps=20
        )
    other = hunt.CalibrationKey(**{**key.__dict__, "statistic_digest": "changed"})
    with pytest.raises(_Ran):  # a changed statistic misses
        hunt.calibrate(other, alpha=a, target_c=5.0, cache=cache, reps_override=60, power_reps=20)


# ── a transactional fake of research_verdicts ──────────────────────────────────

_COLUMNS = [c.strip() for c in re.search(r"INSERT INTO research_verdicts \((.*?)\)", _INSERT, re.S).group(1).split(",")]  # type: ignore[union-attr]  # fmt: skip


class _Db:
    """research_verdicts in memory, behind ``transaction()``: the ledger SELECT, the
    advisory lock and the strict INSERT (UNIQUE idempotency_key), committed only when the
    transaction exits cleanly. ``log`` orders every committed write and every read."""

    def __init__(
        self, *, season: str | None = "wx-2026", clock_end: str = "2026-12-31",
        window: str | None = "wx-2026-10", units: int = 60,
    ) -> None:  # fmt: skip
        self.rows: list[dict[str, Any]] = []
        self.log: list[str] = []
        #: advisory locks held by an open transaction (lock key -> its connection)
        self.held: dict[str, Any] = {}
        self.fail_reads = False
        self.fail_writes = False
        self.stale_reads = 0  # the next N ledger reads see no charge (a racing freeze)
        if season:  # the operator's open season (ADR-032 B2)
            self.add(stage="season_open", outcome="ABANDONED", reason_code="season_open",
                     idempotency_key=f"hunt-season:{_dom()}:{season}",
                     reason_detail=json.dumps({"season": season, "clock_end": clock_end}))  # fmt: skip
        if window:  # the operator's window record for CARD's window (ADR-032 §3)
            _window_row(self, window, "2026-10-10", "2026-10-20", units=units)

    @property
    def hunt(self) -> list[dict[str, Any]]:
        """Every row but the operator's season and window records: what a freeze or a look
        wrote."""
        return [r for r in self.rows if r["stage"] not in ("season_open", "window_open")]

    @contextlib.contextmanager
    def transaction(self):
        pending: list[dict[str, Any]] = []
        conn = _Conn(self, pending)
        try:
            yield conn
            for r in pending:
                self.rows.append(r)
                self.log.append(f"write:{r['stage']}:{r['outcome']}")
        finally:  # a transaction's advisory locks are released at its end
            for k in [k for k, c in self.held.items() if c is conn]:
                del self.held[k]

    def add(self, **row: Any) -> None:
        base = dict.fromkeys(_COLUMNS)
        base.update(
            subject_kind="hunt_spec", domain=_dom(), idempotency_key=f"seed{len(self.rows)}"
        )
        base.update(row)
        self.rows.append(base)


def _nfl_db() -> _Db:
    """The operator's season and CARD's window recorded for NFL (the sized domain)."""
    db = _Db(season=None, window=None)
    db.add(domain="nfl", stage="season_open", outcome="ABANDONED", reason_code="season_open",
           idempotency_key="hunt-season:nfl:wx-2026",
           reason_detail=json.dumps({"season": "wx-2026", "clock_end": "2026-12-31"}))  # fmt: skip
    db.add(domain="nfl", stage="window_open", outcome="ABANDONED", reason_code="window_open",
           idempotency_key="hunt-window:nfl:wx-2026-10", write_trigger="operator",
           reason_detail=json.dumps({"window": "wx-2026-10",
                                     "holdout": {"start": "2026-10-10", "end": "2026-10-20"},
                                     "season": "wx-2026", "units": 60, "status": "open"}))  # fmt: skip
    return db


class _Conn:
    def __init__(self, db: _Db, pending: list[dict[str, Any]]) -> None:
        self.db, self.pending = db, pending

    @contextlib.contextmanager
    def cursor(self):
        yield _Cur(self.db, self.pending, self)


class _WouldBlock(RuntimeError):
    """The advisory lock is held by another open transaction: in PG this waits for it."""


class _Cur:
    def __init__(self, db: _Db, pending: list[dict[str, Any]], conn: Any = None) -> None:
        self.db, self.pending, self.out, self.conn = db, pending, None, conn

    def execute(self, sql: str, params: Any = None) -> None:
        if "pg_advisory_xact_lock" in sql:
            holder = self.db.held.get(params[0])
            if holder is not None and holder is not self.conn:
                raise _WouldBlock(params[0])  # in-process, waiting would never end
            self.db.held[params[0]] = self.conn
            self.db.log.append(f"lock:{params[0]}")
        elif sql.lstrip().startswith("SELECT") and "research_verdicts" in sql:
            if self.db.fail_reads:
                raise RuntimeError("PG down")
            kind, domain = params
            if self.db.stale_reads:
                self.db.stale_reads -= 1
                # a racing freeze misses the other charges, never the operator's records
                rows = [r for r in self.db.rows if r["stage"] in ("season_open", "window_open")]
                self.out = [tuple(r.get(c) for c in hunt._LEDGER_COLUMNS) for r in rows]
                return
            rows = [
                r
                for r in self.db.rows + self.pending
                if r["subject_kind"] == kind and r["domain"] == domain
            ]
            self.out = [tuple(r.get(c) for c in hunt._LEDGER_COLUMNS) for r in rows]
        elif sql.lstrip().startswith("INSERT"):
            if self.db.fail_writes:
                raise RuntimeError("PG down")
            row = dict(zip(_COLUMNS, params, strict=True))
            if any(
                r["idempotency_key"] == row["idempotency_key"] for r in self.db.rows + self.pending
            ):
                self.out = None
                return
            row["verdict_id"] = len(self.db.rows) + len(self.pending) + 1
            self.pending.append(row)
            self.out = (row["verdict_id"],)
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.out

    def fetchall(self):
        return self.out


def _window_row(db: _Db, window: str, start: str, end: str, *, units: int = 60,
                season: str = "wx-2026") -> None:  # fmt: skip
    """The operator's ``window_open`` record (ADR-032 §3), as ``hunt.open_window`` writes it."""
    db.add(stage="window_open", outcome="ABANDONED", reason_code="window_open",
           idempotency_key=f"hunt-window:{_dom()}:{window}", write_trigger="operator",
           reason_detail=json.dumps({"window": window, "holdout": {"start": start, "end": end},
                                     "season": season, "units": units, "status": "open"}))  # fmt: skip


_OWN_KEY: Any = object()


def _key(subject: str) -> str:
    """A hand-built charge row's own generator key (another idea), as ``_claim`` writes
    one on every charge: a fixture without it is a LEGACY row, which freeze refuses."""
    return hashlib.sha256(subject.encode()).hexdigest()


def _charge_row(db: _Db, *, window: str = "wx-2026-10", fp: str | None = None, start="2026-10-10", end="2026-10-20", gen_fp: Any = _OWN_KEY) -> None:  # fmt: skip
    """Another spec's committed validate charge, as ``hunt._claim`` writes it: carrying ITS
    OWN generator fingerprint (a distinct idea), or ``gen_fp`` (None: a legacy row, the
    field absent)."""
    subject = fp or f"other{len(db.rows)}"
    detail: dict[str, Any] = {"window": window}
    if gen_fp is _OWN_KEY:
        detail[hunt.GENERATOR_FINGERPRINT] = _key(subject)
    elif gen_fp is not None:
        detail[hunt.GENERATOR_FINGERPRINT] = gen_fp
    db.add(stage="validate_charge", outcome="INSUFFICIENT", reason_code="BUDGET_CHARGED_PRE_READ",
           subject_fingerprint=subject, reason_detail=json.dumps(detail),
           bar=json.dumps({"window": {"start": start, "end": end}}))  # fmt: skip


def _only_the_graveyard_row(db: _Db) -> None:
    """A spec undecidable at freeze spends no alpha: its ONE row is the graveyard's
    (ABANDONED, UNDECIDABLE_AT_FREEZE, the table attached), never a charge."""
    (row,) = db.hunt
    assert (row["stage"], row["outcome"], row["reason_code"]) == (
        "freeze", "ABANDONED", "UNDECIDABLE_AT_FREEZE",
    )  # fmt: skip
    assert "detectable_effect" in json.loads(row["reason_detail"])
    assert hunt.window_state(db.hunt, "wx-2026-10").charges == 0


@pytest.fixture()
def calibrated(monkeypatch):
    """Calibration stubbed to pass (its own tests above run it for real), so a freeze
    test is about the ledger, not the simulation's cost."""
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


TODAY = date(2026, 10, 19)
#: The hunt's clock in these tests: 12:00 ET on TODAY (T0 + 94h).
REG = datetime(2026, 10, 19, 16, 0, tzinfo=UTC)


def _set_clock(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    """The hunt reads the clock through ``hunt._utcnow`` only: a test sets it here."""
    monkeypatch.setattr(hunt, "_utcnow", lambda: at)


@pytest.fixture(autouse=True)
def _hunt_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test runs on TODAY's clock (REG) unless it sets another."""
    _set_clock(monkeypatch, REG)


def no_sd_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sd-ratio guard stubbed to "not applicable". The ledger, look and fill tests run
    on synthetic TRAIN books (every ticker settled one way, asks spread over 31-71c) that
    the one-price simulation cannot model, so the guard would refuse every freeze before
    the behaviour under test. The guard itself, its wiring into freeze and preflight and
    its unburied refusal are pinned in test_hunt_sd_guard.py, which never takes this."""
    monkeypatch.setattr(hunt, "sd_guard", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _sd_guard_not_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    """:func:`no_sd_guard` for every test in THIS module."""
    no_sd_guard(monkeypatch)


#: A forward card: its window's holdout ends before the forward span (today, the clock].
FWD_CARD = {
    **CARD,
    "window_id": "wx-2026-08",
    "holdout": {"start": "2026-08-01", "end": "2026-08-31"},
}


def _freeze(db: _Db, *, spec=None, card=None, rule=_buy_yes, kind="validate", train=None,
            today=TODAY):  # fmt: skip
    """A freeze on the hunt clock (``_set_clock``; REG by default), never a caller instant."""
    tr, tr_out = train or _train()
    card = card or (CARD if kind == "validate" else FWD_CARD)
    return hunt.freeze(spec or _spec(), card, rule, train=tr, train_outcomes=tr_out, db=db,
                       cache=None, kind=kind, today=today, rule_ref=RULE_REF)  # fmt: skip


def _oracle(truth: dict[str, str]):
    """The oracle over ``truth`` and TRAIN's outcomes, so freeze's TRAIN run trades."""
    return hunt.oracle_rule({**_train()[1], **truth})


def _charges(db: _Db) -> list[dict[str, Any]]:
    return [r for r in db.hunt if r["stage"] in ("validate_charge", "forward_charge")]


# ── the ledger ─────────────────────────────────────────────────────────────────


def test_the_window_counts_charges_by_stage_never_by_outcome() -> None:
    rows = [
        {"stage": "validate_charge", "outcome": "INSUFFICIENT", "subject_fingerprint": "a", "reason_detail": {"window": "w"}},
        {"stage": "research_cycle", "outcome": "ABANDONED", "subject_fingerprint": "b", "reason_detail": {"window": "w"}},
        {"stage": "validate", "outcome": "FAIL", "subject_fingerprint": "a", "reason_detail": None},
        {"stage": "validate_charge", "outcome": "INSUFFICIENT", "subject_fingerprint": "c", "reason_detail": {"window": "other"}},
    ]  # fmt: skip
    s = hunt.window_state(rows, "w")
    assert (s.charges, s.passed, s.exposed, s.retired) == (1, False, False, False)
    assert s.charged_fingerprints == {"a"}


def test_the_window_retires_at_ten_charges_its_first_pass_or_an_exposure() -> None:
    nine = [
        {
            "stage": "validate_charge",
            "reason_detail": {"window": "w"},
            "subject_fingerprint": str(i),
        }
        for i in range(9)
    ]
    assert not hunt.window_state(nine, "w").retired
    assert hunt.window_state([*nine, {**nine[0], "subject_fingerprint": "x"}], "w").retired
    passed = [{"stage": "validate", "outcome": "PASS", "reason_detail": {"window": "w"}}]
    assert hunt.window_state(passed, "w").retired
    exposed = [
        {
            "stage": "window_retired",
            "reason_code": "HOLDOUT_EXPOSED",
            "reason_detail": {"window": "w"},
        }
    ]
    assert hunt.window_state(exposed, "w").retired


def test_k_counts_only_committed_charges() -> None:
    rows = [{"stage": "validate_charge", "subject_fingerprint": "a"}, {"stage": "forward_charge", "subject_fingerprint": "b"},
            {"stage": "forward_charge", "subject_fingerprint": "b"}, {"stage": "validate", "subject_fingerprint": "c"},
            {"stage": "screen", "subject_fingerprint": "d"}]  # fmt: skip
    assert hunt.family_k(rows) == 2


# ── FREEZE: the charge ─────────────────────────────────────────────────────────


def test_freeze_charges_slot_one_at_alpha_one(calibrated) -> None:
    db = _Db()
    r = _freeze(db)
    assert (r.kind, r.slot, r.alpha, r.n) == ("validate", 1, hunt.alpha_i(1), 50)
    (row,) = db.hunt
    assert (row["stage"], row["outcome"], row["reason_code"], row["idempotency_key"]) == (
        "validate_charge", "INSUFFICIENT", "BUDGET_CHARGED_PRE_READ", f"hunt-charge:{_dom()}:wx-2026-10:1",
    )  # fmt: skip
    assert json.loads(row["reason_detail"]) == {
        "alpha": hunt.alpha_i(1),
        "n": 50,
        "window": "wx-2026-10",
        "i": 1,
        "season": "wx-2026",
        "calibration": [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True).__dict__],
        **_unverified(),  # weather's declared fill mode (PLAN §20)
        **_clusters(),  # weather's cluster partition, the look's stamp
        # the design (c)/(d) simulated: TRAIN's cluster sizes (#2670), 50 one-trade clusters
        "cluster_sizes": [[1, 50]],
        "cluster_sizes_digest": hunt.cluster_sizes_digest(((1, 50),)),
        # the generator's key (audit gap 11): what the packet's graveyard buries by
        "generator_fingerprint": hunt.generator_fingerprint(_spec()),
        # the interpreter the identities were hashed under (#2721)
        "python_minor": hunt.python_minor(),
    }
    assert row["subject_kind"] == "hunt_spec" and f"lock:hunt:{_dom()}" in db.log


#: _train_heavy's cluster sizes: heavy-tailed, as a real population's (#2670).
HEAVY = ((1, 12), (2, 7), (3, 4), (4, 1), (8, 1))


def _train_heavy() -> tuple[Book, dict[str, str]]:
    """The TRAIN slice with its 50 decisions regrouped into clusters of HEAVY's sizes."""
    import dataclasses

    book, out = _train()
    sizes = [t for t, k in HEAVY for _ in range(k)]
    labels = [f"h{i}" for i, t in enumerate(sizes) for _ in range(t)]
    decisions = [dataclasses.replace(d, cluster=c)
                 for d, c in zip(book.decisions, labels, strict=True)]  # fmt: skip
    return Book.build(decisions, [s for v in book.snapshots.values() for s in v]), out


def test_freeze_simulates_and_records_trains_own_cluster_sizes(monkeypatch) -> None:
    """#2670: every key freeze calibrates carries the spec's TRAIN distribution, computed
    from its rule's TRAIN fills (never its declared trades_per_cluster), and the charge
    row records it."""
    keys: list[hunt.CalibrationKey] = []
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda key, **kw: keys.append(key) or ok)
    db = _Db()
    spec = _spec(calibration={"price_band": [30, 72], "rho": 0.0, "trades_per_cluster": 7})
    _freeze(db, spec=spec, train=_train_heavy())
    assert [k.cluster_sizes for k in keys] == [HEAVY]
    assert keys[0].design == hunt.DESIGN_TRAIN_SIZES and keys[0].trades_per_cluster == 7
    detail = json.loads(db.hunt[-1]["reason_detail"])
    assert detail["cluster_sizes"] == [list(p) for p in HEAVY]
    assert detail["cluster_sizes_digest"] == hunt.cluster_sizes_digest(HEAVY)


def test_train_cluster_sizes_count_settled_trades_per_cluster(monkeypatch) -> None:
    book, out = _train_heavy()
    assert hunt.train_cluster_sizes(_spec(), _buy_yes, book, out) == HEAVY
    eight = [d.tickers[0] for d in book.decisions if d.cluster == "h24"]
    assert len(eight) == 8
    part = {k: v for k, v in out.items() if k not in eight[:3]}  # 3 of its fills unsettled
    assert hunt.train_cluster_sizes(_spec(), _buy_yes, book, part) == (*HEAVY[:4], (5, 1))
    assert hunt.train_cluster_sizes(_spec(), _buy_yes, book, {}) == ()
    monkeypatch.setattr(hunt, "_train_fills", lambda *a: [])
    monkeypatch.setattr(hunt, "cluster_contracts", lambda fills, outcomes: {"c": 4})
    assert hunt.train_cluster_sizes(_spec(trade_rule={"size": 2}), _buy_yes, book, out) == ((2, 1),)
    monkeypatch.setattr(hunt, "cluster_contracts", lambda fills, outcomes: {"c": 3})
    with pytest.raises(SpecRefused, match="whole trades"):
        hunt.train_cluster_sizes(_spec(trade_rule={"size": 2}), _buy_yes, book, out)


def test_the_ith_freeze_commits_alpha_i(calibrated) -> None:
    db = _Db()
    for _ in range(3):
        _charge_row(db)
    r = _freeze(db)
    assert (r.slot, r.alpha) == (4, hunt.alpha_i(4))
    assert db.hunt[-1]["idempotency_key"] == f"hunt-charge:{_dom()}:wx-2026-10:4"


def test_a_racing_freeze_that_took_the_slot_moves_this_one_on(calibrated) -> None:
    """The first read saw no charge (i=1); under the lock the ledger shows one (another
    freeze won slot 1): this freeze retries and commits slot 2, never a second slot 1."""
    db = _Db()
    _charge_row(db)
    db.stale_reads = 2  # the window check's read and the first slot read miss the charge
    r = _freeze(db)
    assert r.slot == 2 and db.hunt[-1]["idempotency_key"] == f"hunt-charge:{_dom()}:wx-2026-10:2"


def test_a_taken_slot_key_is_never_reused(calibrated) -> None:
    """The UNIQUE key is the slot: a row already holding slot 1's key (whatever its stage)
    makes the insert a no-op, and this freeze does not claim that slot."""
    db = _Db()
    db.add(stage="something_else", outcome="ABANDONED", idempotency_key=f"hunt-charge:{_dom()}:wx-2026-10:1",
           reason_detail=json.dumps({"window": "wx-2026-10"}))  # fmt: skip
    with pytest.raises(SpecRefused, match="contended"):
        _freeze(db)
    assert len(db.hunt) == 1


def test_an_unreadable_ledger_refuses_never_reads_as_nothing_spent(calibrated) -> None:
    db = _Db()
    db.fail_reads = True
    with pytest.raises(RuntimeError, match="PG down"):
        _freeze(db)
    assert db.hunt == []


def test_the_charge_goes_through_the_strict_writer(calibrated) -> None:
    db = _Db()
    db.fail_writes = True
    with pytest.raises(RuntimeError, match="PG down"):
        _freeze(db)
    assert db.hunt == []


def test_one_charge_per_fingerprint(calibrated) -> None:
    db = _Db()
    _freeze(db)
    with pytest.raises(SpecRefused, match="already charged"):
        _freeze(db)
    with pytest.raises(SpecRefused, match="already charged"):  # a rename is the same spec
        _freeze(db, spec=_spec(name="renamed-only", mechanism="new prose"))
    assert len(db.hunt) == 1


def test_a_retired_window_refuses_before_any_charge(calibrated) -> None:
    db = _Db()
    for _ in range(10):
        _charge_row(db)
    with pytest.raises(SpecRefused, match="retired"):
        _freeze(db)
    assert len(db.hunt) == 10


def test_a_new_window_must_be_later_than_every_prior_one(calibrated) -> None:
    db = _Db()
    _charge_row(db, window="wx-2026-09", start="2026-09-20", end="2026-10-12")
    with pytest.raises(SpecRefused, match="not later"):
        _freeze(db)
    db2 = _Db()
    _charge_row(db2, window="wx-2026-09", start="2026-09-01", end="2026-10-01")
    assert _freeze(db2).slot == 1


def test_a_train_slice_that_reaches_the_holdout_retires_the_window(calibrated) -> None:
    db = _Db()
    with pytest.raises(SpecRefused, match="HOLDOUT_EXPOSED"):
        _freeze(db, train=_book(50, seed=1))  # T0 = 2026-10-15: inside the holdout
    (row,) = db.hunt
    assert (row["stage"], row["reason_code"]) == ("window_retired", "HOLDOUT_EXPOSED")
    with pytest.raises(SpecRefused, match="retired"):
        _freeze(db)  # no refund: the window stays retired


def test_data_seen_overlapping_the_holdout_is_forward_only(calibrated) -> None:
    db = _Db()
    seen = {"inspired_by_data_seen": [{"start": "2026-10-12", "end": "2026-10-18"}]}
    with pytest.raises(SpecRefused, match="FORWARD"):
        _freeze(db, spec=_spec(provenance=seen))
    assert db.hunt == []
    fwd = _Db(window=None)  # no open window's holdout inside the forward span
    assert _freeze(fwd, spec=_spec(provenance=seen), kind="forward").kind == "forward"


def test_a_failed_calibration_refuses_before_any_charge(monkeypatch) -> None:
    bad = [hunt.SimCheck("size", 0.03, 1, 1, 0.9, 0.03, 1, False)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: bad)
    db = _Db()
    with pytest.raises(SpecRefused, match="size@"):
        _freeze(db)
    _only_the_graveyard_row(db)


def test_calibration_runs_at_the_slot_it_would_be_charged(monkeypatch) -> None:
    seen: list[float] = []
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]

    def spy(key, *, alpha, **kw):
        seen.append(alpha)
        return ok

    monkeypatch.setattr(hunt, "calibrate", spy)
    db = _Db()
    _charge_row(db)
    _freeze(db)
    assert seen == [hunt.alpha_i(2)]


# ── VALIDATE: one read after the charge, one bit ───────────────────────────────


def _validate(db, receipt, *, spec=None, holdout=None, outcomes=None, rule=None):
    book, truth = holdout or _book(50, seed=3)

    def read():
        db.log.append("read")
        return truth if outcomes is None else outcomes

    return hunt.validate(spec or _spec(), CARD, rule or _buy_yes, receipt, holdout=book,
                         read_holdout_outcomes=read, db=db)  # fmt: skip


def test_the_holdout_is_read_once_after_the_committed_charge(calibrated) -> None:
    db = _Db()
    r = _freeze(db)
    _validate(db, r)
    assert db.log.index("write:validate_charge:INSUFFICIENT") < db.log.index("read")
    assert db.log.count("read") == 1 and db.log[-1] == "write:validate:FAIL"


def test_a_fail_is_one_bit_with_one_reason_and_nothing_else(calibrated) -> None:
    db = _Db()
    r = _freeze(db)
    v = _validate(db, r)  # buying YES at the ask after fees on coin flips: no edge
    assert v.public() == {"pass": False} and (v.lb, v.n_clusters) == (None, None)
    row = db.hunt[-1]
    assert (row["outcome"], row["reason_code"], row["n_observations"], row["bar"]) == (
        "FAIL", "HUNT_NON_PASS", None, None,
    )  # fmt: skip
    # the only detail: the charge it binds to (the same whatever happened), ADR-032 §8, and
    # weather's declared fill mode (a property of the spec, PLAN §20), and the spec's
    # generator fingerprint (audit gap 11: a property of the spec, never of the outcome)
    charge = next(x for x in db.hunt if x["stage"] == "validate_charge")
    assert json.loads(row["reason_detail"]) == {
        "charge_verdict_id": charge["verdict_id"], **_unverified(),
        "generator_fingerprint": hunt.generator_fingerprint(_spec()),
    }  # fmt: skip
    assert hunt.NOT_PASSED == "HUNT_NON_PASS"


def test_a_pass_carries_its_bound_and_n(calibrated) -> None:
    db = _Db()
    book, truth = _book(50, seed=3)
    rule = _oracle(truth)
    r = _freeze(db, rule=rule)
    v = _validate(db, r, holdout=(book, truth), rule=rule)
    assert v.passed and v.lb is not None and v.lb > 0 and v.n_clusters == 50
    row = db.hunt[-1]
    assert (row["outcome"], row["reason_code"], row["n_observations"]) == (
        "PASS",
        "lb_above_bar",
        50,
    )
    assert json.loads(row["reason_detail"])["window"] == "wx-2026-10"


def test_the_validate_runs_at_the_committed_alpha_not_a_recomputed_one(
    calibrated, monkeypatch
) -> None:
    db = _Db()
    for _ in range(2):
        _charge_row(db)
    r = _freeze(db)
    for _ in range(4):
        _charge_row(db)  # later charges never move this spec's alpha
    seen: list[float] = []
    real = hunt.live_bound
    monkeypatch.setattr(
        hunt, "live_bound", lambda t, g, c, m, a: seen.append(a) or real(t, g, c, m, a)
    )
    _validate(db, r)
    assert seen == [hunt.alpha_i(3)]


def test_fewer_clusters_than_n_is_the_same_one_bit(calibrated) -> None:
    db = _Db()
    book, truth = _book(10, seed=3)
    rule = _oracle(truth)
    r = _freeze(db, rule=rule)
    v = _validate(db, r, holdout=(book, truth), rule=rule)  # an oracle, but 10 < n=40
    assert v.public() == {"pass": False} and db.hunt[-1]["reason_code"] == "HUNT_NON_PASS"


def test_an_error_after_the_charge_is_the_same_one_bit_and_stays_spent(calibrated) -> None:
    db = _Db()
    r = _freeze(db)

    v = hunt.validate(_spec(), CARD, _buy_yes, r, holdout=_book(50, seed=3)[0], db=db,
                      read_holdout_outcomes=lambda: (_ for _ in ()).throw(OSError("disk")))  # fmt: skip
    assert v.public() == {"pass": False}
    assert [x["stage"] for x in db.hunt] == ["validate_charge", "validate"]
    assert db.hunt[-1]["reason_code"] == "HUNT_NON_PASS"


def test_a_look_without_a_committed_charge_refuses_and_reads_nothing(calibrated) -> None:
    """The receipt alone is not the charge: the look re-reads the ledger (fail-closed) and
    refuses when no charge row commits this fingerprint."""
    db = _Db()
    r = _freeze(db)
    db.rows[:] = [
        r for r in db.rows if r["stage"] == "season_open"
    ]  # e.g. a receipt from another database
    with pytest.raises(SpecRefused, match="no committed"):
        _validate(db, r)
    assert "read" not in db.log


def test_one_look_per_fingerprint(calibrated) -> None:
    db = _Db()
    r = _freeze(db)
    _validate(db, r)
    with pytest.raises(SpecRefused, match="one look"):
        _validate(db, r)


def test_a_changed_spec_cannot_use_another_specs_charge(calibrated) -> None:
    db = _Db()
    r = _freeze(db)
    with pytest.raises(SpecRefused, match="changed since freeze"):
        _validate(db, r, spec=_spec(trade_rule={"size": 2}))
    assert "read" not in db.log


# ── FORWARD: beta_j per domain-season, after registration ──────────────────────


def test_forward_charges_beta_j_in_commit_order(calibrated) -> None:
    db = _Db(window=None)
    r1 = _freeze(db, kind="forward")
    r2 = _freeze(db, kind="forward", spec=_spec(trade_rule=_tr(**{"variant": 2})))
    assert (r1.slot, r1.alpha, r2.slot, r2.alpha) == (1, hunt.alpha_i(1), 2, hunt.alpha_i(2))
    assert [x["idempotency_key"] for x in db.hunt] == [
        f"hunt-fwd:{_dom()}:wx-2026:1",
        f"hunt-fwd:{_dom()}:wx-2026:2",
    ]
    assert all(x["stage"] == "forward_charge" for x in db.hunt)
    # validate slots are a separate family (a window whose holdout no forward span reads)
    july = {
        **CARD,
        "window_id": "wx-2026-07",
        "holdout": {"start": "2026-07-01", "end": "2026-07-31"},
    }
    _window_row(db, "wx-2026-07", "2026-07-01", "2026-07-31")
    assert _freeze(db, spec=_spec(trade_rule=_tr(**{"variant": 3})), card=july).slot == 1


def test_a_forward_look_reads_only_decisions_after_registration(calibrated, monkeypatch) -> None:
    db = _Db(window=None)
    early, truth_e = _book(50, seed=3)
    late, truth_l = _book(50, seed=4, start_h=100)
    truth = {**truth_e, **truth_l}
    rule = _oracle(truth)
    registered = T0 + timedelta(hours=60)  # the charge's own registration instant (10-18 ET)
    _set_clock(monkeypatch, registered)
    r = _freeze(db, kind="forward", rule=rule, today=date(2026, 10, 18))
    both = Book.build(
        early.decisions + late.decisions,
        [s for b in (early, late) for v in b.snapshots.values() for s in v],
    )
    v = hunt.forward_look(_spec(), CARD, rule, r, book=both, read_outcomes=lambda: truth, db=db)
    assert v.passed and v.n_clusters == 50  # the 50 after registration only
    with pytest.raises(SpecRefused):  # a second look is refused (one look)
        hunt.forward_look(_spec(), CARD, rule, r, book=both, read_outcomes=lambda: truth, db=db)


def test_a_forward_shortfall_is_spent_and_one_bit(calibrated, monkeypatch) -> None:
    db = _Db(window=None)
    book, truth = _book(50, seed=3)
    rule = _oracle(truth)
    _set_clock(monkeypatch, T0 + timedelta(hours=40))  # 10-17 ET: only 9 after
    r = _freeze(db, kind="forward", rule=rule, today=date(2026, 10, 17))
    v = hunt.forward_look(_spec(), CARD, rule, r, book=book, read_outcomes=lambda: truth, db=db)
    assert v.public() == {"pass": False}
    assert db.hunt[-1]["stage"] == "forward" and db.hunt[-1]["reason_code"] == "HUNT_NON_PASS"


# ── the archive is never a side channel; one literal; the holdout's one reader ──


def test_recent_failures_filters_hunt_rows_by_kind_and_stage() -> None:
    from sibyl.research import verdicts

    seen: list[Any] = []

    class _R:
        def fetch_all_dicts(self, sql, params):
            seen.append((sql, params))
            return []

    verdicts.recent_failures(_R(), domain="weather")
    sql, params = seen[0]
    assert "subject_kind <> %s" in sql and verdicts.HUNT_SUBJECT_KIND in params
    assert verdicts.HUNT_SUBJECT_KIND == "hunt_spec"


def test_the_hunt_subject_kind_is_one_literal() -> None:
    """ADR-032 A16: one writer constant. No other source spells it (or a hunt-like kind)."""
    hits = []
    for path in [*(REPO / "src").rglob("*.py"), *(REPO / "scripts").rglob("*.py")]:
        text = path.read_text(errors="ignore")
        if re.search(r"""["']hunt[_a-z]*spec[a-z_]*["']""", text):
            hits.append(str(path.relative_to(REPO)))
    assert hits == ["src/sibyl/research/verdicts.py"], hits


def test_holdout_outcomes_are_read_only_inside_the_one_look() -> None:
    """ADR-032 A7, PR1: the harness is the holdout's only reader. In hunt.py the outcome
    reader is called only in ``_judge_once``, after it re-checks the committed charge."""
    import ast as _ast

    tree = _ast.parse((REPO / "src/sibyl/research/hunt.py").read_text())
    callers = set()
    for fn in _ast.walk(tree):
        if isinstance(fn, _ast.FunctionDef):
            for node in _ast.walk(fn):
                if (isinstance(node, _ast.Call) and isinstance(node.func, _ast.Name)
                        and node.func.id in ("read_outcomes", "read_holdout_outcomes")):  # fmt: skip
                    callers.add(fn.name)
    assert callers == {"_judge_once"}


def test_decision_row_is_what_the_rule_sees() -> None:
    book = Book.build([_d(1, ("A",))], [_s("A", -5, 40, 42)])
    (row,) = hunt.visible_rows(book, book.decisions[0], quote_max_age_s=120, census={})
    assert isinstance(row, DecisionRow) and row.quote.yes_ask == 42 and row.cluster == "c1"


# ── ADR-032 round 2: seasons, the forward cap, disjointness, n by power ────────


def test_no_open_season_charges_nothing(calibrated) -> None:
    db = _Db(season=None)
    with pytest.raises(SpecRefused, match="not the domain's open season"):
        _freeze(db)
    assert db.hunt == []
    closed = _Db(clock_end="2026-10-01")  # its clock has passed
    with pytest.raises(SpecRefused, match="not the domain's open season"):
        _freeze(closed)


def test_a_card_naming_another_season_charges_nothing(calibrated) -> None:
    db = _Db(season="wx-2025")
    with pytest.raises(SpecRefused, match="open season"):
        _freeze(db)  # the card says wx-2026
    assert db.hunt == []


def test_open_season_is_one_at_a_time_and_never_a_window_id() -> None:
    db = _Db(season=None)
    s = hunt.open_season(db, domain=_dom(), season="wx-2026", clock_end="2026-12-31",
                         opened_by="operator", today=TODAY)  # fmt: skip
    assert s == hunt.Season("wx-2026", "2026-12-31")
    assert db.rows[-1]["idempotency_key"] == f"hunt-season:{_dom()}:wx-2026"
    with pytest.raises(SpecRefused, match="one at a time"):
        hunt.open_season(db, domain=_dom(), season="wx-2027", clock_end="2027-12-31",
                         opened_by="operator", today=TODAY)  # fmt: skip
    # after the clock passes, the next season may open
    later = date(2027, 1, 2)
    hunt.open_season(db, domain=_dom(), season="wx-2027", clock_end="2027-12-31",
                     opened_by="operator", today=later)  # fmt: skip
    _charge_row(db, window="wx-2027-03")
    with pytest.raises(SpecRefused, match="never a window"):
        hunt.open_season(db, domain=_dom(), season="wx-2027-03", clock_end="2028-12-31",
                         opened_by="operator", today=date(2028, 1, 1))  # fmt: skip


def test_the_tenth_forward_charge_is_the_last(calibrated) -> None:
    db = _Db(window=None)
    for j in range(1, 11):
        r = _freeze(db, kind="forward", spec=_spec(trade_rule=_tr(**{"variant": j})))
        assert (r.slot, r.alpha) == (j, hunt.alpha_i(j))
    with pytest.raises(SpecRefused, match="FORWARD_FAMILY_RETIRED"):
        _freeze(db, kind="forward", spec=_spec(trade_rule=_tr(**{"variant": 11})))
    last = db.hunt[-1]
    assert (last["reason_code"], last["stage"]) == (
        "FORWARD_FAMILY_RETIRED",
        "forward_charge_refused",
    )
    assert hunt.season_charges(db.hunt, "wx-2026")[0] == 10  # the refusal is no charge
    # sum of the ten betas with the size slack closes at 0.0492 <= 0.05
    assert sum(hunt.size_limit(hunt.alpha_i(j)) for j in range(1, 11)) <= 0.05


def test_a_forward_span_overlapping_a_holdout_is_refused(calibrated) -> None:
    db = _Db()
    with pytest.raises(SpecRefused, match="overlaps a declared holdout"):
        _freeze(db, kind="forward", card=CARD)  # CARD's holdout runs to 10-20, after today
    _charge_row(db, window="wx-2026-11", start="2026-11-01", end="2026-11-30")
    with pytest.raises(SpecRefused, match="overlaps a declared holdout"):
        _freeze(db, kind="forward")  # a charged window's holdout inside the span
    assert [r["stage"] for r in db.hunt] == ["validate_charge"]


def test_a_window_holdout_overlapping_a_charged_forward_span_is_refused(calibrated) -> None:
    db = _Db(window=None)
    _freeze(db, kind="forward")  # span [2026-10-19, 2026-12-31]
    late = {
        **CARD,
        "window_id": "wx-2026-11",
        "holdout": {"start": "2026-11-01", "end": "2026-11-15"},
    }
    _window_row(db, "wx-2026-11", "2026-11-01", "2026-11-15")  # recorded before the charge
    with pytest.raises(SpecRefused, match="overlaps a charged forward span"):
        # another idea (the charged one is refused first: audit gap 11)
        _freeze(db, card=late, spec=_spec(trade_rule=_tr(variant=2)))
    assert [r["stage"] for r in db.hunt] == ["forward_charge"]


def test_n_is_the_smallest_declared_n_that_passes_at_the_committed_alpha(monkeypatch) -> None:
    seen: list[tuple[int, float]] = []

    def cal(key, *, alpha, **kw):
        seen.append((key.n, alpha))
        return [hunt.SimCheck("power", alpha, 1, 1, 1.0, 0.8, 1, key.n >= 60)]

    monkeypatch.setattr(hunt, "calibrate", cal)
    effects = [
        {"n_clusters": n, "decidable": True} for n in (80, 20, 50, 60)
    ]  # 20: below the floor
    db = _Db()
    r = _freeze(db, spec=_spec(detectable_effect=effects))
    assert r.n == 60 and seen == [(50, hunt.alpha_i(1)), (60, hunt.alpha_i(1))]
    assert json.loads(db.hunt[-1]["reason_detail"])["n"] == 60


def test_no_declared_n_passing_refuses(monkeypatch) -> None:
    bad = [hunt.SimCheck("power", 0.03, 1, 1, 0.1, 0.8, 1, False)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: bad)
    db = _Db()
    with pytest.raises(SpecRefused, match="power@"):
        _freeze(db)
    _only_the_graveyard_row(db)


def test_a_collision_reruns_the_checks_at_the_new_alpha(monkeypatch) -> None:
    alphas: list[float] = []

    def cal(key, *, alpha, **kw):
        alphas.append(alpha)
        return [hunt.SimCheck("power", alpha, 1, 1, 1.0, 0.8, 1, True)]

    monkeypatch.setattr(hunt, "calibrate", cal)
    db = _Db()
    _charge_row(db)
    db.stale_reads = 2  # the window check's and first slot read miss it: candidate slot 1
    r = _freeze(db)
    assert r.slot == 2 and alphas == [hunt.alpha_i(1), hunt.alpha_i(2)]


def test_a_validate_counts_only_decisions_inside_the_holdout(calibrated) -> None:
    """ADR-032 B9: an oracle's 50 in-range clusters plus 50 out-of-range losers: only the
    holdout's 50 count (else the losers would sink it, or pad n)."""
    db = _Db()
    inside, t_in = _book(50, seed=3)
    outside, t_out = _book(50, seed=5, start_h=-24 * 30)  # 2026-09-15: before the holdout
    truth = {**t_in, **t_out}
    oracle = _oracle(t_in)

    def rule(rows):  # the oracle inside (and on TRAIN); a sure loser outside
        return [*oracle([r for r in rows if r.ticker not in t_out]),
                *[(r.ticker, "NO" if t_out[r.ticker] == "YES" else "YES", 1) for r in rows if r.ticker in t_out]]  # fmt: skip

    r = _freeze(db, rule=rule)
    both = Book.build(inside.decisions + outside.decisions,
                      [s for b in (inside, outside) for v in b.snapshots.values() for s in v])  # fmt: skip
    v = hunt.validate(
        _spec(), CARD, rule, r, holdout=both, read_holdout_outcomes=lambda: truth, db=db
    )
    assert v.passed and v.n_clusters == 50


def test_the_forward_fingerprint_excludes_the_window_id() -> None:
    other = {**FWD_CARD, "window_id": "wx-2026-06"}
    assert hunt.spec_fingerprint(_spec(), FWD_CARD, _buy_yes, "forward") == hunt.spec_fingerprint(
        _spec(), other, _buy_yes, "forward"
    )
    assert hunt.spec_fingerprint(_spec(), FWD_CARD, _buy_yes, "validate") != hunt.spec_fingerprint(
        _spec(), other, _buy_yes, "validate"
    )
    assert hunt.spec_fingerprint(_spec(), FWD_CARD, _buy_yes, "forward") != hunt.spec_fingerprint(
        _spec(), FWD_CARD, _buy_yes, "validate"
    )


def test_a_perfect_rule_plants_zero_failures(monkeypatch) -> None:
    seen: list[float] = []

    def spy(**kw):
        seen.append(kw["p_win"])
        return 1.0, 1

    monkeypatch.setattr(hunt, "_simulated_rate", spy)
    hunt.power_check(test="exact_binomial_failure_bound", n=40, price=90, size=1, rho=0.0,
                     trades_per_cluster=1, alpha=hunt.alpha_i(1), target_c=5.0, reps=10)  # fmt: skip
    hunt.power_check(test="bootstrap_t", n=40, price=90, size=1, rho=0.0,
                     trades_per_cluster=1, alpha=hunt.alpha_i(1), target_c=5.0, reps=10)  # fmt: skip
    assert seen == [1.0, hunt.breakeven_p(90, 1) + 0.05]


def test_the_calibration_key_carries_the_cluster_and_the_payoff() -> None:
    base = hunt.calibration_key(_spec())
    other_cluster = hunt.calibration_key(
        _spec(unit={"cluster": "game", "stat": "ratio_per_contract"})
    )
    other_size = hunt.calibration_key(_spec(trade_rule={"size": 2}))
    assert base.text() != other_cluster.text() and base.cluster == "series×target_date"
    assert base.payoff_digest != other_size.payoff_digest
    assert hunt.calibration_key(_spec(), 80).n == 80


def test_the_domain_set_is_the_projects_eight_and_rstrat_is_refused() -> None:
    """ADR-032 B16: the writer's set IS cli.VALID_DOMAINS and the doctor's DOMAINS. The
    117 'rstrat' rows research_verdicts already holds are no hunt domain."""
    from sibyl.cli import VALID_DOMAINS
    from sibyl.doctor.probes.state import DOMAINS

    assert hunt.HUNT_DOMAINS == set(VALID_DOMAINS) == set(DOMAINS)
    assert any("closed domain set" in p for p in _problems(_spec(domain="rstrat")))
    for d in sorted(hunt.HUNT_DOMAINS):
        assert not any("closed domain set" in p for p in _problems(_spec(domain=d)))
    with pytest.raises(SpecRefused, match="closed domain set"):
        hunt.open_season(_Db(season=None), domain="rstrat", season="r-1", clock_end="2026-12-31",
                         opened_by="operator", today=TODAY)  # fmt: skip


def test_failed_controls_refuse_the_freeze_before_any_charge(calibrated) -> None:
    db = _Db()
    tiny, tiny_out = _book(1, seed=1)
    early = Book.build([Decision(d.decision_id, d.decision_ts - timedelta(days=30), d.cluster, d.tickers)
                        for d in tiny.decisions],
                       [Snapshot(s.ticker, s.observed_at - timedelta(days=30), s.yes_bid, s.yes_ask,
                                 s.yes_bid_size, s.yes_ask_size)
                        for v in tiny.snapshots.values() for s in v])  # fmt: skip
    with pytest.raises(SpecRefused, match="b_oracle"):
        _freeze(db, train=(early, tiny_out))
    assert db.hunt == []


def test_the_live_bootstrap_is_the_ratio_statistic() -> None:
    rng = np.random.default_rng(11)
    m = rng.integers(1, 6, size=30).astype(float)
    g = m * 3.0 + rng.normal(0, 4, size=30) * np.sqrt(m)
    a = hunt.alpha_i(1)
    live = hunt.live_bound("bootstrap_t", g, np.ones(30), m, a)
    assert live == hunt.ratio_bootstrap_t_lb(g, m, a, b=hunt.live_b(a), seed=hunt.LIVE_SEED)
    assert live != hunt.bootstrap_t_lb(g, a, b=hunt.live_b(a), seed=hunt.LIVE_SEED)


def test_hunt_days_are_kalshi_contract_days() -> None:
    """Holdout ranges and season clocks are Kalshi (US Eastern) contract days: 02:00 UTC on
    10-21 is still 10-20 there, so it is INSIDE a holdout ending 10-20."""
    from sibyl.civil import Basis

    assert hunt.HUNT_DAY_BASIS is Basis.KALSHI_ET
    assert hunt.hunt_day(datetime(2026, 10, 21, 2, 0, tzinfo=UTC)) == "2026-10-20"
    assert hunt.hunt_day(datetime(2026, 10, 21, 5, 0, tzinfo=UTC)) == "2026-10-21"
    with pytest.raises(ValueError):
        hunt.hunt_day(datetime(2026, 10, 21, 2, 0))  # naive: refused


# ── #2621 fold: the contract gaps ──────────────────────────────────────────────


def test_a_free_text_data_seen_entry_is_refused_never_skipped() -> None:
    """M14 (a fail-open): PLAN §4's own example writes ``inspired_by_data_seen`` as a
    string. A string cannot be checked against the holdout, so it is refused at freeze;
    skipping it admitted the spec to VALIDATE over data it had seen."""
    plan_example = {"inspired_by_data_seen": ["data.md §1 weather (2,305 afternoon quotes)"]}
    problems = _problems(_spec(provenance=plan_example))
    assert any("not a {start, end} date range" in p for p in problems)
    assert any("data.md §1" in p for p in problems)  # the refusal names the entry
    for bad in ({"start": "2026-10-01"}, {"end": "2026-10-01"}, 7, None):
        assert _problems(_spec(provenance={"inspired_by_data_seen": [bad]}))
    ok = {"inspired_by_data_seen": [{"start": "2026-09-01", "end": "2026-09-30"}]}
    assert _problems(_spec(provenance=ok)) == []


def test_below_the_cluster_floor_is_undecidable_and_goes_to_the_graveyard(calibrated) -> None:
    db = _Db()
    with pytest.raises(SpecRefused, match="UNDECIDABLE_AT_FREEZE"):
        _freeze(db, spec=_spec(detectable_effect=[{"n_clusters": 40, "decidable": True}]))
    _only_the_graveyard_row(db)
    assert json.loads(db.hunt[0]["reason_detail"])["detectable_effect"] == [
        {"n_clusters": 40, "decidable": True}
    ]
    assert hunt.CLUSTER_FLOOR == 50
    assert hunt.declared_ns(_spec(detectable_effect=[{"n_clusters": 49, "decidable": True},
                                                     {"n_clusters": 50, "decidable": True}])) == [50]  # fmt: skip


def test_the_specs_slippage_is_applied_and_floored() -> None:
    def buy(rows):
        return [(r.ticker, "YES", 2) for r in rows]

    book = Book.build([_d(1, ("A",))], [_s("A", -5, 48, 50), _s("A", 1, 48, 50)])
    (f,) = hunt.run_rule(buy, book, quote_max_age_s=120, census={}, buffer=3)
    assert hunt.trade_pnl_cents(f, "YES") == 2 * 50 - kalshi_fee_cents(50, 2) - 2 * 3
    assert hunt.cluster_costs([f], {"A": "YES"}) == {"c1": 2 * 50 + kalshi_fee_cents(50, 2) + 6}
    spec3 = _spec(trade_rule=_tr(**{"slippage_c": 3}))
    assert hunt.spec_buffer(spec3) == 3 and hunt.calibration_key(spec3).buffer == 3
    assert hunt.calibration_key(spec3).payoff_digest != hunt.calibration_key(_spec()).payoff_digest
    assert hunt.breakeven_p(50, 1, 3) > hunt.breakeven_p(50, 1)
    for bad in (0, -1, 1.5, "1"):
        assert any(
            "slippage_c" in p for p in _problems(_spec(trade_rule=_tr(**{"slippage_c": bad})))
        )


def test_the_look_applies_the_specs_slippage(calibrated, monkeypatch) -> None:
    seen: list[int] = []
    real = hunt.run_rule

    def spy(*a, **kw):
        seen.append(kw.get("buffer"))
        return real(*a, **kw)

    monkeypatch.setattr(hunt, "run_rule", spy)
    db = _Db()
    spec = _spec(trade_rule=_tr(**{"slippage_c": 2}))
    r = _freeze(db, spec=spec)
    _validate(db, r, spec=spec)
    assert seen and set(seen) == {2}


def test_a_rule_trading_another_size_is_refused_at_freeze_before_any_charge(calibrated) -> None:
    def buy2(rows):
        return [(r.ticker, "YES", 2) for r in rows]

    db = _Db()
    with pytest.raises(SpecRefused, match="trade_rule.size 1"):
        _freeze(db, rule=buy2)
    assert db.hunt == []
    # a size-2 spec is NFL's shape (weather is size 1 only, PLAN §20)
    nfl = _nfl_db()
    assert _freeze(nfl, rule=buy2, spec=_nfl_spec(trade_rule={"size": 2})).slot == 1


def test_signal_rule_ref_must_name_the_loaded_rule(calibrated) -> None:
    spec = _spec(signal={"kind": "rule_ref", "rule_ref": "rules/wx.py:certain_cell"})  # its own ref
    assert any(
        "signal.rule_ref" in p
        for p in hunt.freeze_problems(spec, CARD, _buy_yes, "rules/wx.py:other")
    )
    assert any("signal.rule_ref" in p for p in hunt.freeze_problems(spec, CARD, _buy_yes, None))
    assert hunt.freeze_problems(spec, CARD, _buy_yes, "rules/wx.py:certain_cell") == []
    db = _Db()
    with pytest.raises(SpecRefused, match="signal.rule_ref"):
        hunt.freeze(spec, CARD, _buy_yes, train=_train()[0], train_outcomes=_train()[1], db=db,
                    cache=None, today=TODAY, rule_ref="rules/wx.py:other")  # fmt: skip
    assert db.hunt == []


def test_the_charge_row_is_the_adrs_default_encoding(calibrated) -> None:
    """ADR-032 §8: outcome INSUFFICIENT, reason BUDGET_CHARGED_PRE_READ, bar {alpha, slot,
    window} on a validate and {alpha, slot, season} on a forward; the ledger counts the
    stage, and a result binds to its charge."""
    db = _Db()
    _freeze(db)
    (c,) = db.hunt
    assert (c["outcome"], c["reason_code"]) == ("INSUFFICIENT", "BUDGET_CHARGED_PRE_READ")
    bar = json.loads(c["bar"])
    assert (bar["alpha"], bar["slot"], bar["window"]) == (
        hunt.alpha_i(1),
        1,
        {"start": "2026-10-10", "end": "2026-10-20"},
    )
    db2 = _Db(window=None)
    _freeze(db2, kind="forward")
    fbar = json.loads(db2.hunt[0]["bar"])
    assert (fbar["alpha"], fbar["slot"], fbar["season"]) == (hunt.alpha_i(1), 1, "wx-2026")


def test_a_pass_binds_to_its_charge(calibrated) -> None:
    db = _Db()
    book, truth = _book(50, seed=3)
    rule = _oracle(truth)
    r = _freeze(db, rule=rule)
    _validate(db, r, holdout=(book, truth), rule=rule)
    charge, verdict = db.hunt
    assert json.loads(verdict["reason_detail"])["charge_verdict_id"] == charge["verdict_id"]


def test_recent_failures_sees_a_hunt_fail_as_the_one_value_and_never_the_ledger() -> None:
    from sibyl.research import verdicts

    seen: list[Any] = []

    class _R:
        def fetch_all_dicts(self, sql, params):
            seen.append((sql, params))
            return []

    verdicts.recent_failures(_R(), domain="weather")
    sql, params = seen[0]
    assert "AND (subject_kind <> %s OR stage = ANY(%s))" in sql
    assert params[3] == "hunt_spec" and params[4] == ["validate", "forward", "freeze"]
    assert "validate_charge" not in params[4] and "season_open" not in params[4]


# ── #2621 panel round 1 (ADJUDICATION_r1.md): each counterexample, red first ────


def _shift(book: Book, days: int) -> Book:
    ds = [Decision(d.decision_id, d.decision_ts - timedelta(days=days), d.cluster, d.tickers)
          for d in book.decisions]  # fmt: skip
    ss = [Snapshot(s.ticker, s.observed_at - timedelta(days=days), s.yes_bid, s.yes_ask,
                   s.yes_bid_size, s.yes_ask_size) for v in book.snapshots.values() for s in v]  # fmt: skip
    return Book.build(ds, ss)


def _win_args(**over: Any) -> dict[str, Any]:
    args = dict(domain=_dom(), window="wx-2026-11", start="2026-11-01", end="2026-11-10",
                season="wx-2026", units=55, opened_by="operator", today=TODAY)  # fmt: skip
    args.update(over)
    return args


# A3: an operator window record; no card mints a window


def test_E5_a_window_nobody_opened_is_never_charged(calibrated) -> None:
    db = _Db()
    card = {
        **CARD,
        "window_id": "brand_new",
        "holdout": {"start": "2026-11-01", "end": "2026-11-05"},
    }
    with pytest.raises(SpecRefused, match="no window_open record"):
        _freeze(db, card=card)
    assert _charges(db) == []


def test_open_window_records_the_operators_window() -> None:
    from sibyl.research import verdicts

    db = _Db(window=None)
    w = hunt.open_window(db, **_win_args())
    assert w == hunt.Window("wx-2026-11", "2026-11-01", "2026-11-10", "wx-2026", 55)
    row = db.rows[-1]
    assert (row["stage"], row["outcome"], row["write_trigger"], row["idempotency_key"]) == (
        "window_open", "ABANDONED", "operator", f"hunt-window:{_dom()}:wx-2026-11",
    )  # fmt: skip
    assert json.loads(row["reason_detail"]) == {
        "window": "wx-2026-11", "holdout": {"start": "2026-11-01", "end": "2026-11-10"},
        "season": "wx-2026", "units": 55, "status": "open", "opened": "2026-10-19",
    }  # fmt: skip
    assert "window_open" not in verdicts.HUNT_VISIBLE_STAGES  # never a failure to the reader
    # a basic-format ISO date is stored normalized
    w2 = hunt.open_window(db, **_win_args(window="wx-2026-12", start="20261201", end="20261205"))
    assert (w2.start, w2.end) == ("2026-12-01", "2026-12-05")


@pytest.mark.parametrize(
    ("over", "needle"),
    [
        ({"start": "2026-11-1"}, "ISO date"),
        ({"end": "9999"}, "ISO date"),
        ({"start": "2026-11-10", "end": "2026-11-01"}, "start after its end"),
        ({"start": "2026-10-20", "end": "2026-10-30"}, "not later"),  # CARD's window ends 10-20
        ({"season": "wx-2025"}, "open season"),
        ({"window": "wx-2026"}, "season id"),
        ({"window": "wx-2026-10"}, "already recorded"),
        ({"units": 0}, "units"),
        ({"units": 5.5}, "units"),
        ({"units": True}, "units"),
        ({"window": ""}, "window id"),
        ({"domain": "rstrat"}, "closed domain set"),
    ],
    ids=["unpadded", "garbage", "reversed", "not-later", "other-season", "season-id", "twice",
         "zero-units", "float-units", "bool-units", "no-id", "domain"],
)  # fmt: skip
def test_open_window_refuses(over, needle) -> None:
    db = _Db()  # wx-2026-10 is open, 10-10..10-20
    before = len(db.rows)
    with pytest.raises(SpecRefused, match=needle):
        hunt.open_window(db, **_win_args(**over))
    assert len(db.rows) == before
    # the "later than" bound from the other side: the day after the prior window's end
    assert (
        hunt.open_window(db, **_win_args(start="2026-10-21", end="2026-10-30")).start
        == "2026-10-21"
    )


def test_open_window_refuses_a_range_a_charged_forward_span_reads(calibrated) -> None:
    db = _Db(window=None)
    _freeze(db, kind="forward")  # span [2026-10-19, 2026-12-31]
    with pytest.raises(SpecRefused, match="forward span"):
        hunt.open_window(db, **_win_args())
    assert hunt.open_window(db, **_win_args(start="2027-01-01", end="2027-01-10")).units == 55


# A9: one advisory lock per domain on every charge, window and season write


def test_E15_every_charge_window_season_and_look_takes_the_one_domain_lock(calibrated) -> None:
    db = _Db(season=None, window=None)
    hunt.open_season(db, domain=_dom(), season="wx-2026", clock_end="2026-12-31",
                     opened_by="operator", today=TODAY)  # fmt: skip
    hunt.open_window(db, **_win_args(window="wx-2026-08", start="2026-08-01", end="2026-08-31"))
    r = _freeze(db, card=FWD_CARD)  # a validate in the August window
    # another idea's forward charge: this spec's own would be refused (its unread validate
    # charge buries it, audit gap 11) before taking the lock this test counts
    _freeze(db, kind="forward", spec=_spec(trade_rule=_tr(variant=2)))
    hunt.validate(_spec(), FWD_CARD, _buy_yes, r, holdout=_shift(_book(50, seed=3)[0], 60),
                  read_holdout_outcomes=dict, db=db)  # fmt: skip
    assert {x for x in db.log if x.startswith("lock:")} == {f"lock:hunt:{_dom()}"}
    assert db.log.count(f"lock:hunt:{_dom()}") == 5


def test_E15_a_forward_charge_cannot_interleave_with_a_window_being_opened(
    calibrated, monkeypatch
) -> None:
    """GLM M1's race, on the window record: a forward freeze runs to its charge inside the
    transaction that is recording an overlapping window. Under one domain lock it waits (the
    fake raises), so the two can never both commit."""
    db = _Db(window=None)
    real = hunt._insert
    fired: list[int] = []

    def racing(cur, **f):
        if f.get("stage") == "window_open" and not fired:
            fired.append(1)
            _freeze(db, kind="forward")
        return real(cur, **f)

    monkeypatch.setattr(hunt, "_insert", racing)
    with pytest.raises(_WouldBlock, match=f"hunt:{_dom()}"):
        hunt.open_window(db, **_win_args())
    assert db.hunt == [] and not [r for r in db.rows if r["stage"] == "window_open"]


# A2: VALIDATE's range is the charge's bar.window


def test_E4_validate_reads_the_charged_window_never_the_cards(calibrated) -> None:
    book, truth = _book(50, seed=3)
    rule = _oracle(truth)
    card_b = {**CARD, "holdout": {"start": "2026-09-01", "end": "2026-09-30"}}
    assert hunt.spec_fingerprint(_spec(), CARD, rule) == hunt.spec_fingerprint(
        _spec(), card_b, rule
    )
    db = _Db()
    r = _freeze(db, rule=rule)
    with pytest.raises(SpecRefused, match="charged window"):
        hunt.validate(_spec(), card_b, rule, r, holdout=_shift(book, 40), db=db,
                      read_holdout_outcomes=lambda: pytest.fail("read before the refusal"))  # fmt: skip
    assert [x["stage"] for x in db.hunt] == ["validate_charge"]
    # the range is READ from the charge row: a charge whose bar.window is not the card's
    # refuses the card's own range too
    charge = _charges(db)[0]
    charge["bar"] = json.dumps({**json.loads(charge["bar"]),
                                "window": {"start": "2026-10-10", "end": "2026-10-19"}})  # fmt: skip
    with pytest.raises(SpecRefused, match="charged window"):
        _validate(db, r, holdout=(book, truth), rule=rule)
    assert "read" not in db.log


def test_E4b_a_second_charge_in_a_window_cannot_carry_another_range(calibrated) -> None:
    db = _Db()
    _freeze(db)
    card_b = {**CARD, "holdout": {"start": "2026-10-10", "end": "2026-10-15"}}
    with pytest.raises(SpecRefused, match="is not window wx-2026-10's record"):
        _freeze(db, spec=_spec(trade_rule=_tr(**{"v": 2})), card=card_b)
    assert len(_charges(db)) == 1


# A1: the forward cutoff is the charge's own registration instant


def test_E3_forward_look_reads_only_after_the_charges_registration_instant(
    calibrated, monkeypatch
) -> None:
    assert "registered_at" not in inspect.signature(hunt.forward_look).parameters
    db = _Db(window=None)
    early, truth = _book(50, seed=3)  # 2026-10-15..17, before the charge
    rule = _oracle(truth)
    reg = datetime(2026, 10, 19, 16, 0, tzinfo=UTC)
    _set_clock(monkeypatch, reg)
    r = _freeze(db, kind="forward", rule=rule)
    charge = _charges(db)[0]
    assert json.loads(charge["reason_detail"])["registered_at"] == reg.isoformat()
    assert json.loads(charge["bar"])["span"]["start_ts"] == reg.isoformat()
    v = hunt.forward_look(
        _spec(), FWD_CARD, rule, r, book=early, read_outcomes=lambda: truth, db=db
    )
    assert v.public() == {"pass": False}  # zero pre-charge clusters count: a shortfall


@pytest.mark.parametrize(("start_h", "passed"), [(94, False), (95, True)])
def test_a_decision_at_the_registration_instant_does_not_count(
    calibrated, monkeypatch, start_h, passed
) -> None:
    db = _Db(window=None)
    reg = T0 + timedelta(hours=94)  # 2026-10-19 16:00 UTC
    book, truth = _book(51, seed=4, start_h=start_h)  # 51: the first at reg itself when 94
    rule = _oracle(truth)
    _set_clock(monkeypatch, reg)
    r = _freeze(db, kind="forward", rule=rule)
    one = Book.build(book.decisions[:50], [s for v in book.snapshots.values() for s in v])
    v = hunt.forward_look(_spec(), FWD_CARD, rule, r, book=one, read_outcomes=lambda: truth, db=db)
    assert v.passed is passed


# A4: ADR-032 §6 at freeze, every refusal to the graveyard with no charge


def test_E6a_n_above_the_windows_units_is_undecidable_at_freeze(calibrated) -> None:
    db = _Db(units=49)
    with pytest.raises(SpecRefused, match="UNDECIDABLE_AT_FREEZE.*units"):
        _freeze(db)
    _only_the_graveyard_row(db)
    assert _freeze(_Db(units=50)).slot == 1  # n == units is admitted


def _r_train(outcomes: dict[str, str], rule=_buy_yes) -> float:
    fills = hunt.run_rule(rule, _train()[0], quote_max_age_s=120, census={})
    per = hunt.cluster_pnl(fills, outcomes, {})
    return sum(per.values()) / sum(hunt.cluster_contracts(fills, outcomes).values())


def test_E6b_a_target_above_half_the_train_estimate_is_refused(calibrated) -> None:
    tr, coin = _train_coin()
    assert _r_train(coin) < 0  # -11.68c per contract: no TRAIN edge, no admissible target
    db = _Db()
    with pytest.raises(SpecRefused, match="TRAIN estimate"):
        _freeze(db, train=(tr, coin))
    _only_the_graveyard_row(db)
    # a TRAIN estimate below 10c: the cap is 0.5 x R, pinned from both sides
    ticks = [d.tickers[0] for d in tr.decisions]
    for k in range(len(ticks)):
        out = {t: ("NO" if i < k else "YES") for i, t in enumerate(ticks)}
        if 0 < _r_train(out) < 10:
            break
    half = 0.5 * _r_train(out)
    assert 0 < half < 5
    assert _freeze(_Db(), spec=_spec(target_effect_c=half), train=(tr, out)).slot == 1
    with pytest.raises(SpecRefused, match="TRAIN estimate"):
        _freeze(_Db(), spec=_spec(target_effect_c=half + 1e-6), train=(tr, out))


def test_E6c_a_perfect_rule_admission_needs_zero_train_failures(calibrated) -> None:
    spec = _spec(bar={"name": "x", "test": hunt.EXACT_TEST, "lb_gt_c": 0.0})
    tr, yes = _train()
    one_loss = {**yes, tr.decisions[0].tickers[0]: "NO"}
    db = _Db()
    with pytest.raises(SpecRefused, match="perfect-rule"):
        _freeze(db, spec=spec, train=(tr, one_loss))
    _only_the_graveyard_row(db)
    assert _freeze(_Db(), spec=spec, train=(tr, yes)).slot == 1  # 0 of 50 lost

    def nothing(rows):
        return [(r.ticker, "YES", 1) for r in rows if r.ticker == "none"]

    with pytest.raises(SpecRefused, match="UNDECIDABLE_AT_FREEZE"):  # no traded cluster
        _freeze(_Db(), spec=spec, rule=nothing)


def test_E6d_a_target_the_margin_cannot_carry_is_refused() -> None:
    assert any("near-riskless: use the exact test" in p for p in _problems(_spec(calibration={
        "price_band": [96, 99], "rho": 0.0, "trades_per_cluster": 1})))  # fmt: skip
    # the margin at band high: 100 - hi - fee(hi, size)/size - slippage_c, from both sides
    at = {"rho": 0.0, "trades_per_cluster": 1}
    assert 100 - 93 - kalshi_fee_cents(93, 1) - 1 == 5
    assert _problems(_spec(calibration={"price_band": [40, 93], **at})) == []
    assert _problems(_spec(calibration={"price_band": [40, 94], **at}))
    assert _problems(_spec(calibration={"price_band": [40, 93], **at},
                           trade_rule=_tr(**{"slippage_c": 2})))  # fmt: skip
    # the exact test is the near-riskless rule's test: no margin refusal
    exact = _spec(bar={"name": "x", "test": hunt.EXACT_TEST, "lb_gt_c": 0.0},
                  calibration={"price_band": [96, 99], **at})  # fmt: skip
    assert _problems(exact) == []


@pytest.mark.parametrize(
    ("reached", "ok"),
    [("2026-12-31", True), ("2027-01-01", False), (None, False), ("2026-12-1", False)],
)
def test_a_forward_n_reached_after_the_season_clock_is_undecidable(calibrated, reached, ok) -> None:
    row: dict[str, Any] = {"n_clusters": 50, "decidable": True}
    if reached is not None:
        row["date_reached"] = reached
    db = _Db(window=None)
    if ok:
        assert _freeze(db, kind="forward", spec=_spec(detectable_effect=[row])).slot == 1
        return
    with pytest.raises(SpecRefused, match="date_reached"):
        _freeze(db, kind="forward", spec=_spec(detectable_effect=[row]))
    _only_the_graveyard_row(db)


def test_a_detectable_effect_row_spec_validate_accepts_reaches_the_forward_freeze(
    calibrated,
) -> None:
    """Audit #4: one column name end to end. The row is spec_validate's own baseline row
    (``test_hunt_spec._spec``), accepted by the real ``spec_problems``; the real forward
    freeze must read the same date column, never a second name the validator never sees."""
    from sibyl.research import hunt_spec as hs

    from . import test_hunt_spec as stage

    validated = stage._spec()
    assert hs.spec_problems(validated, stage.PK, stage.GY) == []
    (row,) = validated["detectable_effect"]
    assert set(row) == set(hs.EFFECT_COLUMNS)
    db = _Db(window=None)
    frozen = _freeze(db, kind="forward", spec=_spec(detectable_effect=[dict(row)]))
    assert frozen.slot == 1


# A5 / A24: the bar is a real number >= 0 (exactly 0 for the exact test)


@pytest.mark.parametrize(
    "bar",
    [{"name": "x", "test": "bootstrap_t"}, {"name": "x", "test": "bootstrap_t", "lb_gt_c": -10.0},
     {"name": "x", "test": "bootstrap_t", "lb_gt_c": float("nan")},
     {"name": "x", "test": "bootstrap_t", "lb_gt_c": float("inf")},
     {"name": "x", "test": "bootstrap_t", "lb_gt_c": "0"},
     {"name": "x", "test": "bootstrap_t", "lb_gt_c": True},
     {"name": "x", "test": "exact_binomial_failure_bound", "lb_gt_c": 2.5}],
    ids=["missing", "negative", "nan", "inf", "text", "bool", "exact-nonzero"],
)  # fmt: skip
def test_E8b_a_missing_negative_or_non_real_bar_is_refused(bar) -> None:
    assert any("lb_gt_c" in p for p in _problems(_spec(bar=bar)))


def test_a_zero_or_positive_bar_is_admitted() -> None:
    for c in (0.0, 0, 2.5):
        assert _problems(_spec(bar={"name": "x", "test": "bootstrap_t", "lb_gt_c": c})) == []
    assert _problems(_spec(bar={"name": "x", "test": hunt.EXACT_TEST, "lb_gt_c": 0})) == []
    assert any("lb_gt_c" in p for p in _problems(_spec(
        bar={"name": "x", "test": "bootstrap_t", "lb_gt_c": -1e-9})))  # fmt: skip


# A6: features with no as_of stamp never reach the rule


def test_E2_unstamped_features_refuse_the_run(calibrated) -> None:
    leaky = Decision("x", T0, "c", ("A",), {"settled": "YES"}, None)
    with pytest.raises(SpecRefused, match="unstamped"):
        hunt.visible_rows(Book.build([leaky], [_s("A", -10, 40, 42)]), leaky,
                          quote_max_age_s=120, census={})  # fmt: skip
    bare = Decision("y", T0, "c", ("A",))  # no features, no stamp: allowed
    assert hunt.visible_rows(Book.build([bare], [_s("A", -10, 40, 42)]), bare,
                             quote_max_age_s=120, census={})  # fmt: skip
    # the look: an oracle reading unstamped settlements on the holdout does not PASS
    book, truth = _book(50, seed=3)
    hold = Book.build([Decision(d.decision_id, d.decision_ts, d.cluster, d.tickers,
                                {"settled": truth[d.tickers[0]]}, None) for d in book.decisions],
                      [s for v in book.snapshots.values() for s in v])  # fmt: skip

    def peek(rows):
        out = []
        for r in rows:
            side = r.features.get("settled", "YES")
            ask, _ = r.quote.ask(side)
            if ask is not None and ask <= 95:
                out.append((r.ticker, side, 1))
        return out

    db = _Db()
    r = _freeze(db, rule=peek)
    v = hunt.validate(_spec(), CARD, peek, r, holdout=hold, read_holdout_outcomes=lambda: truth,
                      db=db)  # fmt: skip
    assert v.public() == {"pass": False}


# A10: every range is parsed, never compared as text


def test_E16a_an_unpadded_holdout_is_refused(calibrated) -> None:
    card = {**CARD, "window_id": "wx-2026-09", "holdout": {"start": "2026-9-1", "end": "2026-9-30"}}
    assert any("ISO date" in p for p in _problems(_spec(), card))
    reversed_ = {**CARD, "holdout": {"start": "2026-10-20", "end": "2026-10-10"}}
    assert any("start after its end" in p for p in _problems(_spec(), reversed_))
    db = _Db()
    with pytest.raises(SpecRefused, match="ISO date"):
        _freeze(db, card=card)
    assert db.hunt == []


def test_E16b_a_garbage_reversed_or_future_seen_range_is_refused(calibrated) -> None:
    for seen in ({"start": "9999", "end": "0000"}, {"start": "2026-09-30", "end": "2026-09-01"}):
        spec = _spec(provenance={"inspired_by_data_seen": [seen]})
        assert any("inspired_by_data_seen" in p for p in _problems(spec)), seen
    future = _spec(
        provenance={"inspired_by_data_seen": [{"start": "2026-09-01", "end": "2026-10-20"}]}
    )
    db = _Db(window=None)
    with pytest.raises(SpecRefused, match="after today"):  # today is 2026-10-19
        _freeze(db, kind="forward", spec=future)
    seen_today = _spec(
        provenance={"inspired_by_data_seen": [{"start": "2026-09-01", "end": "2026-10-19"}]}
    )
    assert _freeze(db, kind="forward", spec=seen_today).slot == 1


# A11: the rule's identity is its module, defaults and closure, never formatting


def _threshold_rule(t: int):
    def rule(rows):
        return [(r.ticker, "YES", 1) for r in rows if r.quote.yes_ask < t]

    return rule


def _default_rule(t: int):
    def rule(rows, t=t):
        return [(r.ticker, "YES", 1) for r in rows if r.quote.yes_ask < t]

    return rule


def _kwdefault_rule(t: int):
    def rule(rows, *, t=t):
        return [(r.ticker, "YES", 1) for r in rows if r.quote.yes_ask < t]

    return rule


def test_E17_closure_and_default_state_is_part_of_the_rule_identity() -> None:
    for make in (_threshold_rule, _default_rule, _kwdefault_rule):
        assert hunt.rule_ast_digest(make(50)) != hunt.rule_ast_digest(make(90)), make
        assert hunt.rule_ast_digest(make(50)) == hunt.rule_ast_digest(make(50)), make
    assert hunt.spec_fingerprint(_spec(), FWD_CARD, _threshold_rule(50), "forward") != (
        hunt.spec_fingerprint(_spec(), FWD_CARD, _threshold_rule(90), "forward")
    )
    # a captured function is identified by its own identity; an opaque object is refused
    assert hunt.rule_ast_digest(_oracle({"A": "YES"})) != hunt.rule_ast_digest(_oracle({"A": "NO"}))
    blob = object()

    def opaque(rows):
        return [] if blob is None else []

    with pytest.raises(SpecRefused, match="JSON"):
        hunt.rule_ast_digest(opaque)


# A7: the cache is checked, never trusted; freeze has no reps knob


def test_E7a_a_short_or_forged_cache_entry_is_recomputed(tmp_path, monkeypatch) -> None:
    cache = hunt.CalibrationCache(tmp_path / "c.json")
    key = hunt.calibration_key(_spec())
    a = hunt.alpha_i(1)
    ran: list[str] = []

    def size(*, method, alpha, reps=None, smoke=False, price=50, **kw):
        ran.append("size")
        full = hunt.size_reps(alpha) if reps is None else reps
        return hunt.SimCheck("size_smoke" if smoke else "size", alpha, hunt.live_b(alpha),
                             full, 0.0, hunt.size_limit(alpha), 1, True, price, method)  # fmt: skip

    def power(*, alpha, reps=hunt.POWER_REPS, price=50, **kw):
        ran.append("power")
        return hunt.SimCheck("power", alpha, hunt.live_b(alpha), reps, 1.0, hunt.POWER_FLOOR, 1,
                             True, price)  # fmt: skip

    assert key.size_method == hunt.SIZE_METHOD_MULTINOMIAL
    monkeypatch.setattr(hunt, "size_certificate", size)
    monkeypatch.setattr(hunt, "power_check", power)
    first = hunt.calibrate(key, alpha=a, target_c=5.0, cache=cache)
    n_checks = len(ran)
    ran.clear()
    assert hunt.calibrate(key, alpha=a, target_c=5.0, cache=cache) == first and ran == []  # hits
    data = json.loads(cache.path.read_text())
    for tag, entry in data.items():  # forge every entry: 1 rep, and a rate over its limit
        data[tag] = {**entry, "reps": 1}
    cache.path.write_text(json.dumps(data))
    hunt.calibrate(key, alpha=a, target_c=5.0, cache=cache)
    assert len(ran) == n_checks  # every short entry recomputed, none trusted
    ran.clear()
    data = json.loads(cache.path.read_text())
    tag = next(t for t, e in data.items() if e["kind"] == "size")
    data[tag] = {**data[tag], "rate": 1.0, "ok": True}  # an "ok" the rate contradicts
    cache.path.write_text(json.dumps(data))
    again = hunt.calibrate(key, alpha=a, target_c=5.0, cache=cache)
    assert ran == [] and [c.ok for c in again].count(False) == 1  # ok recomputed from the rate
    forged = (("alpha", 0.5), ("b", 1), ("limit", 1.0), ("kind", "power"), ("price", 1),
              ("method", hunt.SIZE_METHOD_INDEX), ("near_ties", -1), ("near_ties", 0.0),
              ("near_ties", 10**9))  # fmt: skip
    for field_, bad in forged:
        data = json.loads(cache.path.read_text())
        data[tag] = {**data[tag], field_: bad}
        cache.path.write_text(json.dumps(data))
        hunt.calibrate(key, alpha=a, target_c=5.0, cache=cache)
        assert ran == ["size"], field_
        ran.clear()


def test_E7b_freeze_takes_no_reps_override(calibrated) -> None:
    params = inspect.signature(hunt.freeze).parameters
    assert "reps_override" not in params and "power_reps" not in params
    with pytest.raises(TypeError):
        hunt.freeze(_spec(), CARD, _buy_yes, train=_train()[0], train_outcomes=_train()[1],
                    db=_Db(), cache=None, today=TODAY, rule_ref=RULE_REF, reps_override=1)  # fmt: skip


def test_the_charge_row_carries_its_admitting_checks(calibrated) -> None:
    db = _Db()
    _freeze(db)
    detail = json.loads(_charges(db)[0]["reason_detail"])
    assert detail["calibration"] == [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True).__dict__]


def test_the_charge_row_carries_the_size_method_and_near_ties(monkeypatch) -> None:
    """PLAN §20 (tau 2026-10-22): the charge row's calibration block names each check's
    method and its near-tie count (0 and index for the power check)."""
    checks = [hunt.SimCheck("size", 0.03, 1, 1, 0.0, 1.0, 1, True, 50, "full_b_multinomial", 2),
              hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]  # fmt: skip
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: checks)
    db = _Db()
    _freeze(db)
    block = json.loads(_charges(db)[0]["reason_detail"])["calibration"]
    assert [(c["method"], c["near_ties"]) for c in block] == [
        ("full_b_multinomial", 2), ("full_b_index", 0),
    ]  # fmt: skip


# A8: one transaction per look; a lost insert returns no verdict


def test_E14_a_nested_look_cannot_read_twice(calibrated) -> None:
    db = _Db()
    book, truth = _book(50, seed=3)
    rule = _oracle(truth)
    r = _freeze(db, rule=rule)
    reads: list[str] = []

    def inner():
        reads.append("inner")
        return {}

    def outer():
        reads.append("outer")
        hunt.validate(_spec(), CARD, rule, r, holdout=book, read_holdout_outcomes=inner, db=db)
        return truth

    v = hunt.validate(_spec(), CARD, rule, r, holdout=book, read_holdout_outcomes=outer, db=db)
    rows = [x for x in db.hunt if x["stage"] == "validate"]
    assert reads == ["outer"] and len(rows) == 1  # the inner look waits on the domain lock
    assert (rows[0]["outcome"] == "PASS") is v.passed  # what is returned is what is recorded


def test_E14_a_look_whose_insert_lost_returns_no_verdict(calibrated, monkeypatch) -> None:
    db = _Db()
    r = _freeze(db)
    real = hunt._insert
    monkeypatch.setattr(
        hunt, "_insert", lambda cur, **f: None if f["stage"] == "validate" else real(cur, **f)
    )
    with pytest.raises(SpecRefused, match="concurrent look"):
        _validate(db, r)
    assert [x["stage"] for x in db.hunt] == ["validate_charge"]


def test_the_look_is_lock_reread_read_insert_in_one_transaction(calibrated) -> None:
    db = _Db()
    r = _freeze(db)
    _validate(db, r)
    tail = db.log[db.log.index("write:validate_charge:INSUFFICIENT") + 1 :]
    assert tail == [f"lock:hunt:{_dom()}", "read", "write:validate:FAIL"]


# A12: the holdout is built inside the look; receipt_for resumes a charged, unread look


def test_E9_a_crash_building_the_holdout_is_the_one_bit(calibrated) -> None:
    db = _Db()
    r = _freeze(db)

    def broken() -> Book:
        raise KeyError("cluster")

    v = hunt.validate(_spec(), CARD, _buy_yes, r, holdout=broken, read_holdout_outcomes=dict,
                      db=db)  # fmt: skip
    assert v.public() == {"pass": False}
    assert [(x["stage"], x["reason_code"]) for x in db.hunt] == [
        ("validate_charge", "BUDGET_CHARGED_PRE_READ"), ("validate", "HUNT_NON_PASS"),
    ]  # fmt: skip


def test_receipt_for_resumes_a_charged_unread_look(calibrated) -> None:
    db = _Db()
    r = _freeze(db)
    again = hunt.receipt_for(db, _spec(), CARD, _buy_yes, "validate")
    assert (again.kind, again.fingerprint, again.slot, again.alpha, again.n) == (
        r.kind, r.fingerprint, r.slot, r.alpha, r.n,
    )  # fmt: skip
    _validate(db, again)
    with pytest.raises(SpecRefused, match="one look"):
        hunt.receipt_for(db, _spec(), CARD, _buy_yes, "validate")
    with pytest.raises(SpecRefused, match="no committed"):
        hunt.receipt_for(_Db(), _spec(), CARD, _buy_yes, "validate")


# A14: the claim loop runs until a slot is free (each collision is another charge)


def test_E1_collisions_retry_until_a_slot_is_free(calibrated) -> None:
    db = _Db()
    db.add(stage="validate_charge", outcome="INSUFFICIENT", reason_code="BUDGET_CHARGED_PRE_READ",
           subject_fingerprint="other", idempotency_key=f"hunt-charge:{_dom()}:wx-2026-10:1",
           reason_detail=json.dumps({"window": "wx-2026-10",
                                     hunt.GENERATOR_FINGERPRINT: _key("other")}),
           bar=json.dumps({"window": {"start": "2026-10-10", "end": "2026-10-20"}}))  # fmt: skip
    db.stale_reads = 6  # three attempts' reads miss the committed slot-1 row
    assert _freeze(db).slot == 2


# A15: the size certificate holds at band low, mid and high; TRAIN fills are in the band


def test_the_size_certificate_runs_at_band_low_mid_and_high(monkeypatch) -> None:
    seen: list[tuple[str, float, int]] = []

    def size(*, method, alpha, price, smoke=False, **kw):
        seen.append(("smoke" if smoke else "size", alpha, price))
        return hunt.SimCheck("size", alpha, 1, 1, 0.0, 1.0, 1, True, None, method)

    def power(*, alpha, price, **kw):
        seen.append(("power", alpha, price))
        return hunt.SimCheck("power", alpha, 1, 1, 1.0, 0.8, 1, True)

    monkeypatch.setattr(hunt, "size_certificate", size)
    monkeypatch.setattr(hunt, "power_check", power)
    a = hunt.alpha_i(1)
    key = hunt.calibration_key(_spec(calibration={"price_band": [40, 60], "rho": 0.0,
                                                  "trades_per_cluster": 1}))  # fmt: skip
    hunt.calibrate(key, alpha=a, target_c=5.0, cache=None)
    assert sorted(p for k, al, p in seen if k == "size" and al == a) == [40, 50, 60]


def test_train_fills_outside_the_declared_band_refuse(calibrated) -> None:
    narrow = _spec(calibration={"price_band": [40, 60], "rho": 0.0, "trades_per_cluster": 1})
    db = _Db()
    with pytest.raises(SpecRefused, match="price_band"):
        _freeze(db, spec=narrow)  # TRAIN asks run 31-71c
    assert _charges(db) == []


# LOW: A18-A26


def test_the_exact_bound_charges_the_largest_cluster_cost() -> None:
    gains = np.array([5.0] * 49 + [-90.0])
    costs = np.array([95.0] * 49 + [300.0])
    p = hunt.clopper_pearson_upper(1, 50, 0.05)
    assert hunt.exact_failure_bound(gains, costs, 0.05) == (1 - p) * 5.0 - p * 300.0


def test_the_statistic_digest_covers_the_null_and_verdict_code(monkeypatch) -> None:
    base = hunt.statistic_code_digest()
    for name in ("breakeven_p", "size_check", "power_check", "_simulated_rate", "size_limit",
                 "size_reps"):  # fmt: skip
        with monkeypatch.context() as m:
            m.setattr(hunt, name, _buy_yes)
            assert hunt.statistic_code_digest() != base, name
    with monkeypatch.context() as m:
        m.setattr(hunt._wpg, "ZERO_SE_TOL", hunt._wpg.ZERO_SE_TOL * 2)
        assert hunt.statistic_code_digest() != base
    assert hunt.statistic_code_digest() == base


def test_a_rule_returning_none_refuses_never_reads_as_no_trade() -> None:
    book = Book.build([_d(1, ("A",))], [_s("A", -5, 40, 42), _s("A", 1, 40, 42)])
    with pytest.raises(SpecRefused, match="None"):
        hunt.run_rule(lambda rows: None, book, quote_max_age_s=120, census={})
    assert hunt.run_rule(lambda rows: [], book, quote_max_age_s=120, census={}) == []


def test_a_caller_built_book_is_sorted() -> None:
    d1, d2 = _d(1, ("A",)), _d(2, ("A",), secs=60)
    book = Book([d2, d1], {"A": [_s("A", 30, 40, 44), _s("A", -5, 40, 42), _s("A", 1, 40, 43)]})
    assert [d.decision_id for d in book.decisions] == ["d1", "d2"]
    nxt = hunt.next_snapshot(book, "A", T0)
    assert nxt is not None and nxt.yes_ask == 43  # the first at or after decision_ts
    (row,) = hunt.visible_rows(book, d2, quote_max_age_s=120, census={})
    assert row.quote.yes_ask == 44  # the latest strictly before


def test_signal_rule_ref_is_required() -> None:
    assert any("rule_ref is required" in p for p in _problems(_spec(signal={"kind": "rule_ref"})))


@pytest.mark.parametrize(
    "over",
    [{"calibration": {"price_band": [30, 72], "rho": -0.1, "trades_per_cluster": 1}},
     {"calibration": {"price_band": [30, 72], "rho": 1.5, "trades_per_cluster": 1}},
     {"calibration": {"price_band": [30, 72], "rho": "x", "trades_per_cluster": 1}},
     {"calibration": {"price_band": [30, 72], "rho": 0.0, "trades_per_cluster": 0}},
     {"calibration": {"price_band": [30, 72], "rho": 0.0, "trades_per_cluster": 1.5}},
     {"calibration": {"price_band": [0, 50], "rho": 0.0, "trades_per_cluster": 1}},
     {"calibration": {"price_band": [50, 100], "rho": 0.0, "trades_per_cluster": 1}},
     {"calibration": {"price_band": [60, 40], "rho": 0.0, "trades_per_cluster": 1}},
     {"calibration": {"price_band": [40.5, 60], "rho": 0.0, "trades_per_cluster": 1}},
     {"calibration": {"rho": 0.0, "trades_per_cluster": 1}},
     {"decision_time": {"quote_max_age_s": "soon"}},
     {"decision_time": {"quote_max_age_s": True}},
     {"detectable_effect": [{"n_clusters": 50.0, "decidable": True, "date_reached": "2026-11-30"}]}],
    ids=["rho-neg", "rho-big", "rho-text", "tpc-0", "tpc-float", "band-0", "band-100",
         "band-reversed", "band-float", "no-band", "age-text", "age-bool", "n-float"],
)  # fmt: skip
def test_calibration_and_spec_inputs_are_validated(over) -> None:
    assert _problems(_spec(**over)), over


def test_valid_calibration_inputs_are_admitted() -> None:
    for cal in ({"price_band": [1, 93], "rho": 0.0, "trades_per_cluster": 1},
                {"price_band": [30, 30], "rho": 1.0, "trades_per_cluster": 3}):  # fmt: skip
        assert _problems(_spec(calibration=cal)) == [], cal
    dt = {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 30}
    assert _problems(_spec(decision_time=dt)) == []


def test_preflight_runs_freezes_train_checks(calibrated) -> None:
    def buy2(rows):
        return [(r.ticker, "YES", 2) for r in rows]

    tr, yes = _train()
    pre = hunt.preflight(_spec(), CARD, buy2, train=tr, train_outcomes=yes, cache=None,
                         rule_ref=RULE_REF)  # fmt: skip
    assert pre.refused and "trade_rule.size" in pre.refused
    coin = hunt.preflight(_spec(), CARD, _buy_yes, train=tr, train_outcomes=_train_coin()[1],
                          cache=None, rule_ref=RULE_REF)  # fmt: skip
    assert coin.refused and "TRAIN estimate" in coin.refused
    ok = hunt.preflight(_spec(), CARD, _buy_yes, train=tr, train_outcomes=yes, cache=None,
                        rule_ref=RULE_REF)  # fmt: skip
    assert ok.refused is None and ok.cluster_sizes == ((1, 50),)


def test_preflight_simulates_trains_own_cluster_sizes(monkeypatch) -> None:
    keys: list[hunt.CalibrationKey] = []
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda key, **kw: keys.append(key) or ok)
    tr, yes = _train_heavy()
    pre = hunt.preflight(_spec(), CARD, _buy_yes, train=tr, train_outcomes=yes, cache=None,
                         rule_ref=RULE_REF)  # fmt: skip
    assert pre.refused is None and pre.cluster_sizes == HEAVY
    assert [k.cluster_sizes for k in keys] == [HEAVY]
    keys.clear()
    none = hunt.preflight(_spec(), CARD, _buy_yes, train=tr, train_outcomes={}, cache=None,
                          rule_ref=RULE_REF)  # fmt: skip
    assert keys == [] and none.calibration == [] and none.cluster_sizes == ()
    assert none.refused and "no TRAIN cluster sizes" in none.refused


def test_size_n_never_runs_the_fixed_design() -> None:
    with pytest.raises(TypeError):
        hunt._size_n(_spec(), alpha=0.05, cache=None)  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="not a cluster-size distribution"):
        hunt._size_n(_spec(), alpha=0.05, cache=None, cluster_sizes=())


def test_the_graveyard_row_carries_every_tried_n(monkeypatch) -> None:
    def cal(key, *, alpha, **kw):
        return [hunt.SimCheck("power", alpha, 1, 1, 0.1, 0.8, 1, False)]

    monkeypatch.setattr(hunt, "calibrate", cal)
    effects = [{"n_clusters": n, "decidable": True, "date_reached": "2026-11-30"} for n in (50, 60)]
    db = _Db()
    with pytest.raises(SpecRefused, match="UNDECIDABLE_AT_FREEZE"):
        _freeze(db, spec=_spec(detectable_effect=effects))
    (row,) = db.hunt
    tried = json.loads(row["reason_detail"])["checks"]
    assert [t["n"] for t in tried] == [50, 60]
    assert all(t["checks"][0]["kind"] == "power" for t in tried)


def test_a_window_recorded_in_another_season_is_not_charged(calibrated) -> None:
    db = _Db(window=None)
    _window_row(db, "wx-2026-10", "2026-10-10", "2026-10-20", season="wx-2025")
    with pytest.raises(SpecRefused, match="recorded in season 'wx-2025'"):
        _freeze(db)
    assert db.hunt == []


def test_a_card_misnaming_a_windows_range_cannot_retire_it(calibrated) -> None:
    """The window record is checked BEFORE the TRAIN-exposure check: a card claiming the
    window with another range (one TRAIN reaches into) is refused, and never writes the
    HOLDOUT_EXPOSED row that would retire the real window."""
    db = _Db()
    wrong = {**CARD, "holdout": {"start": "2026-09-01", "end": "2026-09-30"}}  # TRAIN: 09-15..17
    with pytest.raises(SpecRefused, match="is not window wx-2026-10's record"):
        _freeze(db, card=wrong)
    assert db.hunt == []
    assert _freeze(db).slot == 1


def test_a_forward_look_counts_nothing_after_the_season_clock(calibrated, monkeypatch) -> None:
    reg = T0 + timedelta(hours=94)  # 2026-10-19 16:00 UTC
    _set_clock(monkeypatch, reg)
    spec = _spec(
        detectable_effect=[{"n_clusters": 50, "decidable": True, "date_reached": "2026-10-20"}]
    )
    book, truth = _book(50, seed=4, start_h=95)  # 10-19 17:00 UTC .. 10-21 18:00 UTC
    rule = _oracle(truth)
    short = _Db(window=None, clock_end="2026-10-20")
    r = _freeze(short, kind="forward", spec=spec, rule=rule)
    v = hunt.forward_look(spec, FWD_CARD, rule, r, book=book, read_outcomes=lambda: truth, db=short)
    assert v.public() == {"pass": False}  # the clusters after the 10-20 clock do not count
    full = _Db(window=None)
    r = _freeze(full, kind="forward", spec=spec, rule=rule)
    assert hunt.forward_look(spec, FWD_CARD, rule, r, book=book, read_outcomes=lambda: truth,
                             db=full).passed  # fmt: skip


def test_a_one_day_window_is_a_range() -> None:
    db = _Db(window=None)
    w = hunt.open_window(db, **_win_args(start="2026-11-01", end="2026-11-01"))
    assert (w.start, w.end) == ("2026-11-01", "2026-11-01")


def test_the_tenth_charge_of_a_window_is_resumable_not_retired(calibrated) -> None:
    """A12: the 10th charge retires its window, and its own look must still run: a freeze
    of that fingerprint says AlreadyCharged (resume), never "retired" (stranded)."""
    db = _Db()
    for _ in range(9):
        _charge_row(db)
    r = _freeze(db)
    assert r.slot == 10 and hunt.window_state(db.hunt, "wx-2026-10").retired
    with pytest.raises(hunt.AlreadyCharged):
        _freeze(db)
    with pytest.raises(SpecRefused, match="retired"):  # any other spec: retired
        _freeze(db, spec=_spec(trade_rule=_tr(**{"v": 2})))
    # 10 < n clusters: a shortfall, so no bootstrap at alpha_10's B of ~33M resamples
    _validate(db, hunt.receipt_for(db, _spec(), CARD, _buy_yes, "validate"),
              holdout=_book(10, seed=3))  # fmt: skip
    assert db.hunt[-1]["stage"] == "validate"


# ── Fold r2 (panel round 2): F1-F9 ─────────────────────────────────────────────


def _fwd_charge(db: _Db) -> dict[str, Any]:
    (charge,) = [r for r in db.hunt if r["stage"] == "forward_charge"]
    return charge


def _edit_json(row: dict[str, Any], col: str, **changes: Any) -> None:
    """Rewrite a committed row's JSON column in place (a hand-built or corrupted row)."""
    value = json.loads(row[col])
    for k, v in changes.items():
        if v is _DROP:
            value.pop(k, None)
        else:
            value[k] = v
    row[col] = json.dumps(value)


_DROP = object()


def test_F1_freeze_takes_no_caller_instant() -> None:
    assert "now" not in inspect.signature(hunt.freeze).parameters


@pytest.mark.parametrize(
    ("at", "ok"),
    [
        (datetime(1970, 1, 1, tzinfo=UTC), False),
        (datetime(2026, 10, 1, tzinfo=UTC), False),
        (datetime(2026, 10, 19, 3, 59, tzinfo=UTC), False),  # 10-18 23:59 ET
        (datetime(2026, 10, 19, 4, 0, tzinfo=UTC), True),  # 10-19 00:00 ET
        (datetime(2026, 10, 20, 3, 59, tzinfo=UTC), True),  # 10-19 23:59 ET
        (datetime(2026, 10, 20, 4, 0, tzinfo=UTC), False),  # 10-20 00:00 ET
    ],
    ids=["1970", "10-01", "day-before-last-minute", "day-first-minute", "day-last-minute",
         "day-after"],
)  # fmt: skip
def test_F1_a_forward_charge_registers_only_on_its_clocks_et_day(
    calibrated, monkeypatch, at, ok
) -> None:
    """X1a: the registration instant is the clock's, and its ET day must BE today, so the
    span start the firewall checked and the look's read cutoff are one day."""
    db = _Db(window=None)
    _set_clock(monkeypatch, at)
    if ok:
        _freeze(db, kind="forward")
        detail = json.loads(_fwd_charge(db)["reason_detail"])
        assert detail["registered_at"] == at.isoformat()
        return
    with pytest.raises(SpecRefused, match="clock"):
        _freeze(db, kind="forward")
    assert _charges(db) == []


def test_F1_a_backdated_clock_cannot_read_a_recorded_windows_holdout(
    calibrated, monkeypatch
) -> None:
    """X1b: a clock on 10-01 against today 10-19 (the firewall's span start) is refused, so
    no forward look reads the recorded window 10-01..10-18."""
    db = _Db(window=None)
    _window_row(db, "wx-2026-oct", "2026-10-01", "2026-10-18", units=50)
    _set_clock(monkeypatch, datetime(2026, 10, 1, tzinfo=UTC))
    with pytest.raises(SpecRefused, match="clock"):
        _freeze(db, kind="forward")
    assert _charges(db) == []


def test_F1_a_naive_clock_registers_nothing(calibrated, monkeypatch) -> None:
    db = _Db(window=None)
    _set_clock(monkeypatch, datetime(2026, 10, 19, 16, 0))
    with pytest.raises(SpecRefused, match="zone"):
        _freeze(db, kind="forward")
    assert _charges(db) == []


def test_F1_hunt_today_reads_the_hunt_clock(monkeypatch) -> None:
    _set_clock(monkeypatch, datetime(2026, 10, 20, 3, 59, tzinfo=UTC))
    assert hunt.hunt_today() == date(2026, 10, 19)
    _set_clock(monkeypatch, datetime(2026, 10, 20, 4, 0, tzinfo=UTC))
    assert hunt.hunt_today() == date(2026, 10, 20)


@pytest.mark.parametrize(("start_h", "passed"), [(81, False), (83, True)])
def test_F1_a_forward_look_counts_no_decision_before_its_span_start(
    calibrated, start_h, passed
) -> None:
    """The second guard: with the charge's registration instant rewritten to 1970, only
    decisions on or after ``bar.span.start`` (10-19 ET) count. 81: the first decision is
    10-18 23:00 ET (49 count, a shortfall); 83: all 50 are on 10-19 or later."""
    db = _Db(window=None)
    book, truth = _book(50, seed=4, start_h=start_h)
    rule = _oracle(truth)
    r = _freeze(db, kind="forward", rule=rule)
    _edit_json(_fwd_charge(db), "reason_detail", registered_at="1970-01-01T00:00:00+00:00")
    v = hunt.forward_look(_spec(), FWD_CARD, rule, r, book=book, read_outcomes=lambda: truth, db=db)
    assert v.passed is passed


@pytest.mark.parametrize(
    "span", [_DROP, {}, {"end": "2026-12-31"}, "2026-10-19", {"start": "19 Oct"}],
    ids=["no-span", "empty", "no-start", "a-string", "not-iso"],
)  # fmt: skip
def test_F1_a_forward_charge_without_a_span_start_refuses_the_look(calibrated, span) -> None:
    db = _Db(window=None)
    book, truth = _book(50, seed=4, start_h=95)
    rule = _oracle(truth)
    r = _freeze(db, kind="forward", rule=rule)
    _edit_json(_fwd_charge(db), "bar", span=span)
    with pytest.raises(SpecRefused, match="span"):
        hunt.forward_look(_spec(), FWD_CARD, rule, r, book=book, read_outcomes=lambda: truth,
                          db=db)  # fmt: skip
    assert [x["stage"] for x in db.hunt] == ["forward_charge"]  # no verdict row


def test_F2_a_forward_card_misnaming_a_recorded_window_cannot_retire_it(calibrated) -> None:
    """ADJ-1: the window record is checked for EITHER kind before the TRAIN-exposure
    check, so a forward card naming wx-2026-10 with another range (one TRAIN reaches into)
    is refused and writes no HOLDOUT_EXPOSED row."""
    db = _Db()  # wx-2026-10 recorded 10-10..10-20
    card = {**FWD_CARD, "window_id": "wx-2026-10",
            "holdout": {"start": "2026-09-01", "end": "2026-09-30"}}  # fmt: skip
    with pytest.raises(SpecRefused, match="is not window wx-2026-10's record"):
        _freeze(db, kind="forward", card=card)  # TRAIN is 09-15..09-17
    assert db.hunt == []
    assert not hunt.window_state(db.rows, "wx-2026-10").retired


def test_F2_a_forward_card_naming_a_window_with_its_record_still_retires_an_exposed_one(
    calibrated,
) -> None:
    """The control: the card's range IS the record and TRAIN reaches into it, so the
    exposure is real and the window retires (no refund)."""
    db = _Db(window=None)
    _window_row(db, "wx-2026-09", "2026-09-01", "2026-09-30")
    card = {**FWD_CARD, "window_id": "wx-2026-09",
            "holdout": {"start": "2026-09-01", "end": "2026-09-30"}}  # fmt: skip
    with pytest.raises(SpecRefused, match="HOLDOUT_EXPOSED"):
        _freeze(db, kind="forward", card=card)
    assert hunt.window_state(db.rows, "wx-2026-09").retired


def test_F3_an_unreachable_n_is_skipped_for_a_reachable_larger_one(calibrated) -> None:
    """X9: n 50 is reached after the clock, n 60 before it: the charge sizes at 60."""
    spec = _spec(detectable_effect=[
        {"n_clusters": 50, "decidable": True, "date_reached": "2027-06-01"},
        {"n_clusters": 60, "decidable": True, "date_reached": "2026-11-30"},
    ])  # fmt: skip
    db = _Db(window=None)
    r = _freeze(db, kind="forward", spec=spec)
    assert r.n == 60 and json.loads(_fwd_charge(db)["reason_detail"])["n"] == 60


def test_F3_a_validate_skips_an_n_above_the_windows_units(calibrated) -> None:
    effects = [{"n_clusters": n, "decidable": True, "date_reached": "2026-11-30"} for n in (50, 60)]
    assert _freeze(_Db(units=55), spec=_spec(detectable_effect=effects)).n == 50
    with pytest.raises(SpecRefused, match="UNDECIDABLE_AT_FREEZE.*units"):
        _freeze(_Db(units=49), spec=_spec(detectable_effect=effects))


def test_F4_a_family_retired_under_the_lock_is_a_refusal_with_its_row(calibrated) -> None:
    """X10: the candidate read misses the season's 10 charges; the LOCKED re-read sees
    them. That is FORWARD_FAMILY_RETIRED (a SpecRefused with its row), never a raw
    internal exception. Two stale reads: freeze's window-record read, then the
    candidate's."""
    db = _Db(window=None)
    for j in range(1, 11):
        db.add(stage="forward_charge", outcome="INSUFFICIENT", reason_code="BUDGET_CHARGED_PRE_READ",
               subject_fingerprint=f"fp{j}", idempotency_key=f"hunt-fwd:{_dom()}:wx-2026:{j}",
               reason_detail=json.dumps({"season": "wx-2026", "j": j,
                                         hunt.GENERATOR_FINGERPRINT: _key(f"fp{j}")}),
               bar=json.dumps({"season": "wx-2026",
                               "span": {"start": "2026-10-19", "end": "2026-12-31"}}))  # fmt: skip
    db.stale_reads = 2
    with pytest.raises(SpecRefused, match="FORWARD_FAMILY_RETIRED"):
        _freeze(db, kind="forward")
    last = db.hunt[-1]
    assert (last["stage"], last["reason_code"]) == ("forward_charge_refused",
                                                    "FORWARD_FAMILY_RETIRED")  # fmt: skip


@pytest.mark.parametrize(
    "span", [_DROP, {"start": "2026-10-19"}, {"end": "2026-12-31"}],
    ids=["no-span", "no-end", "no-start"],
)  # fmt: skip
def test_F5_a_charged_forward_span_missing_a_bound_refuses_never_skips(calibrated, span) -> None:
    """X5: open_window and a validate's overlap check read every charged forward span; a
    malformed one refuses, as windows_of refuses a malformed window record."""
    db = _Db()
    bar: dict[str, Any] = {"season": "wx-2026"}
    if span is not _DROP:
        bar["span"] = span
    db.add(stage="forward_charge", outcome="INSUFFICIENT", reason_code="BUDGET_CHARGED_PRE_READ",
           subject_fingerprint="fp-f",
           reason_detail=json.dumps({"season": "wx-2026", "j": 1,
                                     hunt.GENERATOR_FINGERPRINT: _key("fp-f")}),
           bar=json.dumps(bar))  # fmt: skip
    with pytest.raises(SpecRefused, match="bar.span"):
        hunt.open_window(db, **_win_args())
    with pytest.raises(SpecRefused, match="bar.span"):
        _freeze(db)
    assert len(_charges(db)) == 1  # only the hand-built row


def test_F5_a_charged_window_missing_a_bound_refuses_a_forward_freeze(calibrated) -> None:
    db = _Db(window=None)
    db.add(stage="validate_charge", outcome="INSUFFICIENT", reason_code="BUDGET_CHARGED_PRE_READ",
           subject_fingerprint="o1",
           reason_detail=json.dumps({"window": "wx-2026-07",
                                     hunt.GENERATOR_FINGERPRINT: _key("o1")}),
           bar=json.dumps({"window": {"start": "2026-07-01"}}))  # fmt: skip
    with pytest.raises(SpecRefused, match="bar.window"):
        _freeze(db, kind="forward")
    assert [r["stage"] for r in db.hunt] == ["validate_charge"]


@pytest.mark.parametrize(
    ("over", "card_over", "needle"),
    [
        ({}, {"holdout": "2026-10-10"}, "holdout"),
        ({"decision_time": "soon"}, {}, "decision_time"),
        ({"unit": "game"}, {}, "unit"),
        ({"trade_rule": "size 1"}, {}, "trade_rule"),
        ({"signal": "rules.py:rule"}, {}, "signal"),
        ({"provenance": "seen it"}, {}, "provenance"),
    ],
    ids=["holdout", "decision_time", "unit", "trade_rule", "signal", "provenance"],
)  # fmt: skip
def test_F6_a_non_mapping_field_is_a_refusal_line_never_a_crash(over, card_over, needle) -> None:
    problems = _problems(_spec(**over), {**CARD, **card_over})
    assert any(needle in p and "not a mapping" in p for p in problems), problems


def test_F7_the_calibration_graveyard_row_says_why(monkeypatch) -> None:
    monkeypatch.setattr(hunt, "calibrate", lambda key, *, alpha, **kw: [
        hunt.SimCheck("power", alpha, 1, 1, 0.1, 0.8, 1, False)])  # fmt: skip
    db = _Db()
    with pytest.raises(SpecRefused, match="UNDECIDABLE_AT_FREEZE") as exc:
        _freeze(db)
    detail = json.loads(db.hunt[-1]["reason_detail"])
    assert detail["why"] == [exc.value.reason] and "power@" in detail["why"][0]


def _twin(t):
    def rule(rows, t=t):
        if isinstance(t, tuple):
            return [(r.ticker, "YES", 1) for r in rows if r.quote.yes_ask < t[0]]
        return [(r.ticker, "NO", 1) for r in rows if r.quote.yes_ask < 40]

    return rule


def test_F8_a_tuple_and_a_list_are_two_rule_identities() -> None:
    assert hunt.rule_ast_digest(_twin((50,))) != hunt.rule_ast_digest(_twin([50]))
    assert hunt.rule_ast_digest(_twin((50,))) == hunt.rule_ast_digest(_twin((50,)))


def test_F8_a_non_string_dict_key_refuses() -> None:
    with pytest.raises(SpecRefused, match="key"):
        hunt.rule_ast_digest(_twin({1: 50}))


def test_F8_an_imported_constant_is_part_of_the_rule_identity(tmp_path, monkeypatch) -> None:
    """ADJ-2: a global the rule names, imported from ANOTHER module, is bound by value."""
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    (tmp_path / "f8_rules.py").write_text(
        "from f8_params import THRESHOLD\n\n"
        "def rule(rows):\n    return [(r.ticker, 'YES', 1) for r in rows if r.quote.yes_ask < THRESHOLD]\n\n"
        "def nested(rows):  # THRESHOLD is loaded by the lambda's code object only\n"
        "    return [(r.ticker, 'YES', 1) for r in sorted(rows, key=lambda r: r.quote.yes_ask - THRESHOLD)]\n"
    )
    digs, nested = [], []
    for value in (50, 90, 50):
        (tmp_path / "f8_params.py").write_text(f"THRESHOLD = {value}\n")
        for m in ("f8_rules", "f8_params"):
            sys.modules.pop(m, None)
        importlib.invalidate_caches()
        mod = __import__("f8_rules")
        digs.append(hunt.rule_ast_digest(mod.rule))
        nested.append(hunt.rule_ast_digest(mod.nested))
    for m in ("f8_rules", "f8_params"):
        sys.modules.pop(m, None)
    assert digs[0] != digs[1] and digs[0] == digs[2]
    assert nested[0] != nested[1] and nested[0] == nested[2]


def test_F9_M1_a_forward_span_over_an_uncharged_recorded_window_is_refused(calibrated) -> None:
    """The forward side of the A3 firewall: a RECORDED window no charge has touched yet
    still bars a forward span over its holdout; one before the span does not."""
    db = _Db(window=None)
    _window_row(db, "wx-2026-11", "2026-11-01", "2026-11-10")
    with pytest.raises(SpecRefused, match="overlaps a declared holdout"):
        _freeze(db, kind="forward")
    assert _charges(db) == []
    ok = _Db(window=None)
    _window_row(ok, "wx-2026-09", "2026-09-01", "2026-09-30")
    assert _freeze(ok, kind="forward").slot == 1


@pytest.mark.parametrize(
    ("registered_at", "needle"),
    [(_DROP, "no registration instant"), ("2026-10-19T16:00:00", "no zone")],
    ids=["M2-missing", "M6-naive"],
)  # fmt: skip
def test_F9_M2_M6_a_forward_charge_without_an_aware_registration_refuses_the_look(
    calibrated, registered_at, needle
) -> None:
    db = _Db(window=None)
    book, truth = _book(50, seed=4, start_h=95)
    rule = _oracle(truth)
    r = _freeze(db, kind="forward", rule=rule)
    _edit_json(_fwd_charge(db), "reason_detail", registered_at=registered_at)
    with pytest.raises(SpecRefused, match=needle):
        hunt.forward_look(_spec(), FWD_CARD, rule, r, book=book, read_outcomes=lambda: truth,
                          db=db)  # fmt: skip
    assert [x["stage"] for x in db.hunt] == ["forward_charge"]


@pytest.mark.parametrize(("stale", "slot"), [(21, 2), (100, None)])
def test_F9_M4_a_freeze_claims_within_eleven_attempts(calibrated, stale, slot) -> None:
    """The window-record check reads once, then each attempt reads twice (candidate, then
    under the lock). 21 stale reads are that one and 10 attempts at the taken slot 1, so
    the 11th attempt (MAX_CLAIM_ATTEMPTS) claims slot 2; 100 outlast any small bound:
    contended, never an unbounded loop. (More attempts are harmless: a must-SURVIVE
    control in the sweep.)"""
    db = _Db()
    db.add(stage="validate_charge", outcome="INSUFFICIENT", reason_code="BUDGET_CHARGED_PRE_READ",
           subject_fingerprint="other", idempotency_key=f"hunt-charge:{_dom()}:wx-2026-10:1",
           reason_detail=json.dumps({"window": "wx-2026-10",
                                     hunt.GENERATOR_FINGERPRINT: _key("other")}),
           bar=json.dumps({"window": {"start": "2026-10-10", "end": "2026-10-20"}}))  # fmt: skip
    db.stale_reads = stale
    if slot is not None:
        assert _freeze(db).slot == slot
        return
    with pytest.raises(SpecRefused, match="contended"):
        _freeze(db)
    assert len(_charges(db)) == 1


def _train_asks() -> tuple[int, int]:
    fills = hunt.run_rule(_buy_yes, _train()[0], quote_max_age_s=120, census={})
    asks = [f.ask for f in fills]
    return min(asks), max(asks)


@pytest.mark.parametrize(("dlo", "dhi", "ok"), [(0, 0, True), (1, 0, False), (0, -1, False)])
def test_F9_M7_the_train_band_admits_its_bounds_and_nothing_outside(dlo, dhi, ok) -> None:
    lo, hi = _train_asks()
    spec = _spec(calibration={"price_band": [lo + dlo, hi + dhi], "rho": 0.0,
                              "trades_per_cluster": 1})  # fmt: skip
    problems = hunt.train_problems(spec, _buy_yes, *_train())
    assert (not any("price_band" in p for p in problems)) is ok, problems


@pytest.mark.parametrize(
    ("day", "counts"),
    [("2026-10-09", False), ("2026-10-10", True), ("2026-10-20", True), ("2026-10-21", False)],
)
def test_F9_M8_a_validate_counts_its_bound_days_and_nothing_outside(
    calibrated, day, counts
) -> None:
    """49 holdout clusters inside 10-10..10-20 and one more at noon ET on ``day``: the
    look reaches its n of 50 only when ``day`` is inside the window."""
    db = _Db()
    inside, t_in = _book(49, seed=3)
    at = datetime.fromisoformat(day).replace(hour=16, tzinfo=UTC)
    edge, t_edge = _book(1, seed=7, start_h=int((at - T0).total_seconds()) // 3600)
    truth = {**t_in, **t_edge}
    rule = _oracle(truth)
    r = _freeze(db, rule=rule)
    both = Book.build(inside.decisions + edge.decisions,
                      [s for b in (inside, edge) for v in b.snapshots.values() for s in v])  # fmt: skip
    v = hunt.validate(_spec(), CARD, rule, r, holdout=both, read_holdout_outcomes=lambda: truth,
                      db=db)  # fmt: skip
    assert v.passed is counts
