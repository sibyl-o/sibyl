"""The falsifier's statistics: forecasts, the M2 fit, the gain statistic, the bootstrap, the cost
check and the decision (FALSIFIER_PREREG rev 3 §3-§6, with pre-unseal corrections (4)-(8)).

LABELS are read here only: by the TRAIN′ fit (§7 step 2) and by the ONE scoring batch on TEST
(§7 step 4). An event whose legs do not carry exactly one "yes" is excluded as
``label_not_unique`` and counted (all TRAIN′ events carry exactly one).

ZERO SURVIVING MASS (§3, correction (8)): M2 applies M1's truncation, and M1's rule is "if
nothing survives, exclude the event and count it". So wherever M2 is evaluated, an event with no
surviving mass is excluded from that evaluation and counted: in the fit, per grid β (so the
objective's population can differ across β); in scoring, at the frozen β, from M2's sample only.
M1 is unaffected.

THE FIT compares the UNROUNDED mean Brier; the prereg's tie order applies only on exact equality.
THE COST CHECK is integer centicents end to end (correction (6) and (8)).
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

import numpy as np

from sibyl.research.weather_v4 import members as mb

GRID = tuple(round(-1.5 + 0.05 * k, 2) for k in range(61))
DELTA_MIN = 0.010
ALPHA_Q = 0.975
B_REPS = 10_000
BLOCK = 3
FLOOR_DATES, FLOOR_EVENTS = 30, 300
ERA_SPLIT = "2026-08-14"  # correction (4): N <= 2026-08-13 < T


def winner(row: dict) -> int | None:
    yes = [i for i, leg in enumerate(row["legs"]) if leg["result"] == "yes"]
    return yes[0] if len(yes) == 1 else None


def m1(row: dict) -> list[float] | None:
    return mb.m1_probs(row["q"], row["edges"], row["floor_f"], bool(row["floor_tenths"]))


def m2(row: dict, beta: tuple[float, float]) -> list[float] | None:
    """M2's forecast, or None when no mass survives (excluded and counted, §3)."""
    s = beta[0] * row["A"] + beta[1] * row["N"]
    return mb.m2_probs(row["q"], row["edges"], s, row["floor_f"], bool(row["floor_tenths"]))


def forecast(row: dict, member: str, beta: tuple[float, float]) -> list[float] | None:
    return m1(row) if member == "M1" else m2(row, beta)


def mean_brier(rows: Sequence[dict], beta: tuple[float, float]) -> tuple[float | None, int]:
    """(M2's mean event Brier over the events with surviving mass, how many were excluded)."""
    total, n, excluded = 0.0, 0, 0
    for r in rows:
        p = m2(r, beta)
        if p is None:
            excluded += 1
            continue
        total += mb.brier(p, r["_w"])
        n += 1
    return (total / n if n else None), excluded


def _labelled(rows: Sequence[dict]) -> list[dict]:
    out = []
    for r in rows:
        w = winner(r)
        if r["excluded"] is None and w is not None:
            out.append({**r, "_w": w})
    return out


def fit_beta(rows: Sequence[dict]) -> tuple[tuple[float, float], float]:
    """§3's grid fit on the kept, labelled TRAIN′ events: (β, its mean event Brier). Unrounded
    comparison; ties (exact equality) go to the smallest |β₁|+|β₂|, then β₁, then β₂."""
    data = _labelled(rows)
    best = None
    for b1 in GRID:
        for b2 in GRID:
            score, _ = mean_brier(data, (b1, b2))
            if score is None:
                continue
            key = (score, round(abs(b1) + abs(b2), 2), b1, b2)
            if best is None or key < best:
                best = key
    assert best is not None
    return (best[2], best[3]), best[0]


def grid_exclusions(rows: Sequence[dict]) -> dict:
    """How many events lose all M2 mass anywhere on the grid, and at how many grid βs."""
    data = _labelled(rows)
    events: set[str] = set()
    betas = 0
    for b1 in GRID:
        for b2 in GRID:
            hit = [r["event"] for r in data if m2(r, (b1, b2)) is None]
            if hit:
                betas += 1
                events.update(hit)
    return {"events": sorted(events), "betas": betas, "of_betas": len(GRID) ** 2}


@dataclass(frozen=True)
class Gains:
    by_date: dict[str, list[float]]  # date -> per-event gains, B_market - B_member
    excluded: int = 0  # events with no surviving mass (M2 only)
    events: list[str] = field(default_factory=list)

    @property
    def n(self) -> int:
        return sum(len(v) for v in self.by_date.values())


def gains(rows: Sequence[dict], member: str, beta: tuple[float, float]) -> Gains:
    by_date: dict[str, list[float]] = defaultdict(list)
    excluded = 0
    kept: list[str] = []
    for r in _labelled(rows):
        p = forecast(r, member, beta)
        if p is None:
            excluded += 1
            continue
        by_date[r["day"]].append(mb.brier(r["q"], r["_w"]) - mb.brier(p, r["_w"]))
        kept.append(r["event"])
    return Gains(dict(sorted(by_date.items())), excluded, kept)


def mu_se(sums: Sequence[float], counts: Sequence[int]) -> tuple[float, float]:
    """§4: μ̂ = Σ S_d / N; SE² = D/(D−1) · Σ (S_d − n_d μ̂)² / N²."""
    n = sum(counts)
    d = len(sums)
    mu = math.fsum(sums) / n
    if d < 2:
        return mu, 0.0
    se2 = (
        d / (d - 1) * math.fsum((s - k * mu) ** 2 for s, k in zip(sums, counts, strict=True)) / n**2
    )
    return mu, math.sqrt(se2)


