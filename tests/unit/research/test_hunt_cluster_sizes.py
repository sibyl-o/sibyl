"""The TRAIN-sizes simulation design (#2670, tau 2026-10-23 option 1): each simulated
cluster's trade count drawn from the spec's TRAIN cluster-size distribution, for the size
certificate and the power check; its sd pin against a real TRAIN population, its cache
identity, its K guard and the count path's ratio identity at unequal contracts."""

from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from sibyl.research import hunt

U = 2.0**-53
A1 = hunt.alpha_i(1)
HERE = Path(__file__).parent / "fixtures"
G1_FIXTURE = HERE / "hunt_g1_train_clusters" / "clusters.json"
KEYS_FIXTURE = HERE / "hunt_cal_keys_60bace19e.json"
#: G1's W43 TRAIN distribution (the fixture's, recounted in the pin test) and G2's.
G1 = ((1, 38), (2, 37), (3, 30), (4, 33), (5, 16), (6, 7), (7, 7), (8, 4), (9, 2), (10, 2),
      (11, 2))  # fmt: skip
G2 = ((1, 52), (2, 16), (3, 11), (4, 11), (5, 2), (6, 4), (7, 1), (8, 2))


def _eff_sd(t: np.ndarray, m: np.ndarray) -> float:
    """The pooled ratio's effective per-cluster sd: sd(T_g - R m_g) / mean(m), R = sum T /
    sum m (the linearized residual the live SE(R) is built from)."""
    r = t.sum() / m.sum()
    return float(np.std(t - r * m, ddof=1) / m.mean())


def _sized(seed: int, *, n: int, sizes=G1, price: int = 50, rho: float = 0.7, p=None):
    rng = np.random.default_rng(seed)
    return hunt.simulate_sized_cluster_gains(
        rng, n_clusters=n, cluster_sizes=sizes, price=price, size=1,
        p_win=hunt.breakeven_p(price, 1) if p is None else p, rho=rho,
    )  # fmt: skip


# ── the sd pin: the design matches a real population; the fixed one does not ───


def _g1_population() -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    fx = json.loads(G1_FIXTURE.read_text())
    pairs = np.array(fx["clusters"], dtype=np.float64)
    return pairs[:, 0], pairs[:, 1], fx


def test_the_simulated_sd_is_within_5pct_of_g1_train_and_the_fixed_design_is_not() -> None:
    """THE PIN. G1's real W43 TRAIN population (178 clusters, the catalog rule through the
    harness's own fill path; fixtures/hunt_g1_train_clusters/extract.py) has effective sd
    45.64c. The TRAIN-sizes design at the population's OWN size distribution, its matched
    p (settled win rate 0.593) and price (mean ask 48c), and the spec's latent rho 0.7,
    over 200,000 simulated clusters, is within 5% of it (measured 0.990; the MC sd of the
    ratio at this N is 0.0014 over 20 seeds, so the 5% line is ~29 MC sd away). The fixed
    design at the spec's trades_per_cluster = 3, on the same p, price, rho and N, is not
    (0.875): the red-first evidence of #2670."""
    t, m, fx = _g1_population()
    pop = _eff_sd(t, m)
    assert len(t) == 178 and round(pop, 2) == 45.64
    sizes = tuple(sorted(Counter(m.astype(int).tolist()).items()))
    assert sizes == G1 and fx["source_sha256"].startswith("b0f51acd")
    p = fx["wins"] / fx["settled_fills"]
    price = round(fx["ask_sum"] / fx["settled_fills"])
    assert (round(p, 3), price) == (0.593, 48)
    g, _, mm = _sized(0, n=200_000, sizes=sizes, price=price, p=p)
    ratio = _eff_sd(g, mm) / pop
    assert abs(ratio - 1.0) <= 0.05, ratio
    rng = np.random.default_rng(0)
    g0, _, m0 = hunt.simulate_cluster_gains(
        rng, n_clusters=200_000, trades_per_cluster=3, price=price, size=1, p_win=p, rho=0.7
    )
    old = _eff_sd(g0, m0) / pop
    assert abs(old - 1.0) > 0.05, old  # the fixed design fails the same pin


