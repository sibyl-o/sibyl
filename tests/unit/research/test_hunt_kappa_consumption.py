"""A crypto charge CONSUMES its cluster map's measured dependence (#2739's κ · DE_ub): the
50-cluster floor counts ``n / (κ · DE_ub)`` and the live bound's SE is inflated by
``√(κ · DE_ub)``. Every other domain's inflation is exactly 1.0, and its paths are the ones
they were: the hashed statistic code is untouched (its digests are pinned below)."""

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
    _book,
    _Db,
    _freeze,
    _oracle,
    _set_clock,
    _spec,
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

#: The calibration cache's code digests at #2739's head 225ee085b, before consumption: the
#: consumption wraps the live test and never edits a hashed function, so every weather
#: calibration key and cached check is the one it was.
DIGESTS = {
    "statistic_code_digest": "36a475650b0dbf06172b971a50a2e848e7c41036e4e3f51d3e90fef122d9d112",
    "count_code_digest": "cd75abdfccc35cb298706020d6c19734625115bbe27d51be45a388b5e68c9fc3",
    "design_code_digest": "2b219a7a2872fa0ef55445c36c8f45ba2a77eee751de13cdd35523e87ac34caa",
}


@pytest.mark.parametrize("name", sorted(DIGESTS))
def test_the_hashed_statistic_code_is_untouched(name: str) -> None:
    assert getattr(hunt, name)() == DIGESTS[name]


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
