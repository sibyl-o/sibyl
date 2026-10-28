"""A crypto charge CONSUMES its cluster map's measured dependence (#2739's κ · DE_ub): the
50-cluster floor counts ``n / (κ · DE_ub)``, the live bound's SE is inflated by
``√(κ · DE_ub)``, and the (c) size and (d) power checks simulate that same inflated test at
the real n. Every other domain's inflation is exactly 1.0 and runs exactly the uninflated
test. The statistic digest moved, and every calibration key's text carries it, so EVERY cached
calibration entry misses once (index AND count path): every certified weather spec
re-certifies once, with byte-identical results (tau's #2744 review). The count path's CODE is
untouched."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pytest

from sibyl.research import hunt
from sibyl.research import hunt_clusters as hk
from sibyl.research.hunt import SpecRefused
from unit.research.test_hunt import (
    CARD,
    REG,
    RULE_REF,
    _book,
    _buy_yes,
    _Db,
    _freeze,
    _oracle,
    _set_clock,
    _spec,
    _train_heavy,
    _validate,
    no_sd_guard,
)


@pytest.fixture(autouse=True)
def _clock_and_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_clock(monkeypatch, REG)
    no_sd_guard(monkeypatch)


@pytest.fixture()
def calibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


# ── weather (and every non-crypto domain) is unchanged ─────────────────────────────────────

#: The count path's CODE is untouched (an inflated key runs the index path), so its digest is
#: the one it was. The statistic and design digests DO move (the simulations now run the
#: inflated live test), and every key's text carries the statistic digest, so EVERY cached
#: entry misses once, multinomial ones included (tau's probe: ran=5, cached=0, results
#: byte-identical); no verdict changes (I = 1 runs exactly the uninflated test, below).
COUNT_DIGEST = "cd75abdfccc35cb298706020d6c19734625115bbe27d51be45a388b5e68c9fc3"


def test_the_count_path_is_untouched_and_the_statistic_digest_covers_the_inflation() -> None:
    assert hunt.count_code_digest() == COUNT_DIGEST
    import inspect

    assert "_code_text(inflated_live_bound)" in inspect.getsource(hunt.statistic_code_digest)


def test_only_crypto_is_inflated() -> None:
    assert hunt.KAPPA_DOMAINS == frozenset({"crypto"})
    for domain in ("weather", "nfl", "equities"):
        assert hunt.floor_inflation(domain, {"cluster_partition": "garbage"}) == 1.0
        assert hunt.charge_inflation(domain, {}) == 1.0


# ── the live bound ────────────────────────────────────────────────────────────────────────


def _pairs(seed: int, g: int = 60, equal: bool = False) -> tuple[np.ndarray, ...]:
    rng = np.random.default_rng(seed)
    m = np.full(g, 3.0) if equal else rng.integers(1, 6, size=g).astype(np.float64)
    t = rng.normal(4.0, 30.0, size=g) * m
    return t, np.abs(t) + 50.0, m


@pytest.mark.parametrize("equal", [False, True], ids=["ratio", "equal_m"])
def test_the_inflated_bound_widens_the_se_by_root_inflation(equal: bool) -> None:
    """lb = R - c·SE in both of ratio_bootstrap_t_lb's branches, so the inflated bound is
    R - √I·(R - lb): pinned against R and the plain bound."""
    t, c, m = _pairs(5, equal=equal)
    lb = hunt.live_bound(hunt.BOOTSTRAP_TEST, t, c, m, 0.05)
    assert lb is not None
    r = float(t.sum() / m.sum())
    for inflation in (1.21, 1.8, 4.0):
        got = hunt.inflated_live_bound(hunt.BOOTSTRAP_TEST, t, c, m, 0.05, inflation)
        assert got == pytest.approx(r - math.sqrt(inflation) * (r - lb))
        assert got is not None and got < lb  # wider, never narrower
    assert hunt.inflated_live_bound(hunt.BOOTSTRAP_TEST, t, c, m, 0.05, 4.0) == pytest.approx(
        r - 2.0 * (r - lb)
    )


@pytest.mark.parametrize("test", [hunt.BOOTSTRAP_TEST, hunt.EXACT_TEST])
def test_at_inflation_one_it_is_the_live_bound_exactly(test: str) -> None:
    t, c, m = _pairs(6)
    assert hunt.inflated_live_bound(test, t, c, m, 0.05, 1.0) == hunt.live_bound(
        test, t, c, m, 0.05
    )


def test_an_inflated_exact_bound_refuses_and_none_stays_none() -> None:
    t, c, m = _pairs(7)
    with pytest.raises(SpecRefused, match="no SE to inflate"):
        hunt.inflated_live_bound(hunt.EXACT_TEST, t, c, m, 0.05, 1.5)
    one = (np.array([5.0]), np.array([10.0]), np.array([1.0]))
    assert hunt.inflated_live_bound(hunt.BOOTSTRAP_TEST, *one, 0.05, 1.5) is None


# ── the inflation's two sources ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("v", [None, True, "1.5", 0.99, -1.0])
def test_a_crypto_charge_without_a_recorded_inflation_refuses(v: Any) -> None:
    rec = {"name": "crypto_block", "variance_inflation": v}
    with pytest.raises(SpecRefused, match="records no variance_inflation"):
        hunt.charge_inflation("crypto", {"cluster_partition": rec})
    with pytest.raises(SpecRefused, match="records no variance_inflation"):
        hunt.charge_inflation("crypto", {})


def test_a_crypto_charge_judges_at_its_recorded_inflation() -> None:
    rec = {"name": "crypto_block", "variance_inflation": 1.84}
    assert hunt.charge_inflation("crypto", {"cluster_partition": rec}) == 1.84


def test_a_crypto_card_reads_its_certified_maps_inflation(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unit.research.test_hunt_cluster_charge import _certified_map

    p = _certified_map(tmp_path, monkeypatch, 4, kappa=1.5, de_ub=1.2)
    assert hunt.floor_inflation("crypto", {"cluster_partition": p.card()}) == pytest.approx(1.8)


def test_a_crypto_card_without_a_certified_map_refuses() -> None:
    with pytest.raises(SpecRefused, match="not certified"):  # the committed placeholder
        hunt.floor_inflation("crypto", {"cluster_partition": hk.load("crypto_block").card()})
    with pytest.raises(SpecRefused, match="cluster_partition"):
        hunt.floor_inflation("crypto", {})


# ── the floor ─────────────────────────────────────────────────────────────────────────────


def _effects(*ns: int) -> dict[str, Any]:
    return {"detectable_effect": [{"n_clusters": n, "decidable": True} for n in ns]}


def test_the_floor_counts_n_over_the_inflation() -> None:
    """At I = 1.8 the floor is n >= 90: 89 clusters are 49.4 effective, 90 are 50."""
    spec = _effects(60, 89, 90, 120)
    assert hunt.declared_ns(spec) == [60, 89, 90, 120]  # weather: n
    assert hunt.declared_ns(spec, 1.8) == [90, 120]
    with pytest.raises(SpecRefused, match=r"floor \(n / 1\.8, the variance inflation\)"):
        hunt.declared_ns(_effects(60, 89), 1.8)
    with pytest.raises(SpecRefused) as plain:
        hunt.declared_ns(_effects(40))
    assert "variance inflation" not in plain.value.reason  # weather's message is unchanged


def _as_crypto(monkeypatch: pytest.MonkeyPatch, inflation: float) -> None:
    """Drive the weather fixtures through the crypto paths: the shared harness code is the
    same; only the inflation source is crypto's."""
    monkeypatch.setattr(hunt, "KAPPA_DOMAINS", frozenset({"weather"}))
    monkeypatch.setattr(hunt, "floor_inflation", lambda domain, card: inflation)


