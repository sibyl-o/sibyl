"""The (c) size checks' count path (PLAN §20, tau 2026-10-22): the live test's full-B
bootstrap by multinomial counts, its stated near-tie bound, the conservative near-tie rule,
the small-K guard, per-rep seeds, and cache-key compatibility with the index path."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from sibyl.research import hunt
from unit.research.test_hunt_cache_key_docblind import PINNED

U = 2.0**-53
A1 = hunt.alpha_i(1)
FIXTURE = Path(__file__).parent / "fixtures" / "hunt_cal_keys_60bace19e.json"


def _gamma(j: int) -> float:
    return j * U / (1 - j * U)


def _dataset(seed: int, *, n: int, tpc: int, price: int = 50, rho: float = 0.7):
    rng = np.random.default_rng(seed)
    return hunt.simulate_cluster_gains(
        rng, n_clusters=n, trades_per_cluster=tpc, price=price, size=1,
        p_win=hunt.breakeven_p(price, 1), rho=rho,
    )  # fmt: skip


def _counts_of(gs: np.ndarray, idx: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The index matrix's class counts over the sorted distinct gains (idx -> counts)."""
    values = np.unique(gs)
    cls = np.searchsorted(values, gs)[idx]
    return values, np.stack([(cls == k).sum(axis=1) for k in range(values.shape[0])], axis=1)


# ── what stays as it was ───────────────────────────────────────────────────────


def test_the_statistic_digest_is_the_bases() -> None:
    """The live statistic, its nulls and its index-path checks are untouched: the digest
    is the pinned one. (The fixture's ``statistic_code_digest`` is 60bace19e's RAW-source
    value; the digest has been docstring-blind since #2713, re-pinned once there.)"""
    assert hunt.statistic_code_digest() == PINNED["statistic"]


class _Spy(hunt.CalibrationCache):
    def __init__(self) -> None:
        self.keys: list[str] = []

    def get(self, key: str) -> dict[str, Any] | None:
        self.keys.append(key)
        return None

    def put(self, key: str, value: Any) -> None:
        pass


def _stub_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    def size(*, method, alpha, price, smoke=False, **kw):
        return hunt.SimCheck("size_smoke" if smoke else "size", alpha, 1, 1, 0.0, 1.0, 1, True,
                             price, method)  # fmt: skip

    def power(*, alpha, price, **kw):
        return hunt.SimCheck("power", alpha, 1, 1, 1.0, 0.8, 1, True, price)

    # the dispatcher, never a function either digest reads (the keys stay the real ones)
    monkeypatch.setattr(hunt, "size_certificate", size)
    monkeypatch.setattr(hunt, "power_check", power)


def _key(test: str, tpc: int) -> hunt.CalibrationKey:
    return hunt.CalibrationKey(
        statistic_digest="d" * 64, test=test, n=563, price_band=(50, 88), rho=0.7, size=1,
        trades_per_cluster=tpc, cluster="series×target_date", payoff_digest="p" * 64, buffer=1,
    )  # fmt: skip


def test_an_index_method_cache_key_is_the_text_origin_wrote(monkeypatch) -> None:
    """Every key calibrate asks the cache for, for an index-method check (the exact bound;
    the bootstrap-t past the K guard), is byte-for-byte the key origin's code built, so an
    existing full-B entry still hits."""
    _stub_checks(monkeypatch)
    base = json.loads(FIXTURE.read_text())["keys"]
    for name, want in base.items():
        test, tpc = name.split("/")
        key = _key(test, int(tpc))
        assert key.size_method == hunt.SIZE_METHOD_INDEX, name
        spy = _Spy()
        checks = hunt.calibrate(key, alpha=A1, target_c=2.5, cache=spy)
        assert spy.keys == want, name
        assert [c.method for c in checks] == [hunt.SIZE_METHOD_INDEX] * 5


