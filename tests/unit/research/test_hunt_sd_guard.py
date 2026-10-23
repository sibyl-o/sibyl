"""The sd-ratio guard (tau 2026-10-23): freeze and preflight refuse a bootstrap-t spec when
the TRAIN-sizes design's simulated per-cluster sd is below SD_RATIO_FLOOR (0.95) x TRAIN's
effective pooled-ratio sd, BEFORE any calibration check runs. The refusal says the
simulator cannot model the population, nothing against the trade, so it is UNBURIED (the
class of #2665's ``N_FOR_TARGET_UNDERPOWERED``): the fingerprint stays free and the same
spec may be proposed again.

The real populations: G1 (178 W43 TRAIN clusters, #2672's pin fixture) passes at 0.991;
G2 (99 clusters of the same packet, ``fixtures/hunt_g2_train_clusters``) refuses at 0.874.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from sibyl.research import hunt, verdicts
from sibyl.research.hunt import SpecRefused
from unit.research.test_hunt import CARD, RULE_REF, TODAY, _buy_yes, _Db, _freeze, _spec, _train

HERE = Path(__file__).parent / "fixtures"
G1_FIXTURE = HERE / "hunt_g1_train_clusters" / "clusters.json"
G2_FIXTURE = HERE / "hunt_g2_train_clusters" / "clusters.json"
W43_SHA = "b0f51acd8e70bfa8543f62942d61b5b952a25691f3d9b73118c3575e39600815"


def _eff_sd(t: np.ndarray, m: np.ndarray) -> float:
    """#2672's pin formula, restated here: sd(T_g - R m_g, ddof=1) / mean(m), R = sum T /
    sum m."""
    r = t.sum() / m.sum()
    return float(np.std(t - r * m, ddof=1) / m.mean())


def _population(path: Path) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    fx = json.loads(path.read_text())
    pairs = np.array(fx["clusters"], dtype=np.float64)
    return pairs[:, 0], pairs[:, 1], fx


def _real(path: Path) -> hunt.SdRatio:
    """The guard on a committed real population, at #2672's pin inputs: the population's
    own size distribution, its matched p (settled win rate) and price (mean ask, rounded),
    the attempt-2 specs' rho 0.7, size 1, the 1c buffer."""
    t, m, fx = _population(path)
    sizes = tuple(sorted(Counter(m.astype(int).tolist()).items()))
    return hunt.sd_ratio(
        t, m, cluster_sizes=sizes, p_win=fx["wins"] / fx["settled_fills"],
        price=round(fx["ask_sum"] / fx["settled_fills"]), size=1, rho=0.7,
        buffer=hunt.SLIPPAGE_BUFFER_CENTS,
    )  # fmt: skip


# ── the real populations ───────────────────────────────────────────────────────


def test_g1s_real_population_passes_at_the_pins_ratio() -> None:
    t, m, fx = _population(G1_FIXTURE)
    assert len(t) == 178 and fx["source_sha256"] == W43_SHA
    r = _real(G1_FIXTURE)
    assert r.sd_train_c == pytest.approx(_eff_sd(t, m), rel=1e-12)
    assert round(r.sd_train_c, 2) == 45.64
    assert round(r.ratio, 3) == 0.991 and not r.refused
    # the fixed seed and cluster count: the sim side is ONE number, bit for bit
    assert round(r.sd_sim_c, 6) == 45.240854
    assert (r.seed, r.clusters, r.floor) == (0, 200_000, 0.95)


def test_g2s_real_population_refuses() -> None:
    t, m, fx = _population(G2_FIXTURE)
    assert len(t) == 99 and fx["source_sha256"] == W43_SHA
    sizes = tuple(sorted(Counter(m.astype(int).tolist()).items()))
    assert sizes == ((1, 52), (2, 16), (3, 11), (4, 11), (5, 2), (6, 4), (7, 1), (8, 2))
    assert fx["spec"]["signal"]["params"] == {
        "side": "YES", "ask_lo_c": 61, "ask_hi_c": 80, "ttc_lo_h": 12, "ttc_hi_h": 48,
        "require_two_sided": False,
    }  # fmt: skip
    r = _real(G2_FIXTURE)
    assert r.sd_train_c == pytest.approx(_eff_sd(t, m), rel=1e-12)
    assert round(r.ratio, 3) == 0.874 and r.refused
    assert hunt.sd_ratio_problem(r).startswith(hunt.SD_RATIO_UNMODELLED)


