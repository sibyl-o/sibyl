"""The RSI hunt harness (``sibyl.research.hunt``, PLAN.md PR1): its guards, each pinned
from both sides.

The guards: look-ahead is strict (a quote at decision_ts is not visible), the fill is the
NEXT snapshot's ask, the fee is charged at the declared size, the α charge is written
before the holdout is read, a FAIL reveals the pass bit only, the ledger counts by stage,
and controls (a)-(d) run before any charge.
"""

from __future__ import annotations

import contextlib
import importlib.util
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
from sibyl.research import hunt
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
                   quote_max_age_s=120)  # fmt: skip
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


def _spec(**over: Any) -> dict[str, Any]:
    spec = {
        "spec_version": "hunt-spec-1",
        "name": "test-spec",
        "domain": "weather",
        "venue_terms_checked": {"source": "venue_determination.rules", "by": "test"},
        "population": {"view": "test_view"},
        "decision_time": {"quote_max_age_s": 120},
        "signal": {"kind": "rule_ref"},
        "trade_rule": {"size": 1},
        "unit": {"cluster": "series×target_date", "stat": "ratio_per_contract"},
        "bar": {"name": "venue-net-v1", "test": "bootstrap_t", "lb_gt_c": 0.0},
        "detectable_effect": [{"n_clusters": 50, "decidable": True}],
        "target_effect_c": 5.0,
        "calibration": {"price_band": [40, 60], "rho": 0.0, "trades_per_cluster": 1},
        "mechanism": "prose",
        "provenance": {"inspired_by_data_seen": []},
    }
    spec.update(over)
    return spec