# ── the draw ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("tpc", "rho", "price"), [(1, 0.0, 30), (3, 0.7, 50), (5, 0.3, 88)])
def test_a_one_point_distribution_is_the_fixed_design_bit_for_bit(tpc, rho, price) -> None:
    """Per call AND across consecutive calls on one stream (as _sized_rate draws its reps):
    a one-point design consumes exactly the fixed design's draws."""
    for seed in (0, 7):
        ra, rb = np.random.default_rng(seed), np.random.default_rng(seed)
        for _ in range(3):
            a = hunt.simulate_cluster_gains(
                ra, n_clusters=300, trades_per_cluster=tpc, price=price, size=2, p_win=0.41,
                rho=rho,
            )  # fmt: skip
            b = hunt.simulate_sized_cluster_gains(
                rb, n_clusters=300, cluster_sizes=((tpc, 9),), price=price, size=2,
                p_win=0.41, rho=rho,
            )  # fmt: skip
            for x, y in zip(a, b, strict=True):
                assert x.dtype == y.dtype and np.array_equal(x, y)


def test_trade_counts_follow_the_distribution_and_carry_their_payoffs() -> None:
    n = 120_000
    g, c, m = hunt.simulate_sized_cluster_gains(
        np.random.default_rng(3), n_clusters=n, cluster_sizes=G2, price=70, size=2,
        p_win=0.6, rho=0.5,
    )  # fmt: skip
    trades = m / 2
    total = sum(k for _, k in G2)
    seen = Counter(trades.astype(int).tolist())
    for t, k in G2:
        p = k / total
        assert abs(seen[t] / n - p) <= 5 * math.sqrt(p * (1 - p) / n), t
    assert set(seen) == {t for t, _ in G2}
    fee = hunt.kalshi_fee_cents(70, 2)
    assert np.array_equal(c, trades * (2 * 70 + fee + 2))
    win, loss = 2 * 30 - fee - 2, -2 * 70 - fee - 2
    wins = (g - trades * loss) / (win - loss)
    assert np.array_equal(wins, np.round(wins)) and (wins >= 0).all() and (wins <= trades).all()
    # marginally Bernoulli(p_win) per trade, whatever the cluster size
    assert abs(wins.sum() / trades.sum() - 0.6) < 0.01


@pytest.mark.parametrize(
    "bad",
    [(), [], None, "1,2", ((1, 2), (1, 3)), ((2, 1), (1, 1)), ((0, 4),), ((1, 0),),
     ((True, 1),), ((1, 1.0),), ((1, 2, 3),), (("1", 2),)],
)  # fmt: skip
def test_a_malformed_distribution_is_refused(bad) -> None:
    assert not hunt.cluster_sizes_ok(bad)
    with pytest.raises(ValueError, match="not a cluster-size distribution"):
        hunt.as_cluster_sizes(bad)


def test_the_distribution_digest_is_its_identity() -> None:
    assert hunt.as_cluster_sizes([[1, 38], [2, 37]]) == ((1, 38), (2, 37))
    d = hunt.cluster_sizes_digest(G1)
    assert d == hunt.cluster_sizes_digest(hunt.as_cluster_sizes([list(p) for p in G1]))
    assert d != hunt.cluster_sizes_digest(G2)
    assert d != hunt.cluster_sizes_digest(((1, 38), (2, 37), (3, 30)))
    assert d != hunt.cluster_sizes_digest(((1, 39), *G1[1:]))


# ── the K guard ────────────────────────────────────────────────────────────────