def test_the_guards_sim_side_is_the_pins_simulation() -> None:
    """Same inputs, same draw: the guard's sd_sim IS #2672's pin's simulated sd (seed 0,
    200,000 clusters, ``simulate_sized_cluster_gains``)."""
    t, m, fx = _population(G1_FIXTURE)
    sizes = tuple(sorted(Counter(m.astype(int).tolist()).items()))
    p = fx["wins"] / fx["settled_fills"]
    price = round(fx["ask_sum"] / fx["settled_fills"])
    g, _, mm = hunt.simulate_sized_cluster_gains(
        np.random.default_rng(0), n_clusters=200_000, cluster_sizes=sizes, price=price,
        size=1, p_win=p, rho=0.7,
    )  # fmt: skip
    assert _real(G1_FIXTURE).sd_sim_c == _eff_sd(g, mm)


# ── the bound, pinned from both sides ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("sd_sim", "sd_train", "refused"),
    [
        (0.95, 1.0, False),  # exactly the floor: "< 0.95 refuses", so 0.95 PASSES
        (float(np.nextafter(0.95, 1.0)), 1.0, False),  # just above
        (float(np.nextafter(0.95, 0.0)), 1.0, True),  # just below
        (95.0, 100.0, False),  # 0.95 again, at cents scale
        (94.99, 100.0, True),
        (95.01, 100.0, False),
        (0.9, 1.0, True),  # numerator and denominator are not interchangeable:
        (1.0, 0.9, False),  # the sim ABOVE TRAIN passes (it can only be conservative)
        (2.0, 1.0, False),
        (0.0, 1.0, True),
    ],
)
def test_the_floor_is_strict_and_pinned_from_both_sides(sd_sim, sd_train, refused) -> None:
    assert hunt.SD_RATIO_FLOOR == 0.95
    assert hunt.sd_ratio_refused(sd_sim, sd_train) is refused


@pytest.mark.parametrize("sd_train", [None, 0.0, -1.0, float("nan")])
def test_an_unmeasurable_train_sd_refuses(sd_train) -> None:
    """Fewer than 2 TRAIN clusters (None) or a zero spread has no ratio: fail closed."""
    assert hunt.sd_ratio_refused(1.0, sd_train) is True


def test_pooled_ratio_sd_is_the_pins_formula() -> None:
    t = np.array([-50.0, 52.0, -100.0, 160.0, 3.0])
    m = np.array([1.0, 1.0, 2.0, 3.0, 1.0])
    assert hunt.pooled_ratio_sd(t, m) == pytest.approx(_eff_sd(t, m), rel=1e-15)
    assert hunt.pooled_ratio_sd(np.array([5.0]), np.array([1.0])) is None


# ── freeze and preflight: one guard, before any calibration ────────────────────


@pytest.fixture()
def spy(monkeypatch):
    """Calibration stubbed to pass, and every call recorded: a refused spec must make
    none."""
    calls: list[Any] = []
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: calls.append(a) or ok)
    return calls


def _preflight(spec=None):
    tr, out = _train()
    return hunt.preflight(spec or _spec(), CARD, _buy_yes, train=tr, train_outcomes=out,
                          cache=None, rule_ref=RULE_REF, today=TODAY)  # fmt: skip


def test_train_side_is_the_specs_own_rule_on_train() -> None:
    """The TRAIN sd is #2672's formula over the spec's own rule's settled TRAIN fills
    (``cluster_pnl`` / ``cluster_contracts``), and p / price are their win rate and mean
    ask."""
    tr, out = _train()
    spec = _spec()
    fills = hunt._train_fills(spec, _buy_yes, tr)
    pnl = hunt.cluster_pnl(fills, out, {})
    con = hunt.cluster_contracts(fills, out)
    keys = sorted(con)
    t = np.array([pnl[k] for k in keys], dtype=np.float64)
    m = np.array([con[k] for k in keys], dtype=np.float64)
    sizes = hunt.train_cluster_sizes(spec, _buy_yes, tr, out)
    r = hunt.sd_guard(spec, _buy_yes, tr, out, sizes)
    assert r is not None and r.sd_train_c == pytest.approx(_eff_sd(t, m), rel=1e-12)
    settled = [f for f in fills if out.get(f.ticker) in hunt.SIDES]
    assert r.p_win == sum(out[f.ticker] == f.side for f in settled) / len(settled)
    assert r.price == round(sum(f.ask for f in settled) / len(settled))
    assert (r.rho, r.size) == (0.0, 1)
    # this synthetic TRAIN (every ticker settled YES, asks 31-71c) is not a population the
    # one-price simulation can model: p = 1 makes the simulated sd 0
    assert r.refused and r.ratio == 0.0