CARD = {
    "window_id": "wx-2026-10",
    "season_id": "wx-2026",
    "holdout": {"start": "2026-10-10", "end": "2026-10-20"},
    "numbers": [{"value": 3, "cite": "P001"}],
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
    problems = hunt.freeze_problems(_spec(**over), card, _buy_yes)
    assert problems and any(needle in p for p in problems), problems


def test_a_clean_spec_freezes_and_a_matching_rule_digest_is_accepted() -> None:
    assert hunt.freeze_problems(_spec(), CARD, _buy_yes) == []
    sig = {"kind": "rule_ref", "rule_digest": hunt.rule_digest(_buy_yes)}
    assert hunt.freeze_problems(_spec(signal=sig), CARD, _buy_yes) == []


def _buy_yes_reformatted(rows):
    # a comment, and other formatting: the same rule
    return [ (r.ticker,  "YES", 1)   for r in rows ]  # fmt: skip


def _buy_yes_reformatted_inner(rows):
    return [(r.ticker, "YES", 1) for r in rows]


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
    """A TRAIN slice dated before the holdout (T0 is 2026-10-15; shift back 30 days)."""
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
    a, _ = hunt.controls_ab(book, outcomes, quote_max_age_s=120, test="bootstrap_t", b=4000)
    assert a.name == "a_venue_identity" and a.ok and a.detail.startswith("0 trades")


def test_control_b_the_oracle_passes() -> None:
    book, outcomes = _book(50)
    _, b = hunt.controls_ab(book, outcomes, quote_max_age_s=120, test="bootstrap_t", b=4000)
    assert b.name == "b_oracle" and b.ok


def test_control_b_fails_when_the_slice_cannot_show_even_an_oracle() -> None:
    book, outcomes = _book(1)
    _, b = hunt.controls_ab(book, outcomes, quote_max_age_s=120, test="bootstrap_t", b=4000)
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
    cache = hunt.CalibrationCache(tmp_path / "cal.json")
    key = hunt.calibration_key(_spec())
    a = hunt.alpha_i(1)
    first = hunt.calibrate(key, alpha=a, target_c=5.0, cache=cache, reps_override=60, power_reps=20)
    assert [(c.kind, c.alpha) for c in first] == [("size_smoke", 0.05), ("size", a), ("power", a)]

    class _Ran(Exception):
        pass

    def _ran(**kw: Any) -> Any:
        raise _Ran

    monkeypatch.setattr(hunt, "size_check", _ran)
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

    def __init__(self, *, season: str | None = "wx-2026", clock_end: str = "2026-12-31") -> None:
        self.rows: list[dict[str, Any]] = []
        self.log: list[str] = []
        self.fail_reads = False
        self.fail_writes = False
        self.stale_reads = 0  # the next N ledger reads see no rows (a racing freeze)
        if season:  # the operator's open season (ADR-032 B2)
            self.add(stage="season_open", outcome="ABANDONED", reason_code="season_open",
                     idempotency_key=f"hunt-season:weather:{season}",
                     reason_detail=json.dumps({"season": season, "clock_end": clock_end}))  # fmt: skip

    @property
    def hunt(self) -> list[dict[str, Any]]:
        """Every row but the season record: what a freeze or a look wrote."""
        return [r for r in self.rows if r["stage"] != "season_open"]

    @contextlib.contextmanager
    def transaction(self):
        pending: list[dict[str, Any]] = []
        yield _Conn(self, pending)
        for r in pending:
            self.rows.append(r)
            self.log.append(f"write:{r['stage']}:{r['outcome']}")

    def add(self, **row: Any) -> None:
        base = dict.fromkeys(_COLUMNS)
        base.update(
            subject_kind="hunt_spec", domain="weather", idempotency_key=f"seed{len(self.rows)}"
        )
        base.update(row)
        self.rows.append(base)


class _Conn:
    def __init__(self, db: _Db, pending: list[dict[str, Any]]) -> None:
        self.db, self.pending = db, pending

    @contextlib.contextmanager
    def cursor(self):
        yield _Cur(self.db, self.pending)


class _Cur:
    def __init__(self, db: _Db, pending: list[dict[str, Any]]) -> None:
        self.db, self.pending, self.out = db, pending, None

    def execute(self, sql: str, params: Any = None) -> None:
        if "pg_advisory_xact_lock" in sql:
            self.db.log.append(f"lock:{params[0]}")
        elif sql.lstrip().startswith("SELECT") and "research_verdicts" in sql:
            if self.db.fail_reads:
                raise RuntimeError("PG down")
            kind, domain = params
            if self.db.stale_reads:
                self.db.stale_reads -= 1
                rows = [r for r in self.db.rows if r["stage"] == "season_open"]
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


def _charge_row(db: _Db, *, window: str = "wx-2026-10", fp: str | None = None, start="2026-10-10", end="2026-10-20") -> None:  # fmt: skip
    db.add(stage="validate_charge", outcome="INSUFFICIENT", reason_code="BUDGET_CHARGED_PRE_READ",
           subject_fingerprint=fp or f"other{len(db.rows)}",
           reason_detail=json.dumps({"window": window}),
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
#: A forward card: its window's holdout ends before the forward span (today, the clock].
FWD_CARD = {
    **CARD,
    "window_id": "wx-2026-08",
    "holdout": {"start": "2026-08-01", "end": "2026-08-31"},
}


def _freeze(db: _Db, *, spec=None, card=None, rule=_buy_yes, kind="validate", train=None,
            today=TODAY):  # fmt: skip
    tr, tr_out = train or _train()
    card = card or (CARD if kind == "validate" else FWD_CARD)
    return hunt.freeze(spec or _spec(), card, rule, train=tr, train_outcomes=tr_out, db=db,
                       cache=None, kind=kind, today=today)  # fmt: skip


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
        "validate_charge", "INSUFFICIENT", "BUDGET_CHARGED_PRE_READ", "hunt-charge:weather:wx-2026-10:1",
    )  # fmt: skip
    assert json.loads(row["reason_detail"]) == {
        "alpha": hunt.alpha_i(1),
        "n": 50,
        "window": "wx-2026-10",
        "i": 1,
        "season": "wx-2026",
    }
    assert row["subject_kind"] == "hunt_spec" and "lock:hunt:weather:wx-2026-10:validate" in db.log


def test_the_ith_freeze_commits_alpha_i(calibrated) -> None:
    db = _Db()
    for _ in range(3):
        _charge_row(db)
    r = _freeze(db)
    assert (r.slot, r.alpha) == (4, hunt.alpha_i(4))
    assert db.hunt[-1]["idempotency_key"] == "hunt-charge:weather:wx-2026-10:4"


def test_a_racing_freeze_that_took_the_slot_moves_this_one_on(calibrated) -> None:
    """The first read saw no charge (i=1); under the lock the ledger shows one (another
    freeze won slot 1): this freeze retries and commits slot 2, never a second slot 1."""
    db = _Db()
    _charge_row(db)
    db.stale_reads = 1
    r = _freeze(db)
    assert r.slot == 2 and db.hunt[-1]["idempotency_key"] == "hunt-charge:weather:wx-2026-10:2"


def test_a_taken_slot_key_is_never_reused(calibrated) -> None:
    """The UNIQUE key is the slot: a row already holding slot 1's key (whatever its stage)
    makes the insert a no-op, and this freeze does not claim that slot."""
    db = _Db()
    db.add(stage="something_else", outcome="ABANDONED", idempotency_key="hunt-charge:weather:wx-2026-10:1",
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
    seen = {"inspired_by_data_seen": [{"start": "2026-10-18", "end": "2026-10-25"}]}
    with pytest.raises(SpecRefused, match="FORWARD"):
        _freeze(db, spec=_spec(provenance=seen))
    assert db.hunt == []
    assert _freeze(db, spec=_spec(provenance=seen), kind="forward").kind == "forward"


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
    # the only detail: the charge it binds to (the same whatever happened), ADR-032 §8
    charge = next(x for x in db.hunt if x["stage"] == "validate_charge")
    assert json.loads(row["reason_detail"]) == {"charge_verdict_id": charge["verdict_id"]}
    assert hunt.NOT_PASSED == "HUNT_NON_PASS"


def test_a_pass_carries_its_bound_and_n(calibrated) -> None:
    db = _Db()
    book, truth = _book(50, seed=3)
    rule = hunt.oracle_rule(truth)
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
    rule = hunt.oracle_rule(truth)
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
    db = _Db()
    r1 = _freeze(db, kind="forward")
    r2 = _freeze(db, kind="forward", spec=_spec(trade_rule={"size": 1, "variant": 2}))
    assert (r1.slot, r1.alpha, r2.slot, r2.alpha) == (1, hunt.alpha_i(1), 2, hunt.alpha_i(2))
    assert [x["idempotency_key"] for x in db.hunt] == [
        "hunt-fwd:weather:wx-2026:1",
        "hunt-fwd:weather:wx-2026:2",
    ]
    assert all(x["stage"] == "forward_charge" for x in db.hunt)
    # validate slots are a separate family (a window whose holdout no forward span reads)
    july = {
        **CARD,
        "window_id": "wx-2026-07",
        "holdout": {"start": "2026-07-01", "end": "2026-07-31"},
    }
    assert _freeze(db, spec=_spec(trade_rule={"size": 1, "variant": 3}), card=july).slot == 1


def test_a_forward_look_reads_only_decisions_after_registration(calibrated) -> None:
    db = _Db()
    early, truth_e = _book(50, seed=3)
    late, truth_l = _book(50, seed=4, start_h=100)
    truth = {**truth_e, **truth_l}
    rule = hunt.oracle_rule(truth)
    r = _freeze(db, kind="forward", rule=rule)
    registered = T0 + timedelta(hours=60)
    both = Book.build(
        early.decisions + late.decisions,
        [s for b in (early, late) for v in b.snapshots.values() for s in v],
    )
    v = hunt.forward_look(_spec(), CARD, rule, r, book=both, read_outcomes=lambda: truth, db=db,
                          registered_at=registered)  # fmt: skip
    assert v.passed and v.n_clusters == 50  # the 50 after registration only
    short = hunt.forward_look  # a second look is refused (one look)
    with pytest.raises(SpecRefused):
        short(
            _spec(),
            CARD,
            rule,
            r,
            book=both,
            read_outcomes=lambda: truth,
            db=db,
            registered_at=registered,
        )


def test_a_forward_shortfall_is_spent_and_one_bit(calibrated) -> None:
    db = _Db()
    book, truth = _book(50, seed=3)
    rule = hunt.oracle_rule(truth)
    r = _freeze(db, kind="forward", rule=rule)
    v = hunt.forward_look(
        _spec(),
        CARD,
        rule,
        r,
        book=book,
        read_outcomes=lambda: truth,
        db=db,
        registered_at=T0 + timedelta(hours=30),
    )  # fmt: skip  (only 9 after)
    assert v.public() == {"pass": False}
    assert db.hunt[-1]["stage"] == "forward" and db.hunt[-1]["reason_code"] == "HUNT_NON_PASS"


# ── the archive is never a side channel; one literal; the holdout's one reader ──


def test_recent_failures_never_returns_a_hunt_row() -> None:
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
    s = hunt.open_season(db, domain="weather", season="wx-2026", clock_end="2026-12-31",
                         opened_by="operator", today=TODAY)  # fmt: skip
    assert s == hunt.Season("wx-2026", "2026-12-31")
    assert db.rows[-1]["idempotency_key"] == "hunt-season:weather:wx-2026"
    with pytest.raises(SpecRefused, match="one at a time"):
        hunt.open_season(db, domain="weather", season="wx-2027", clock_end="2027-12-31",
                         opened_by="operator", today=TODAY)  # fmt: skip
    # after the clock passes, the next season may open
    later = date(2027, 1, 2)
    hunt.open_season(db, domain="weather", season="wx-2027", clock_end="2027-12-31",
                     opened_by="operator", today=later)  # fmt: skip
    _charge_row(db, window="wx-2027-03")
    with pytest.raises(SpecRefused, match="never a window"):
        hunt.open_season(db, domain="weather", season="wx-2027-03", clock_end="2028-12-31",
                         opened_by="operator", today=date(2028, 1, 1))  # fmt: skip


def test_the_tenth_forward_charge_is_the_last(calibrated) -> None:
    db = _Db()
    for j in range(1, 11):
        r = _freeze(db, kind="forward", spec=_spec(trade_rule={"size": 1, "variant": j}))
        assert (r.slot, r.alpha) == (j, hunt.alpha_i(j))
    with pytest.raises(SpecRefused, match="FORWARD_FAMILY_RETIRED"):
        _freeze(db, kind="forward", spec=_spec(trade_rule={"size": 1, "variant": 11}))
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
    db = _Db()
    _freeze(db, kind="forward")  # span [2026-10-19, 2026-12-31]
    late = {
        **CARD,
        "window_id": "wx-2026-11",
        "holdout": {"start": "2026-11-01", "end": "2026-11-15"},
    }
    with pytest.raises(SpecRefused, match="overlaps a charged forward span"):
        _freeze(db, card=late)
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
    db.stale_reads = 1  # the first read misses the racing charge: candidate slot 1
    r = _freeze(db)
    assert r.slot == 2 and alphas == [hunt.alpha_i(1), hunt.alpha_i(2)]


def test_a_validate_counts_only_decisions_inside_the_holdout(calibrated) -> None:
    """ADR-032 B9: an oracle's 50 in-range clusters plus 50 out-of-range losers: only the
    holdout's 50 count (else the losers would sink it, or pad n)."""
    db = _Db()
    inside, t_in = _book(50, seed=3)
    outside, t_out = _book(50, seed=5, start_h=-24 * 30)  # 2026-09-15: before the holdout
    truth = {**t_in, **t_out}
    oracle = hunt.oracle_rule(t_in)

    def rule(rows):  # the oracle inside; a sure loser outside
        return [*oracle([r for r in rows if r.ticker in t_in]),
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
    assert any(
        "closed domain set" in p
        for p in hunt.freeze_problems(_spec(domain="rstrat"), CARD, _buy_yes)
    )
    for d in sorted(hunt.HUNT_DOMAINS):
        assert not any(
            "closed domain set" in p for p in hunt.freeze_problems(_spec(domain=d), CARD, _buy_yes)
        )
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
    problems = hunt.freeze_problems(_spec(provenance=plan_example), CARD, _buy_yes)
    assert any("not a {start, end} date range" in p for p in problems)
    for bad in ({"start": "2026-10-01"}, {"end": "2026-10-01"}, 7, None):
        assert hunt.freeze_problems(
            _spec(provenance={"inspired_by_data_seen": [bad]}), CARD, _buy_yes
        )
    ok = {"inspired_by_data_seen": [{"start": "2026-09-01", "end": "2026-09-30"}]}
    assert hunt.freeze_problems(_spec(provenance=ok), CARD, _buy_yes) == []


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
    spec3 = _spec(trade_rule={"size": 1, "slippage_c": 3})
    assert hunt.spec_buffer(spec3) == 3 and hunt.calibration_key(spec3).buffer == 3
    assert hunt.calibration_key(spec3).payoff_digest != hunt.calibration_key(_spec()).payoff_digest
    assert hunt.breakeven_p(50, 1, 3) > hunt.breakeven_p(50, 1)
    for bad in (0, -1, 1.5, "1"):
        assert any(
            "slippage_c" in p
            for p in hunt.freeze_problems(
                _spec(trade_rule={"size": 1, "slippage_c": bad}), CARD, _buy_yes
            )
        )


def test_the_look_applies_the_specs_slippage(calibrated, monkeypatch) -> None:
    seen: list[int] = []
    real = hunt.run_rule

    def spy(*a, **kw):
        seen.append(kw.get("buffer"))
        return real(*a, **kw)

    monkeypatch.setattr(hunt, "run_rule", spy)
    db = _Db()
    spec = _spec(trade_rule={"size": 1, "slippage_c": 2})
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
    assert _freeze(db, rule=buy2, spec=_spec(trade_rule={"size": 2})).slot == 1


def test_signal_rule_ref_must_name_the_loaded_rule(calibrated) -> None:
    spec = _spec(signal={"kind": "rule_ref", "rule_ref": "rules/wx.py:certain_cell"})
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
    db2 = _Db()
    _freeze(db2, kind="forward")
    fbar = json.loads(db2.hunt[0]["bar"])
    assert (fbar["alpha"], fbar["slot"], fbar["season"]) == (hunt.alpha_i(1), 1, "wx-2026")


def test_a_pass_binds_to_its_charge(calibrated) -> None:
    db = _Db()
    book, truth = _book(50, seed=3)
    rule = hunt.oracle_rule(truth)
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