def test_freeze_refuses_a_declared_n_below_the_effective_floor(
    calibrated: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as_crypto(monkeypatch, 1.5)  # the fixture's n = 50 is 33.3 effective clusters
    problems = hunt.freeze_problems(_spec(), CARD, lambda rows: [])
    assert any("floor (n / 1.5" in p for p in problems)
    db = _Db()
    with pytest.raises(SpecRefused):
        _freeze(db)
    assert [r for r in db.hunt if r["stage"] == "validate_charge"] == []


def test_freeze_sizes_n_only_from_declared_ns_at_the_effective_floor(
    calibrated: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """n = 50 is 43.5 effective clusters at I = 1.15 and n = 58 is 50.4: the spec passes the
    floor (one n clears it), and freeze calibrates and commits at 58, never at 50 (the
    fixture window has 60 unseen units)."""
    _as_crypto(monkeypatch, 1.15)
    effects = [{"n_clusters": 50, "decidable": True, "date_reached": "2026-11-30"},
               {"n_clusters": 58, "decidable": True, "date_reached": "2026-12-30"}]  # fmt: skip
    spec = _spec(detectable_effect=effects)
    keyed: list[int | None] = []
    real = hunt.calibration_key
    monkeypatch.setattr(hunt, "calibration_key",
                        lambda sp, n=None, **k: keyed.append(n) or real(sp, n, **k))  # fmt: skip
    db = _Db()
    r = _freeze(db, spec=spec)
    assert keyed == [58]
    (charge,) = [x for x in db.hunt if x["stage"] == "validate_charge"]
    assert r.kind == "validate" and charge is not None


def test_an_inflated_exact_test_is_refused_at_freeze(monkeypatch: pytest.MonkeyPatch) -> None:
    _as_crypto(monkeypatch, 1.0)
    spec = _spec(bar={**_spec()["bar"], "test": hunt.EXACT_TEST, "lb_gt_c": 0})
    problems = hunt.freeze_problems(spec, CARD, lambda rows: [])
    assert any("no SE to inflate" in p for p in problems)


# ── the look ──────────────────────────────────────────────────────────────────────────────


def _oracle_pass(db: _Db, monkeypatch: pytest.MonkeyPatch, inflation: float | None) -> Any:
    book, truth = _book(50, seed=3)
    rule = _oracle(truth)
    r = _freeze(db, rule=rule)
    if inflation is not None:
        calls: list[float] = []

        def charged(domain: str, charge: Any) -> float:
            db.log.append(f"inflation:{inflation}")
            calls.append(inflation)
            return inflation

        monkeypatch.setattr(hunt, "charge_inflation", charged)
    return _validate(db, r, holdout=(book, truth), rule=rule)


def test_the_look_reads_the_charged_inflation_before_any_outcome(
    calibrated: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _Db()
    v = _oracle_pass(db, monkeypatch, 1.0)
    assert db.log.index("inflation:1.0") < db.log.index("read")
    plain = _oracle_pass(_Db(), monkeypatch, None)
    assert (v.passed, v.lb, v.n_clusters) == (plain.passed, plain.lb, plain.n_clusters)


def test_the_look_judges_at_the_inflated_bound(
    calibrated: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The oracle PASS at I = 1 still passes at a modest I with a LOWER bound, and fails at
    an inflation that pushes R - √I·(R - lb) below the bar."""
    base = _oracle_pass(_Db(), monkeypatch, None)
    assert base.passed and base.lb is not None
    seen: list[tuple[float, float]] = []
    real = hunt.inflated_live_bound

    def spy(test: str, g: Any, c: Any, m: Any, a: float, inflation: float) -> Any:
        out = real(test, g, c, m, a, inflation)
        seen.append((inflation, float(g.sum() / m.sum())))
        return out

    monkeypatch.setattr(hunt, "inflated_live_bound", spy)
    mild = _oracle_pass(_Db(), monkeypatch, 1.21)
    ((_, r),) = seen
    assert mild.passed and mild.lb == pytest.approx(r - 1.1 * (r - base.lb))
    assert mild.lb < base.lb
    huge = 1 + (r / (r - base.lb)) ** 2 * 4  # √I·(R - lb) = 2R: the bound is -R < 0
    assert not _oracle_pass(_Db(), monkeypatch, huge).passed


def test_a_crypto_look_without_a_recorded_inflation_refuses_before_any_read(
    calibrated: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _Db()
    book, truth = _book(50, seed=3)
    rule = _oracle(truth)
    r = _freeze(db, rule=rule)
    monkeypatch.setattr(hunt, "KAPPA_DOMAINS", frozenset({"weather"}))  # the nws charge has none
    with pytest.raises(SpecRefused, match="records no variance_inflation"):
        _validate(db, r, holdout=(book, truth), rule=rule)
    assert "read" not in db.log


# ── the power and size checks simulate the inflated test (tau's #2744 MAJOR) ──────────────

PROBE = {"test": hunt.BOOTSTRAP_TEST, "n": 250, "price": 50, "size": 1, "rho": 0.0,
         "alpha": 0.25, "reps": 150, "seed": 1}  # fmt: skip


def test_the_same_n_passes_power_at_i1_and_fails_at_i24() -> None:
    """tau's probe, at a test-sized alpha: the 5c target at n = 250 is recovered 0.847 of the
    time by the uninflated test and 0.733 by the I = 2.4 one (floor 0.80). (At alpha 0.05,
    400 reps: n = 600 gives 0.802 / 0.605 / 0.500 at I = 1 / 1.65 / 2.4.)"""
    one = hunt.power_check(**PROBE, trades_per_cluster=1, target_c=5.0)
    infl = hunt.power_check(**PROBE, trades_per_cluster=1, target_c=5.0, inflation=2.4)
    assert one.ok and not infl.ok and infl.rate < one.rate
    sized_one = hunt.sized_power_check(**PROBE, cluster_sizes=((1, 1),), target_c=5.0)
    sized_infl = hunt.sized_power_check(**PROBE, cluster_sizes=((1, 1),), target_c=5.0,
                                        inflation=2.4)  # fmt: skip
    assert sized_one.ok and not sized_infl.ok


def test_at_inflation_one_every_check_is_the_uninflated_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I = 1 routes through inflated_live_bound, which IS live_bound there: the rate equals
    a run whose wrapper is replaced by the plain live test."""
    one = hunt.power_check(**PROBE, trades_per_cluster=1, target_c=5.0)
    size = hunt.size_check(**{**PROBE, "reps": 100}, trades_per_cluster=1)
    monkeypatch.setattr(hunt, "inflated_live_bound",
                        lambda t, g, c, m, a, i: hunt.live_bound(t, g, c, m, a))  # fmt: skip
    assert hunt.power_check(**PROBE, trades_per_cluster=1, target_c=5.0) == one
    assert hunt.size_check(**{**PROBE, "reps": 100}, trades_per_cluster=1) == size


def test_an_inflated_size_check_rejects_less_often_on_both_designs() -> None:
    """The (c) size check runs the inflated test too: on the same boundary nulls it rejects
    0.143 of the time at I = 2.4 against 0.27 at I = 1 (alpha 0.25, n = 250, 300 reps)."""
    kw = {**PROBE, "reps": 300}
    one = hunt.size_check(**kw, trades_per_cluster=1)
    assert hunt.size_check(**kw, trades_per_cluster=1, inflation=2.4).rate < one.rate
    sized = hunt.sized_size_check(**kw, cluster_sizes=((1, 1),))
    assert hunt.sized_size_check(**kw, cluster_sizes=((1, 1),), inflation=2.4).rate < sized.rate


# ── the key ───────────────────────────────────────────────────────────────────────────────


def test_the_inflation_is_its_own_key_and_absent_at_one() -> None:
    one = hunt.calibration_key(_spec(), 60, cluster_sizes=((1, 60),))
    infl = hunt.calibration_key(_spec(), 60, cluster_sizes=((1, 60),), inflation=2.4)
    assert "inflation" not in one.text() and one.inflation == 1.0  # weather's text, as was
    assert '"inflation":2.4' in infl.text().replace(" ", "") and infl.text() != one.text()
    # an inflated key runs the index path: it runs the live test itself, inflated
    fixed = hunt.calibration_key(_spec(), 60)
    assert fixed.size_method == hunt.SIZE_METHOD_MULTINOMIAL  # tpc 1: the count path at I = 1
    assert dataclasses_replace(fixed, inflation=2.4).size_method == hunt.SIZE_METHOD_INDEX


def dataclasses_replace(key: Any, **kw: Any) -> Any:
    import dataclasses

    return dataclasses.replace(key, **kw)


def test_calibrate_runs_each_check_at_the_keys_inflation(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, Any]] = []
    ok = hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)

    def power(**k: Any) -> Any:
        seen.append(("power", k.get("inflation")))
        return ok

    def size(**k: Any) -> Any:
        seen.append(("size", k.get("inflation")))
        return ok

    monkeypatch.setattr(hunt, "sized_power_check", power)
    monkeypatch.setattr(hunt, "sized_size_check", size)
    key = hunt.calibration_key(_spec(), 60, cluster_sizes=((1, 60),), inflation=1.8)
    hunt.calibrate(key, alpha=0.05, target_c=5.0, cache=None)
    assert seen and all(i == 1.8 for _, i in seen)
    assert {k for k, _ in seen} == {"power", "size"}


def test_freeze_calibrates_the_real_n_at_the_inflation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _as_crypto(monkeypatch, 1.15)
    keys: list[Any] = []
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda key, **kw: keys.append(key) or ok)
    effects = [{"n_clusters": 58, "decidable": True, "date_reached": "2026-12-30"}]
    _freeze(_Db(), spec=_spec(detectable_effect=effects))
    assert [(k.n, k.inflation) for k in keys] == [(58, 1.15)]  # the charged n, the inflated test


def test_preflight_calibrates_at_the_inflation(monkeypatch: pytest.MonkeyPatch) -> None:
    """tau's MINOR (1): dropping preflight's inflation= used to survive every test."""
    _as_crypto(monkeypatch, 1.15)
    keys: list[Any] = []
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda key, **kw: keys.append(key) or ok)
    tr, yes = _train_heavy()
    effects = [{"n_clusters": 58, "decidable": True, "date_reached": "2026-12-30"}]
    hunt.preflight(_spec(detectable_effect=effects), CARD, _buy_yes, train=tr,
                   train_outcomes=yes, cache=None, rule_ref=RULE_REF)  # fmt: skip
    assert [(k.n, k.inflation) for k in keys] == [(58, 1.15)]


# ── placement, not presence (tau's MINOR (2)) ─────────────────────────────────────────────


def _calls(fn: Any) -> set[str]:
    import ast
    import inspect
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            out.add(f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", ""))
    return out


@pytest.mark.parametrize(
    ("fn", "must", "never"),
    [
        ("_judge_once", {"inflated_live_bound", "charge_inflation"}, {"live_bound"}),
        ("_simulated_rate", {"inflated_live_bound"}, {"live_bound"}),
        ("_sized_rate", {"inflated_live_bound"}, {"live_bound"}),
        ("inflated_live_bound", {"live_bound", "inflated_se"}, set()),
        ("freeze_problems", {"effective_clusters", "floor_inflation"}, set()),
        ("declared_ns", {"effective_clusters"}, set()),
        ("_size_n", {"declared_ns", "calibration_key"}, set()),
    ],
)
def test_each_site_calls_the_inflated_path(fn: str, must: set[str], never: set[str]) -> None:
    calls = _calls(getattr(hunt, fn))
    assert must <= calls, (fn, must - calls)
    assert not (never & calls), (fn, never & calls)