def test_freeze_refuses_before_any_calibration_and_never_buries(spy) -> None:
    db = _Db()
    with pytest.raises(SpecRefused, match=hunt.SD_RATIO_UNMODELLED):
        _freeze(db)
    assert spy == []  # no size_smoke, size or power check ran
    (row,) = db.hunt
    assert (row["stage"], row["outcome"], row["reason_code"]) == (
        hunt.STAGE_FREEZE_REFUSED, "ABANDONED", hunt.SD_RATIO_UNMODELLED,
    )  # fmt: skip
    # UNBURIED: never a stage the failure reader sees, the fingerprint left free
    assert row["stage"] not in verdicts.HUNT_VISIBLE_STAGES
    detail = json.loads(row["reason_detail"])
    fp = hunt.spec_fingerprint(_spec(), CARD, _buy_yes, "validate")
    assert detail["fingerprint"] is None and detail["unburied_fingerprint"] == fp
    assert detail["sd_ratio"]["refused"] is True
    assert set(detail["sd_ratio"]) >= {"sd_sim_c", "sd_train_c", "ratio", "floor"}
    assert hunt.window_state(db.hunt, "wx-2026-10").charges == 0  # no alpha spent


def test_the_same_spec_can_be_proposed_again_after_an_sd_refusal(spy, monkeypatch) -> None:
    db = _Db()
    with pytest.raises(SpecRefused, match=hunt.SD_RATIO_UNMODELLED):
        _freeze(db)
    with pytest.raises(SpecRefused, match=hunt.SD_RATIO_UNMODELLED):
        _freeze(db)  # refused again: no new row, no write error
    assert len(db.hunt) == 1 and spy == []
    # once the simulator models the population (say, rho is calibrated), the SAME spec
    # freezes: nothing about the refusal holds its fingerprint
    monkeypatch.setattr(hunt, "SD_RATIO_FLOOR", -1.0)
    r = _freeze(db)
    assert r.fingerprint == hunt.spec_fingerprint(_spec(), CARD, _buy_yes, "validate")
    charge = db.hunt[-1]
    assert charge["stage"] == hunt.STAGE_CHARGE and len(spy) == 1
    # the ratio rides in the charge row, beside the calibration it admitted
    detail = json.loads(charge["reason_detail"])
    assert detail["sd_ratio"]["ratio"] == 0.0 and detail["sd_ratio"]["refused"] is False


def test_preflight_refuses_with_the_same_guard_and_no_calibration(spy) -> None:
    pre = _preflight()
    assert pre.refused is not None and pre.refused.startswith(hunt.SD_RATIO_UNMODELLED)
    assert pre.calibration == [] and pre.n is None and spy == []
    assert pre.sd_ratio is not None and pre.sd_ratio.refused
    # preflight == freeze: the same numbers, from the same function
    db = _Db()
    with pytest.raises(SpecRefused):
        _freeze(db)
    assert json.loads(db.hunt[0]["reason_detail"])["sd_ratio"] == pre.sd_ratio.detail()


def test_preflight_passes_the_guard_and_calibrates(spy, monkeypatch) -> None:
    monkeypatch.setattr(hunt, "SD_RATIO_FLOOR", -1.0)
    pre = _preflight()
    assert pre.refused is None and pre.n == 50 and len(spy) == 1
    assert pre.sd_ratio is not None and not pre.sd_ratio.refused


def test_an_exact_test_spec_is_not_ratio_guarded(spy) -> None:
    """The exact test judges a failure count, never the pooled ratio: no guard."""
    spec = _spec(bar={"name": "venue-net-v1", "test": hunt.EXACT_TEST, "lb_gt_c": 0.0})
    tr, out = _train()
    sizes = hunt.train_cluster_sizes(spec, _buy_yes, tr, out)
    assert hunt.sd_guard(spec, _buy_yes, tr, out, sizes) is None