def test_a_multinomial_key_adds_its_method_and_count_digest_only(monkeypatch) -> None:
    """The count path's size keys are the index text plus ``|method=full_b_multinomial|
    count=<count_code_digest>`` before the price; its power key is the index text."""
    _stub_checks(monkeypatch)
    spy = _Spy()
    key = _key("bootstrap_t", 3)
    assert key.size_method == hunt.SIZE_METHOD_MULTINOMIAL
    hunt.calibrate(key, alpha=A1, target_c=2.5, cache=spy)
    tag = f"|method=full_b_multinomial|count={hunt.count_code_digest()}"
    text = f"{key.text()}|reps=None"
    assert spy.keys == [
        f"{text}|size@0.05|B=200000{tag}|p=69",
        f"{text}|size@{A1!r}|B=328987{tag}|p=50",
        f"{text}|size@{A1!r}|B=328987{tag}|p=69",
        f"{text}|size@{A1!r}|B=328987{tag}|p=88",
        f"{text}|power@{A1!r}|B=328987|t=2.5|r=500|p=69",
    ]
    assert "size_method" not in key.__dict__  # derived, never part of the key text


def test_the_count_digest_moves_with_the_count_code(monkeypatch) -> None:
    base = hunt.count_code_digest()
    for name in ("count_bound_lb", "is_near_tie", "counts_rejects", "_count_rep", "near_tie_k"):
        with monkeypatch.context() as m:
            m.setattr(hunt, name, _dataset)
            assert hunt.count_code_digest() != base, name
    with monkeypatch.context() as m:
        m.setattr(hunt, "COUNT_K_MAX", 17)
        assert hunt.count_code_digest() != base
    assert hunt.count_code_digest() == base
    assert hunt.statistic_code_digest() == PINNED["statistic"]


# ── routing and the small-K guard ──────────────────────────────────────────────


def test_the_count_path_routes_the_bootstrap_t_at_small_k_only() -> None:
    """K = tpc + 1; the guard is K <= 16, pinned from both sides. The exact bound (no
    bootstrap) and an unknown test always run the index path."""
    assert hunt.COUNT_K_MAX == 16 and hunt.count_k(3) == 4
    assert hunt.size_method("bootstrap_t", 15) == hunt.SIZE_METHOD_MULTINOMIAL  # K = 16
    assert hunt.size_method("bootstrap_t", 16) == hunt.SIZE_METHOD_INDEX  # K = 17
    assert hunt.size_method("bootstrap_t", 1) == hunt.SIZE_METHOD_MULTINOMIAL
    for tpc in (1, 3, 15):
        assert hunt.size_method("exact_binomial_failure_bound", tpc) == hunt.SIZE_METHOD_INDEX
        assert hunt.size_method("other", tpc) == hunt.SIZE_METHOD_INDEX
    assert hunt.SIZE_METHOD_MULTINOMIAL == "full_b_multinomial"
    assert hunt.SIZE_METHOD_INDEX == "full_b_index"