def seed_from_sha256(hexdigest: str) -> int:
    """§4: the first 8 bytes of the TEST file's sha256, as a big-endian uint64."""
    return int.from_bytes(bytes.fromhex(hexdigest)[:8], "big")


def bootstrap_lb(g: Gains, seed: int, reps: int = B_REPS, block: int = BLOCK) -> dict | None:
    """§4's bootstrap-t over dates, circular blocks of ``block`` (correction (5): fixed at 3).
    None for an empty sample (no statistic exists)."""
    dates = list(g.by_date)
    if not dates:
        return None
    sums = np.array([math.fsum(g.by_date[d]) for d in dates])
    counts = np.array([len(g.by_date[d]) for d in dates])
    mu, se = mu_se(sums.tolist(), counts.tolist())
    rng = np.random.Generator(np.random.PCG64(seed))
    d = len(dates)
    n_blocks = math.ceil(d / block)
    t = np.empty(reps)
    for b in range(reps):
        starts = rng.integers(0, d, size=n_blocks)
        idx = ((starts[:, None] + np.arange(block)[None, :]) % d).ravel()[:d]
        mu_b, se_b = mu_se(sums[idx].tolist(), counts[idx].tolist())
        t[b] = 0.0 if se_b == 0 else (mu_b - mu) / se_b
    q = float(np.quantile(t, ALPHA_Q, method="linear"))
    return {
        "mu": mu,
        "se": se,
        "q975": q,
        "lb": mu - q * se,
        "dates": d,
        "events": int(counts.sum()),
    }


def fee_centicents(price_cents: int, contracts: int = 1) -> int:
    """Kalshi's taker fee in centicents (0.01¢), per the primary Fee Schedule (July 7, 2026):
    "fees = round up(M x 0.07 x C x P x (1-P))", "round up = rounds up such that the fee +
    positionCost is rounded to a centicent". KXHIGH* is not a non-standard series, so M = 1.
    In centicents that is ceil(7·C·P·(100−P)/100) with P in cents (correction (6))."""
    if price_cents <= 0 or price_cents >= 100 or contracts <= 0:
        return 0
    return -(-(7 * contracts * price_cents * (100 - price_cents)) // 100)


def trade_pnl(p: float, bid: int | None, ask: int | None, y: int) -> int | None:
    """§5, one leg: the net P&L in integer CENTICENTS of the one contract the rule trades, or
    None. Only the qualification compares the member's (float) probability; the P&L is exact."""
    yes = ask if ask is not None and ask <= 99 else None
    no_bid = bid if bid is not None and bid >= 1 else None
    if yes is not None and no_bid is not None and yes <= no_bid:
        return None
    edge = 10_000 * p  # the member's value of one YES contract, in centicents
    buy_yes = yes is not None and edge - 100 * yes - fee_centicents(yes) >= 100
    buy_no = no_bid is not None and 100 * no_bid - edge - fee_centicents(100 - no_bid) >= 100
    if buy_yes and buy_no:
        return None
    if buy_yes and yes is not None:
        return 10_000 * y - 100 * yes - fee_centicents(yes)
    if buy_no and no_bid is not None:
        price = 100 - no_bid
        return 10_000 * (1 - y) - 100 * price - fee_centicents(price)
    return None


def cost_check(rows: Sequence[dict], member: str, beta: tuple[float, float]) -> dict:
    """§5 over the member's own sample (M2 excludes zero-mass events). Integer centicents to the
    strict > 0 comparison: an exact break-even fails."""
    total_cc, trades, events = 0, 0, 0
    for r in _labelled(rows):
        p = forecast(r, member, beta)
        if p is None:
            continue
        events += 1
        for i, leg in enumerate(r["legs"]):
            pnl = trade_pnl(p[i], leg["bid"], leg["ask"], 1 if i == r["_w"] else 0)
            if pnl is not None:
                total_cc += pnl
                trades += 1
    return {
        "events": events,
        "trades": trades,
        "pnl_centicents": total_cc,
        "mean_cents": total_cc / 100 / events if events else 0.0,  # reporting only
        "passes": trades > 0 and total_cc > 0,
    }


def below_floor(boot: dict | None) -> bool:
    """§6's sample floor on a member's OWN sample (after M2's zero-mass exclusions)."""
    return boot is None or boot["dates"] < FLOOR_DATES or boot["events"] < FLOOR_EVENTS


def member_verdict(boot: dict | None, cost: dict) -> str:
    if boot is None or below_floor(boot):
        return "NO-GO"
    if boot["lb"] > 0 and boot["mu"] >= DELTA_MIN and cost["passes"]:
        return "GO-BUILD"
    if boot["lb"] > 0:
        return "GO-MEASURE"
    return "NO-GO"


def member_reason(boot: dict | None, cost: dict) -> str | None:
    """§6's reason, separately: insufficient sample, gain criterion unmet, or cost check failed."""
    if boot is None:
        return "insufficient sample (no eligible events)"
    if below_floor(boot):
        return f"insufficient sample ({boot['dates']} dates, {boot['events']} events)"
    if boot["lb"] <= 0:
        return "gain criterion unmet (LB <= 0)"
    if boot["mu"] < DELTA_MIN:
        return "gain criterion unmet (mu < Delta_min)"
    if not cost["passes"]:
        return "cost check failed"
    return None


def decision(verdicts: dict[str, str], dates: int, events: int) -> str:
    if dates < FLOOR_DATES or events < FLOOR_EVENTS:
        return "NO-GO (insufficient sample)"
    for level in ("GO-BUILD", "GO-MEASURE"):
        if level in verdicts.values():
            return level
    return "NO-GO"


def era_of(day: str) -> str:
    return "N" if day < ERA_SPLIT else "T"