def test_k_is_the_pairs_a_dataset_can_hold_and_the_guard_bites_from_both_sides() -> None:
    assert hunt.sized_count_k(G1) == 77 and hunt.sized_count_k(G2) == 44
    assert hunt.sized_count_k(((3, 1),)) == hunt.count_k(3) == 4
    assert (hunt.SIZED_COUNT_K_MAX, hunt.SIZED_COUNT_COST) == (256, 3)
    bt = hunt.BOOTSTRAP_TEST
    assert hunt.sized_size_method(bt, G1, 231) == hunt.SIZE_METHOD_MULTINOMIAL  # 3 * 77
    assert hunt.sized_size_method(bt, G1, 230) == hunt.SIZE_METHOD_INDEX
    assert hunt.sized_size_method(bt, G1, 772) == hunt.SIZE_METHOD_MULTINOMIAL
    assert hunt.sized_size_method(bt, G1, 50) == hunt.SIZE_METHOD_INDEX  # the floor
    k256 = ((255, 1),)  # K = 256
    k257 = ((1, 1), (254, 1))  # K = 2 + 255 = 257
    assert hunt.sized_count_k(k256) == 256 and hunt.sized_count_k(k257) == 257
    assert hunt.sized_size_method(bt, k256, 10**6) == hunt.SIZE_METHOD_MULTINOMIAL
    assert hunt.sized_size_method(bt, k257, 10**6) == hunt.SIZE_METHOD_INDEX
    assert hunt.sized_size_method(hunt.EXACT_TEST, G1, 10**6) == hunt.SIZE_METHOD_INDEX


def test_a_sized_dataset_holds_at_most_k_pairs() -> None:
    for seed in range(5):
        g, _, m = _sized(seed, n=2_000)
        assert np.unique(np.stack([g, m], axis=1), axis=0).shape[0] <= hunt.sized_count_k(G1)


def test_near_tie_k_covers_the_derivation_up_to_the_cap() -> None:
    """The first-order bound eps_S / 2 + 19 u (eps_S = (gamma_{n-1} + gamma_K) / (1 -
    gamma_K)) sits inside k u with room for the second-order terms at every K the guard
    admits (K <= 256, 3K <= n)."""

    def gamma(j: int) -> float:
        return j * U / (1 - j * U)

    for k in (44, 77, 128, 256):
        for n in (3 * k, 772, 10_000, 999_999):
            eps_s = (gamma(n - 1) + gamma(k)) / (1 - gamma(k))
            assert hunt.near_tie_k(n, k) * U >= eps_s / 2 + 19 * U + 12 * U, (n, k)


# ── the count path at unequal contracts: THE IDENTITY ──────────────────────────


def _pair_counts(gs: np.ndarray, ms: np.ndarray, idx: np.ndarray):
    pairs = np.unique(np.stack([gs, ms], axis=1), axis=0)
    cls = np.array([np.flatnonzero((pairs[:, 0] == a) & (pairs[:, 1] == b))[0]
                    for a, b in zip(gs, ms, strict=True)])[idx]  # fmt: skip
    return pairs, np.stack([(cls == k).sum(axis=1) for k in range(pairs.shape[0])], axis=1)