def test_size_certificate_dispatches_by_method(monkeypatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(hunt, "size_check", lambda **kw: seen.append("index"))
    monkeypatch.setattr(hunt, "multinomial_size_check", lambda **kw: seen.append("counts"))
    hunt.size_certificate(method=hunt.SIZE_METHOD_INDEX)
    hunt.size_certificate(method=hunt.SIZE_METHOD_MULTINOMIAL)
    assert seen == ["index", "counts"]
    with pytest.raises(ValueError, match="unknown size method"):
        hunt.size_certificate(method="gpw_warp")


def test_the_count_path_refuses_what_it_cannot_certify() -> None:
    common: dict[str, Any] = {"n": 50, "price": 50, "size": 1, "rho": 0.0, "alpha": 0.05, "reps": 1}
    with pytest.raises(ValueError, match="does not certify"):
        hunt.multinomial_size_check(test="exact_binomial_failure_bound", trades_per_cluster=1,
                                    **common)  # fmt: skip
    with pytest.raises(ValueError, match="does not certify"):
        hunt.multinomial_size_check(test="bootstrap_t", trades_per_cluster=16, **common)


def test_a_dataset_past_its_k_or_with_unequal_contracts_fails_closed(monkeypatch) -> None:
    p: dict[str, Any] = {"seed": 0, "n": 50, "trades_per_cluster": 1, "price": 50, "size": 1, "p_win": 0.5,
         "rho": 0.0, "buffer": 1, "b": 100, "alpha": 0.05}  # fmt: skip
    three = np.array([1.0, 2.0, 3.0] * 16 + [1.0, 2.0])
    monkeypatch.setattr(hunt, "simulate_cluster_gains",
                        lambda rng, **kw: (three, three, np.full(50, 1.0)))  # fmt: skip
    with pytest.raises(ValueError, match="exceed K"):
        hunt._count_rep(0, p)
    two = np.array([1.0, 2.0] * 25)
    m = np.array([1.0, 2.0] * 25)
    monkeypatch.setattr(hunt, "simulate_cluster_gains", lambda rng, **kw: (two, two, m))
    with pytest.raises(ValueError, match="equal contracts"):
        hunt._count_rep(0, p)
    monkeypatch.setattr(hunt, "simulate_cluster_gains",
                        lambda rng, **kw: (np.full(50, 5.0), two, np.full(50, 1.0)))  # fmt: skip
    assert hunt._count_rep(0, p)[:2] == (False, False)  # K = 1: zero SE, the live bound is None


def test_count_sums_refuse_fractional_gains_and_a_sum_past_2_53() -> None:
    with pytest.raises(ValueError, match="whole-cent"):
        hunt.count_sums(np.array([0.5, 1.0]), np.array([[1, 1]]))
    big = np.array([-(2.0**52), 2.0**52])
    with pytest.raises(ValueError, match="2\\^53"):
        hunt.count_bound_lb(big, np.array([[1, 1]]), big, 1.0, 0.05)


# ── the bound: stated, derived, pinned ─────────────────────────────────────────


def test_near_tie_k_is_the_stated_formula_and_covers_the_derivation() -> None:
    """k = ceil((n - 1 + K) / 2) + 32, and k u is at least the derived first-order bound
    eps_S / 2 + 19 u (eps_S = (gamma_{n-1} + gamma_K) / (1 - gamma_K)) with room to spare."""
    assert hunt.NEAR_TIE_SLACK_ULPS == 32
    assert hunt.near_tie_k(563, 4) == 315  # the G1/G2 shape: n = 563, tpc 3
    assert hunt.near_tie_k(60, 3) == 63 and hunt.near_tie_k(60, 4) == 64
    assert hunt.near_tie_k(50, 2) == 58  # ceil(51 / 2) + 32
    for n in (2, 50, 51, 563, 10_000, 999_999):
        for k in (2, 3, 4, 16):
            eps_s = (_gamma(n - 1) + _gamma(k)) / (1 - _gamma(k))
            first_order = eps_s / 2 + 19 * U
            assert hunt.near_tie_k(n, k) * U >= first_order + 12 * U, (n, k)


def test_the_near_tie_comparators_are_inclusive_and_two_sided() -> None:
    b = 3e-13
    assert hunt.is_near_tie(b, b) and hunt.is_near_tie(-b, b) and hunt.is_near_tie(0.0, b)
    assert not hunt.is_near_tie(math.nextafter(b, 1.0), b)
    assert not hunt.is_near_tie(-math.nextafter(b, 1.0), b)
    tol = hunt._wpg.ZERO_SE_TOL
    gap = 0.5  # se = 2 tol sits exactly on the edge: |2 tol - tol| == 0.5 * 2 tol, in floats
    assert hunt.se_near_tol(np.array([1.0, tol]), gap)
    assert hunt.se_near_tol(np.array([2 * tol]), gap)  # inclusive
    assert not hunt.se_near_tol(np.array([2 * tol * (1 + 1e-9)]), gap)
    assert hunt.se_near_tol(np.array([tol * (1 + 1e-9) / 1.5]), gap)  # below tol, inside
    assert not hunt.se_near_tol(np.array([tol / 2.5]), gap)  # below tol, outside
    assert not hunt.se_near_tol(np.array([0.0, 1.0]), gap)  # an exact zero is the same both sides


@pytest.mark.parametrize(("n", "rows", "alpha"), [(60, None, A1), (563, 20_000, 0.05)])
def test_counts_reproduce_the_live_test_on_the_live_index_matrix(n, rows, alpha) -> None:
    """THE IDENTITY. On the live index matrix (LIVE_SEED; at n = 60 the full live B at
    alpha_1, at n = 563 its first 20,000 rows, a prefix of the same stream): the class
    counts sum to n, the integer sums S and Q are exact, mean* is bit-equal, and the count
    LB is within the stated bound of the live LB (``hunt.live_bound`` itself at n = 60)."""
    b = hunt.live_b(alpha) if rows is None else rows
    idx = np.random.default_rng(hunt.LIVE_SEED).integers(0, n, size=(b, n))
    if rows is not None:  # the prefix of the live stream (any B draws its rows in order)
        head = np.random.default_rng(hunt.LIVE_SEED).integers(0, n, size=(b + 7, n))[:b]
        assert np.array_equal(head, idx)
    worst = 0.0
    for seed, tpc in ((1, 2), (2, 3), (3, 3)):
        g, c, m = _dataset(seed, n=n, tpc=tpc)
        gs = np.sort(g)
        values, counts = _counts_of(gs, idx)
        assert values.shape[0] <= hunt.count_k(tpc)
        assert (counts.sum(axis=1) == n).all()
        sample = gs[idx]
        s, q = hunt.count_sums(values, counts)
        assert np.array_equal(s, sample.astype(np.int64).sum(axis=1))
        assert np.array_equal(q, (sample.astype(np.int64) ** 2).sum(axis=1))
        assert np.array_equal(s.astype(np.float64) / n, sample.mean(axis=1))  # bit-equal
        if rows is None:
            live = hunt.live_bound(hunt.BOOTSTRAP_TEST, g, c, m, alpha)
        else:
            own = hunt._wpg.own_bootstrap_t_lb(gs, idx, alpha)
            live = None if own is None else own / float(m[0])
        out = hunt.count_bound_lb(values, counts, g, float(m[0]), alpha)
        assert live is not None and out is not None
        lb, bound, near = out
        assert 0.0 < bound and abs(lb - live) <= bound, (seed, lb, live, bound)
        # the bound IS k ulps of a scale covering both |mean| and crit * se (from the LB)
        k = hunt.near_tie_k(n, values.shape[0])
        mean_c = float(gs.mean()) / float(m[0])
        assert bound >= k * float(np.spacing(abs(mean_c)))
        assert bound >= k * float(np.spacing(abs(mean_c - lb)))  # = crit * se / m
        assert not near and (lb > 0) == (live > 0)
        worst = max(worst, abs(lb - live) / bound)
    assert worst < 0.5  # the bound is not tight by accident: the gaps sit far inside it


def test_count_bound_lb_is_none_exactly_where_the_live_bound_is() -> None:
    flat = np.full(50, -51.0)
    assert hunt.count_bound_lb(np.array([-51.0]), np.full((3, 1), 50), flat, 1.0, 0.05) is None
    assert hunt.live_bound(hunt.BOOTSTRAP_TEST, flat, flat, np.ones(50), 0.05) is None
    one = np.array([3.0])
    assert hunt.count_bound_lb(one, np.ones((2, 1), dtype=np.int64), one, 1.0, 0.05) is None


# ── the near-tie rule: conservative per check ──────────────────────────────────


def test_a_near_tie_is_a_rejection_in_both_size_checks_and_nowhere_else() -> None:
    """The certificate and the smoke both pass only at a LOW rate, so a near-tie counts as
    a rejection in each (the rate can only rise); no other kind runs on counts."""
    assert hunt.NEAR_TIE_REJECTS == frozenset({"size", "size_smoke"})
    for kind in ("size", "size_smoke"):
        assert hunt.counts_rejects(kind, passed=False, near_tie=True)
        assert hunt.counts_rejects(kind, passed=True, near_tie=True)
        assert hunt.counts_rejects(kind, passed=True, near_tie=False)
        assert not hunt.counts_rejects(kind, passed=False, near_tie=False)
    with pytest.raises(ValueError, match="no near-tie direction"):
        hunt.counts_rejects("power", passed=False, near_tie=True)


_COMMON: dict[str, Any] = {"test": "bootstrap_t", "n": 50, "price": 50, "size": 1, "rho": 0.0,
           "trades_per_cluster": 1, "alpha": 0.05}  # fmt: skip


@pytest.mark.parametrize("smoke", [False, True])
def test_near_ties_raise_the_rate_and_are_recorded(monkeypatch, smoke) -> None:
    """End to end: a near-tie with a NEGATIVE count LB still counts as a rejection, and the
    check records how many there were."""
    monkeypatch.setattr(hunt, "VALIDATE_B_NUMERATOR", 100)
    monkeypatch.setattr(hunt, "count_bound_lb", lambda *a: (-1e-300, 1e-12, True))
    c = hunt.multinomial_size_check(**_COMMON, reps=30, smoke=smoke)
    assert c.rate == 1.0 and c.near_ties == 30 and not c.ok
    assert (
        c.kind == ("size_smoke" if smoke else "size") and c.method == hunt.SIZE_METHOD_MULTINOMIAL
    )
    monkeypatch.setattr(hunt, "count_bound_lb", lambda *a: (-1e-300, 1e-12, False))
    c = hunt.multinomial_size_check(**_COMMON, reps=30, smoke=smoke)
    assert c.rate == 0.0 and c.near_ties == 0 and c.ok


def test_the_count_path_check_holds_and_bites(monkeypatch) -> None:
    """The live test's size on boundary nulls passes on counts; a statistic that ignores its
    alpha (crit 0: the bound is the mean) is refused."""
    monkeypatch.setattr(hunt, "VALIDATE_B_NUMERATOR", 1_000)
    seen: list[int] = []
    real = hunt.count_bound_lb

    def spy(values, counts, *a):
        seen.append(int(counts.shape[0]))
        return real(values, counts, *a)

    monkeypatch.setattr(hunt, "count_bound_lb", spy)
    c = hunt.multinomial_size_check(**_COMMON, reps=300)
    assert c.rate < 0.1 and c.near_ties == 0  # ~alpha (300 reps: MC SE 0.013)
    assert c.b == hunt.live_b(0.05) == 20_000 and c.reps == 300
    assert set(seen) == {20_000}  # every rep draws the live B
    seen.clear()
    at_a1 = hunt.multinomial_size_check(**{**_COMMON, "alpha": A1}, reps=3)
    assert at_a1.b == hunt.live_b(A1) and set(seen) == {hunt.live_b(A1)}  # B at ITS alpha
    assert c.limit == hunt.size_limit(0.05)
    monkeypatch.setattr(hunt._wpg, "_quantile", lambda values, q: 0.0)
    bad = hunt.multinomial_size_check(**_COMMON, reps=300)
    assert not bad.ok and bad.rate > 0.3


# ── per-rep seeds: any chunking or worker count gives the same check ───────────


def test_a_reps_stream_is_its_spawned_child() -> None:
    kids = np.random.SeedSequence(7).spawn(5)
    for r in (0, 3, 4):
        mine = np.random.SeedSequence(7, spawn_key=(r,))
        assert np.array_equal(mine.generate_state(8), kids[r].generate_state(8))


def _rate_args() -> dict[str, Any]:
    return {"kind": "size", "reps": 40, "n": 60, "price": 50, "size": 1, "rho": 0.7,
            "trades_per_cluster": 3, "alpha": 0.05, "b": 5_000,
            "p_win": hunt.breakeven_p(50, 1), "seed": 0, "buffer": 1}  # fmt: skip


def test_the_result_does_not_depend_on_the_chunking(monkeypatch) -> None:
    whole = hunt._count_rate(**_rate_args())
    monkeypatch.setattr(hunt, "COUNT_CHUNK", 7)
    assert hunt._count_rate(**_rate_args()) == whole
    one = hunt._count_rep(13, {k: v for k, v in _rate_args().items() if k not in ("kind", "reps")})
    assert one == hunt._count_chunk((13, 14, {**_rate_args()}))[0]


def test_one_and_four_workers_are_bit_identical(monkeypatch) -> None:
    """The real spawn pool: 4 workers give the same (rate, distinct, near_ties) as one."""
    monkeypatch.setattr(hunt, "COUNT_CHUNK", 8)  # 5 tasks, so the pool really splits them
    events: list[dict[str, Any]] = []
    single = hunt._count_rate(**_rate_args())
    with hunt.certificate_runtime(workers=4, progress=events.append) as rt:
        assert rt.workers == 4
        pooled = hunt._count_rate(**_rate_args())
    assert pooled == single
    reps = [e for e in events if e["event"] == "reps"]
    assert [e["done"] for e in reps] == [8, 16, 24, 32, 40] and reps[-1]["total"] == 40
    assert hunt._RUNTIME.workers == 1 and hunt._RUNTIME.progress is None  # restored


def test_the_runtime_refuses_zero_workers_and_restores_on_error() -> None:
    with pytest.raises(ValueError, match="workers"), hunt.certificate_runtime(workers=0):
        pass
    with pytest.raises(RuntimeError), hunt.certificate_runtime(workers=3):
        raise RuntimeError
    assert hunt._RUNTIME.workers == 1


# ── calibrate: the count path's checks in the cache and the events ─────────────


def test_calibrate_records_method_and_near_ties_in_the_cache(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(hunt, "VALIDATE_B_NUMERATOR", 500)
    cache = hunt.CalibrationCache(tmp_path / "cal.json")
    key = hunt.CalibrationKey(statistic_digest="d" * 64, test="bootstrap_t", n=50,
                              price_band=(40, 60), rho=0.7, size=1, trades_per_cluster=2)  # fmt: skip
    events: list[dict[str, Any]] = []
    with hunt.certificate_runtime(progress=events.append):
        checks = hunt.calibrate(key, alpha=A1, target_c=5.0, cache=cache, reps_override=20,
                                power_reps=10)  # fmt: skip
    entries = json.loads(cache.path.read_text())
    size_entries = [e for e in entries.values() if e["kind"] != "power"]
    assert len(size_entries) == 4
    assert all(e["method"] == "full_b_multinomial" and e["near_ties"] == 0 for e in size_entries)
    power = next(e for e in entries.values() if e["kind"] == "power")
    assert power["method"] == "full_b_index" and power["near_ties"] == 0
    assert [c.method for c in checks][-1] == hunt.SIZE_METHOD_INDEX
    starts = [e for e in events if e["event"] == "check_start"]
    assert [e["kind"] for e in starts] == ["size_smoke", "size", "size", "size", "power"]
    assert sum(e["event"] == "check_done" for e in events) == 5
    events.clear()
    with hunt.certificate_runtime(progress=events.append):
        again = hunt.calibrate(key, alpha=A1, target_c=5.0, cache=cache, reps_override=20,
                               power_reps=10)  # fmt: skip
    assert again == checks and {e["event"] for e in events} == {"check_cached"}


def test_an_entry_from_before_the_count_path_reads_as_index() -> None:
    old: dict[str, Any] = {"kind": "size", "alpha": A1, "b": hunt.live_b(A1), "reps": hunt.size_reps(A1),
           "rate": 0.0, "limit": hunt.size_limit(A1), "distinct": 1, "ok": True, "price": 50}  # fmt: skip
    kw: dict[str, Any] = {"kind": "size", "alpha": A1, "price": 50, "reps_min": hunt.size_reps(A1)}
    hit = hunt._checked_hit(old, **kw)
    assert hit is not None and hit.method == hunt.SIZE_METHOD_INDEX and hit.near_ties == 0
    assert hunt._checked_hit(old, **kw, method=hunt.SIZE_METHOD_MULTINOMIAL) is None
    assert hunt._checked_hit({**old, "near_ties": 1}, **kw) is None  # index never has one
    counted = {**old, "method": hunt.SIZE_METHOD_MULTINOMIAL, "near_ties": 3}
    assert hunt._checked_hit(counted, **kw, method=hunt.SIZE_METHOD_MULTINOMIAL) is not None
    assert hunt._checked_hit({**counted, "near_ties": True}, **kw,
                             method=hunt.SIZE_METHOD_MULTINOMIAL) is None  # fmt: skip


# ── the pieces a sampled check cannot see ──────────────────────────────────────

_SYM = np.array([-1.0, 1.0] * 25)  # mean exactly 0, a symmetric bootstrap distribution


def test_a_negative_quantile_is_floored_at_zero_and_matches_the_live_test() -> None:
    """At alpha > 1/2 the quantile is negative: crit = 0 and LB is the mean, exactly as the
    live bound (which floors c at 0)."""
    idx = np.random.default_rng(hunt.LIVE_SEED).integers(0, 50, size=(hunt.live_b(0.6), 50))
    g = np.array([-3.0, 5.0] * 25)
    values, counts = _counts_of(np.sort(g), idx)
    out = hunt.count_bound_lb(values, counts, g, 1.0, 0.6)
    assert out is not None and out[0] == float(g.mean()) == 1.0
    assert hunt.live_bound(hunt.BOOTSTRAP_TEST, g, g, np.ones(50), 0.6) == 1.0


def test_an_lb_of_exactly_zero_is_not_a_pass_but_is_a_near_tie(monkeypatch) -> None:
    """The live rule is LB > 0 (strict): LB = 0 (mean 0, crit 0) does not pass, and as a
    near-tie it counts as a rejection only through counts_rejects."""
    monkeypatch.setattr(hunt, "simulate_cluster_gains",
                        lambda rng, **kw: (_SYM, _SYM, np.ones(50)))  # fmt: skip
    p: dict[str, Any] = {"seed": 0, "n": 50, "trades_per_cluster": 1, "price": 50, "size": 1,
                         "p_win": 0.5, "rho": 0.0, "buffer": 1, "b": 2_000, "alpha": 0.6}  # fmt: skip
    passed, near, _ = hunt._count_rep(0, p)
    assert passed is False and near is True


def test_an_se_near_the_zero_tolerance_flags_a_near_tie(monkeypatch) -> None:
    g = np.array([-3.0, 5.0] * 25)
    idx = np.random.default_rng(1).integers(0, 50, size=(500, 50))
    values, counts = _counts_of(np.sort(g), idx)
    out = hunt.count_bound_lb(values, counts, g, 1.0, 0.05)
    assert out is not None and out[2] is False
    gaps: list[float] = []

    def flag(se: np.ndarray, gap: float) -> bool:
        gaps.append(gap)
        return True

    monkeypatch.setattr(hunt, "se_near_tol", flag)
    out = hunt.count_bound_lb(values, counts, g, 1.0, 0.05)
    assert out is not None and out[2] is True and abs(out[0]) > out[1]  # only the SE flagged it
    assert gaps == [hunt.near_tie_k(50, 2) * 2.0**-53]


def test_each_rep_draws_from_its_own_spawned_stream(monkeypatch) -> None:
    states: list[Any] = []

    def spy(rng, **kw):
        states.append(rng.bit_generator.state)
        return _SYM, _SYM, np.ones(50)

    monkeypatch.setattr(hunt, "simulate_cluster_gains", spy)
    p: dict[str, Any] = {"seed": 11, "n": 50, "trades_per_cluster": 1, "price": 50, "size": 1,
                         "p_win": 0.5, "rho": 0.0, "buffer": 1, "b": 10, "alpha": 0.05}  # fmt: skip
    for rep in (0, 5):
        hunt._count_rep(rep, p)
        want = np.random.default_rng(np.random.SeedSequence(11, spawn_key=(rep,)))
        assert states[-1] == want.bit_generator.state, rep