@pytest.mark.parametrize(("n", "rows", "alpha"), [(60, None, A1), (772, 20_000, 0.05)])
def test_ratio_counts_reproduce_the_live_ratio_test_on_the_live_index_matrix(
    n, rows, alpha
) -> None:
    """On the live index matrix over the SORTED (T, m) pairs (LIVE_SEED; at n = 60 the
    full live B at alpha_1 and ``hunt.live_bound`` itself, at n = 772 a 20,000-row prefix
    of the same stream): the class counts sum to n, S_g and S_m are exact, R* is
    bit-equal, and the count LB is within the stated bound of the live LB."""
    b = hunt.live_b(alpha) if rows is None else rows
    idx = np.random.default_rng(hunt.LIVE_SEED).integers(0, n, size=(b, n))
    worst = 0.0
    for seed in (1, 2, 3):
        g, c, m = _sized(seed, n=n)
        assert not np.all(m == m[0])  # the ratio branch
        order = np.lexsort((m, g))
        gs, ms = g[order], m[order]
        pairs, counts = _pair_counts(gs, ms, idx)
        assert pairs.shape[0] <= hunt.sized_count_k(G1) and (counts.sum(axis=1) == n).all()
        s_g, _ = hunt.count_sums(pairs[:, 0], counts)
        s_m, _ = hunt.count_sums(pairs[:, 1], counts)
        assert np.array_equal(s_g, gs[idx].astype(np.int64).sum(axis=1))
        assert np.array_equal(s_m, ms[idx].astype(np.int64).sum(axis=1))
        r_star = gs[idx].sum(axis=1) / ms[idx].sum(axis=1)
        assert np.array_equal(s_g.astype(np.float64) / s_m.astype(np.float64), r_star)
        if rows is None:
            live = hunt.live_bound(hunt.BOOTSTRAP_TEST, g, c, m, alpha)
        else:
            live = hunt.ratio_bootstrap_t_lb(g, m, alpha, b=b, seed=hunt.LIVE_SEED)
        out = hunt.count_ratio_lb(pairs[:, 0], pairs[:, 1], counts, g, m, alpha)
        assert live is not None and out is not None
        lb, bound, near = out
        assert 0.0 < bound and abs(lb - live) <= bound, (seed, lb, live, bound)
        r = float(gs.sum() / ms.sum())
        assert bound >= hunt.near_tie_k(n, pairs.shape[0]) * float(np.spacing(abs(r)))
        assert not near and (lb > 0) == (live > 0)
        worst = max(worst, abs(lb - live) / bound)
    assert worst < 0.5


def test_the_ratio_bound_covers_r_when_r_dominates() -> None:
    """A strongly winning dataset (|R| far above M * se): the bound is still k ulps of a
    scale covering |R|, and the count LB sits within it of the live LB."""
    n = 60
    g, c, m = _sized(4, n=n, p=0.9)
    idx = np.random.default_rng(hunt.LIVE_SEED).integers(0, n, size=(20_000, n))
    order = np.lexsort((m, g))
    pairs, counts = _pair_counts(g[order], m[order], idx)
    lb, bound, near = hunt.count_ratio_lb(pairs[:, 0], pairs[:, 1], counts, g, m, 0.05)
    r = float(g.sum() / m.sum())
    assert r > 30.0 and lb > 0.0 and not near
    assert bound >= hunt.near_tie_k(n, pairs.shape[0]) * float(np.spacing(r))
    live = hunt.ratio_bootstrap_t_lb(g, m, 0.05, b=20_000, seed=hunt.LIVE_SEED)
    assert live is not None and abs(lb - live) <= bound


def test_count_ratio_lb_is_none_exactly_where_the_live_bound_is() -> None:
    m = np.array([1.0, 2.0] * 25)
    flat = -51.0 * m  # every residual T - R m is exactly 0: a zero plug-in SE
    assert hunt.ratio_bootstrap_t_lb(flat, m, 0.05, b=10, seed=0) is None
    pairs = np.array([[-102.0, 2.0], [-51.0, 1.0]])
    assert hunt.count_ratio_lb(pairs[:, 0], pairs[:, 1], np.full((3, 2), 25), flat, m,
                               0.05) is None  # fmt: skip
    one = np.array([3.0])
    assert hunt.count_ratio_lb(one, one, np.ones((2, 1), dtype=np.int64), one, one, 0.05) is None
    with pytest.raises(ValueError, match="positive"):
        hunt.count_ratio_lb(pairs[:, 0], pairs[:, 1], np.full((3, 2), 1), np.array([1.0, 2.0]),
                            np.array([1.0, 0.0]), 0.05)  # fmt: skip
    big = np.array([-(2.0**52), 2.0**52])
    with pytest.raises(ValueError, match="2\\^53"):
        hunt.count_ratio_lb(big, np.array([1.0, 2.0]), np.array([[1, 1]]), big,
                            np.array([1.0, 2.0]), 0.05)  # fmt: skip


def _p(**over: Any) -> dict[str, Any]:
    return {"seed": 0, "n": 60, "cluster_sizes": ((1, 3), (2, 1)), "price": 50, "size": 1,
            "p_win": 0.5, "rho": 0.0, "buffer": 1, "b": 100, "alpha": 0.05, **over}  # fmt: skip


def test_a_sized_rep_takes_the_live_branch_and_fails_closed_past_k(monkeypatch) -> None:
    seen: list[str] = []
    real_eq, real_ratio = hunt.count_bound_lb, hunt.count_ratio_lb
    monkeypatch.setattr(hunt, "count_bound_lb", lambda *a: seen.append("mean") or real_eq(*a))
    monkeypatch.setattr(hunt, "count_ratio_lb",
                        lambda *a: seen.append("ratio") or real_ratio(*a))  # fmt: skip
    hunt._count_rep(0, _p())
    hunt._count_rep(0, _p(cluster_sizes=((2, 1),)))
    assert seen == ["ratio", "mean"]  # unequal contracts: the ratio; equal: the plain mean
    four = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0] * 10)
    monkeypatch.setattr(hunt, "simulate_sized_cluster_gains",
                        lambda rng, **kw: (four, four, np.full(60, 1.0)))  # fmt: skip
    with pytest.raises(ValueError, match="exceed K"):  # 6 pairs > K = 2 + 3 = 5
        hunt._count_rep(0, _p())
    monkeypatch.setattr(hunt, "simulate_sized_cluster_gains",
                        lambda rng, **kw: (np.full(60, 5.0), four, np.full(60, 1.0)))  # fmt: skip
    assert hunt._count_rep(0, _p())[:2] == (False, False)  # one pair: zero SE, no bound


def test_a_sized_reps_stream_is_its_spawned_child(monkeypatch) -> None:
    states: list[Any] = []
    sym = np.array([-1.0, 1.0] * 30)

    def spy(rng, **kw):
        states.append(rng.bit_generator.state)
        return sym, sym, np.ones(60)

    monkeypatch.setattr(hunt, "simulate_sized_cluster_gains", spy)
    for rep in (0, 5):
        hunt._count_rep(rep, _p(seed=11))
        want = np.random.default_rng(np.random.SeedSequence(11, spawn_key=(rep,)))
        assert states[-1] == want.bit_generator.state, rep


_SIZED: dict[str, Any] = {"test": "bootstrap_t", "n": 60, "price": 50, "size": 1, "rho": 0.0,
                          "cluster_sizes": ((1, 3), (2, 1)), "alpha": 0.05}  # fmt: skip


def test_the_sized_count_check_holds_and_bites_and_refuses_what_it_cannot_certify(
    monkeypatch,
) -> None:
    monkeypatch.setattr(hunt, "VALIDATE_B_NUMERATOR", 500)
    c = hunt.sized_multinomial_size_check(**_SIZED, reps=300)
    assert c.rate < 0.1 and c.near_ties == 0  # ~alpha (300 reps: MC SE 0.013)
    assert (c.method, c.design, c.sizes_digest) == (
        hunt.SIZE_METHOD_MULTINOMIAL, hunt.DESIGN_TRAIN_SIZES,
        hunt.cluster_sizes_digest(((1, 3), (2, 1))),
    )  # fmt: skip
    assert c.b == hunt.live_b(0.05) == 10_000 and c.limit == hunt.size_limit(0.05)
    idx = hunt.sized_size_check(**_SIZED, reps=100)
    assert idx.rate < 0.15 and (idx.method, idx.design) == (
        hunt.SIZE_METHOD_INDEX, hunt.DESIGN_TRAIN_SIZES)  # fmt: skip
    with pytest.raises(ValueError, match="does not certify"):
        hunt.sized_multinomial_size_check(**{**_SIZED, "cluster_sizes": G1}, reps=1)  # 3*77>60
    with pytest.raises(ValueError, match="does not certify"):
        hunt.sized_multinomial_size_check(**{**_SIZED, "test": hunt.EXACT_TEST}, reps=1)
    monkeypatch.setattr(hunt._wpg, "_quantile", lambda values, q: 0.0)
    bad = hunt.sized_multinomial_size_check(**_SIZED, reps=300)
    assert not bad.ok and bad.rate > 0.3


def test_size_certificate_dispatches_by_design_and_method(monkeypatch) -> None:
    seen: list[str] = []
    for name in ("size_check", "multinomial_size_check", "sized_size_check",
                 "sized_multinomial_size_check"):  # fmt: skip
        monkeypatch.setattr(hunt, name, lambda _n=name, **kw: seen.append(_n))
    hunt.size_certificate(method=hunt.SIZE_METHOD_INDEX, trades_per_cluster=1)
    hunt.size_certificate(method=hunt.SIZE_METHOD_MULTINOMIAL, trades_per_cluster=1)
    hunt.size_certificate(method=hunt.SIZE_METHOD_INDEX, cluster_sizes=G1)
    hunt.size_certificate(method=hunt.SIZE_METHOD_MULTINOMIAL, cluster_sizes=G1)
    assert seen == ["size_check", "multinomial_size_check", "sized_size_check",
                    "sized_multinomial_size_check"]  # fmt: skip


def test_the_sized_power_check_plants_the_target_under_the_design(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(hunt, "_sized_rate", lambda **kw: seen.append(kw) or (0.9, 3))
    c = hunt.sized_power_check(test="bootstrap_t", n=80, price=50, size=1, rho=0.7,
                               cluster_sizes=G1, alpha=A1, target_c=4.0, reps=7)  # fmt: skip
    assert seen[0]["p_win"] == hunt.breakeven_p(50, 1) + 0.04 and seen[0]["cluster_sizes"] == G1
    assert (c.kind, c.rate, c.ok, c.reps, c.design) == ("power", 0.9, True, 7,
                                                         hunt.DESIGN_TRAIN_SIZES)  # fmt: skip
    hunt.sized_power_check(test=hunt.EXACT_TEST, n=80, price=50, size=1, rho=0.7,
                           cluster_sizes=G1, alpha=A1, target_c=4.0, reps=7)  # fmt: skip
    assert seen[1]["p_win"] == 1.0


# ── the cache: a design and a distribution are part of every key ───────────────


class _Spy(hunt.CalibrationCache):
    def __init__(self) -> None:
        self.keys: list[str] = []

    def get(self, key: str) -> dict[str, Any] | None:
        self.keys.append(key)
        return None

    def put(self, key: str, value: Any) -> None:
        pass


def _stub(monkeypatch: pytest.MonkeyPatch, runs: list[dict[str, Any]]) -> None:
    def size(*, method, alpha, price, smoke=False, **kw):
        runs.append({"kind": "size", **kw})
        return hunt.SimCheck("size_smoke" if smoke else "size", alpha, 1, 1, 0.0, 1.0, 1, True,
                             price, method)  # fmt: skip

    def power(*, alpha, price, **kw):
        runs.append({"kind": "power", **kw})
        return hunt.SimCheck("power", alpha, 1, 1, 1.0, 0.8, 1, True, price)

    monkeypatch.setattr(hunt, "size_certificate", size)
    monkeypatch.setattr(hunt, "sized_power_check", power)
    monkeypatch.setattr(hunt, "power_check", lambda **kw: pytest.fail("the fixed power check"))


def _key(sizes=G1, n: int = 772) -> hunt.CalibrationKey:
    return hunt.CalibrationKey(
        statistic_digest="d" * 64, test="bootstrap_t", n=n, price_band=(41, 60), rho=0.7,
        size=1, trades_per_cluster=3, cluster="series×target_date", payoff_digest="p" * 64,
        buffer=1, cluster_sizes=sizes,
    )  # fmt: skip


def test_every_sized_key_carries_its_design_its_distribution_and_the_design_code(
    monkeypatch,
) -> None:
    runs: list[dict[str, Any]] = []
    _stub(monkeypatch, runs)
    spy = _Spy()
    key = _key()
    fixed = hunt.CalibrationKey(**{**key.__dict__, "cluster_sizes": ()})
    assert key.text() == fixed.text()  # the sizes are never in the text...
    assert (key.design, fixed.design) == (hunt.DESIGN_TRAIN_SIZES, hunt.DESIGN_FIXED)
    hunt.calibrate(key, alpha=A1, target_c=4.0, cache=spy)
    tag = (f"|design=train_sizes|sizes={hunt.cluster_sizes_digest(G1)}"
           f"|sim={hunt.design_code_digest()}")  # fmt: skip
    assert len(spy.keys) == 5
    for k in spy.keys:  # ...they are in every key, power included
        assert k.startswith(f"{key.text()}|reps=None{tag}|"), k
    assert all(r["cluster_sizes"] == G1 and "trades_per_cluster" not in r for r in runs)
    other = _Spy()
    hunt.calibrate(_key(G2), alpha=A1, target_c=4.0, cache=other)
    assert not set(spy.keys) & set(other.keys)  # one distribution never serves another
    method = f"|method=full_b_multinomial|count={hunt.count_code_digest()}"
    assert sum(method in k for k in spy.keys) == 4  # G1 at n = 772: the count path
    small = _Spy()
    hunt.calibrate(_key(G1, n=230), alpha=A1, target_c=4.0, cache=small)
    assert not any("method=" in k for k in small.keys)  # 3 * 77 > 230: index


def test_the_fixed_key_text_and_its_cache_keys_are_origins(monkeypatch) -> None:
    """A key without TRAIN sizes is the fixed design, byte for byte the keys the base
    wrote (the #2667 fixture), so no fixed-design entry is ever mistaken for a sized one."""
    runs: list[dict[str, Any]] = []
    _stub(monkeypatch, runs)
    monkeypatch.setattr(hunt, "power_check", lambda *, alpha, price, **kw: hunt.SimCheck(
        "power", alpha, 1, 1, 1.0, 0.8, 1, True, price))  # fmt: skip
    base = json.loads(KEYS_FIXTURE.read_text())
    for name, want in base["keys"].items():
        test, tpc = name.split("/")
        key = hunt.CalibrationKey(
            statistic_digest="d" * 64, test=test, n=563, price_band=(50, 88), rho=0.7, size=1,
            trades_per_cluster=int(tpc), cluster="series×target_date", payoff_digest="p" * 64,
            buffer=1,
        )  # fmt: skip
        spy = _Spy()
        hunt.calibrate(key, alpha=A1, target_c=2.5, cache=spy)
        assert spy.keys == want and not any("design=" in k for k in spy.keys)


def test_the_design_digest_moves_with_the_design_code(monkeypatch) -> None:
    base = hunt.design_code_digest()
    count = hunt.count_code_digest()
    for name in ("simulate_sized_cluster_gains", "_sized_rate", "sized_size_check",
                 "sized_power_check", "sized_size_method", "sized_count_k",
                 "cluster_sizes_digest", "cluster_sizes_ok"):  # fmt: skip
        with monkeypatch.context() as m:
            m.setattr(hunt, name, _eff_sd)
            assert hunt.design_code_digest() != base, name
    for name in ("count_ratio_lb", "_sized_count_rep", "sized_multinomial_size_check"):
        with monkeypatch.context() as m:
            m.setattr(hunt, name, _eff_sd)
            assert hunt.count_code_digest() != count, name
    for const in ("SIZED_COUNT_K_MAX", "SIZED_COUNT_COST"):
        with monkeypatch.context() as m:
            m.setattr(hunt, const, 9)
            assert hunt.design_code_digest() != base and hunt.count_code_digest() != count
    assert hunt.design_code_digest() == base
    assert (
        hunt.statistic_code_digest()
        == json.loads(KEYS_FIXTURE.read_text())["statistic_code_digest"]
    )


def _entry(**over: Any) -> dict[str, Any]:
    c = hunt.SimCheck("power", A1, hunt.live_b(A1), 500, 0.9, hunt.POWER_FLOOR, 3, True, 50,
                      hunt.SIZE_METHOD_INDEX, 0, hunt.DESIGN_TRAIN_SIZES,
                      hunt.cluster_sizes_digest(G1))  # fmt: skip
    return {**c.__dict__, **over}


def test_a_cached_check_serves_only_its_own_design_and_distribution() -> None:
    want = {"kind": "power", "alpha": A1, "price": 50, "reps_min": 500,
            "design": hunt.DESIGN_TRAIN_SIZES, "sizes_digest": hunt.cluster_sizes_digest(G1)}  # fmt: skip
    assert hunt._checked_hit(_entry(), **want) is not None
    assert hunt._checked_hit(_entry(sizes_digest=hunt.cluster_sizes_digest(G2)), **want) is None
    assert hunt._checked_hit(_entry(design=hunt.DESIGN_FIXED), **want) is None
    old = {k: v for k, v in _entry().items() if k not in ("design", "sizes_digest")}
    assert hunt._checked_hit(old, **want) is None  # a row from before #2670: the fixed design
    fixed = {**want, "design": hunt.DESIGN_FIXED, "sizes_digest": ""}
    assert hunt._checked_hit(old, **fixed) is not None
    assert hunt._checked_hit(_entry(), **fixed) is None


def test_calibrate_runs_and_caches_the_sized_checks_end_to_end(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(hunt, "VALIDATE_B_NUMERATOR", 200)
    cache = hunt.CalibrationCache(tmp_path / "c.json")
    sizes = ((1, 3), (2, 1))
    key = _key(sizes, n=60)
    assert key.size_method == hunt.SIZE_METHOD_MULTINOMIAL  # K = 5, 15 <= 60
    checks = hunt.calibrate(key, alpha=0.05, target_c=4.0, cache=cache, reps_override=40,
                            power_reps=20)  # fmt: skip
    assert [c.kind for c in checks] == ["size_smoke", "size", "size", "size", "power"]
    assert {(c.design, c.sizes_digest) for c in checks} == {
        (hunt.DESIGN_TRAIN_SIZES, hunt.cluster_sizes_digest(sizes))}  # fmt: skip
    again = hunt.calibrate(key, alpha=0.05, target_c=4.0, cache=cache, reps_override=40,
                           power_reps=20)  # fmt: skip
    assert again == checks
    fixed = hunt.CalibrationKey(**{**key.__dict__, "cluster_sizes": ()})
    ran: list[str] = []
    monkeypatch.setattr(hunt, "multinomial_size_check", lambda **kw: ran.append("fixed") or
                        hunt.SimCheck("size", kw["alpha"], 1, 1, 0.0, 1.0, 1, True))  # fmt: skip
    monkeypatch.setattr(hunt, "power_check", lambda **kw: ran.append("fixed") or
                        hunt.SimCheck("power", kw["alpha"], 1, 1, 1.0, 0.8, 1, True))  # fmt: skip
    hunt.calibrate(fixed, alpha=0.05, target_c=4.0, cache=cache, reps_override=40,
                   power_reps=20)  # fmt: skip
    assert ran == ["fixed"] * 5  # no sized entry serves the fixed design
