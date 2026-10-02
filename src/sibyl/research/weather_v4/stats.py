"""The falsifier's statistics: forecasts, the M2 fit, the gain statistic, the bootstrap, the cost
check and the decision (FALSIFIER_PREREG rev 3 §3-§6, with pre-unseal corrections (4) and (5)).

LABELS are read here only: by the TRAIN′ fit (§7 step 2) and by the ONE scoring batch on TEST
(§7 step 4). An event whose legs do not carry exactly one "yes" is excluded as
``label_not_unique`` and counted (all 680 TRAIN′ events carry exactly one).

DECLARED BEFORE UNSEALING, where the prereg is silent:
- M2 at some β can leave zero mass on the surviving cells (a large shift pushes all mass into
  dead cells). That event's M2 forecast is then M1's: nothing remains to redistribute. Counted.
- Grid ties are decided on the Brier rounded to 12 decimals, then by the prereg's order.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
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


def m2(row: dict, beta: tuple[float, float]) -> tuple[list[float] | None, bool]:
    """(M2's forecast, whether it fell back to M1 because no mass survived)."""
    s = beta[0] * row["A"] + beta[1] * row["N"]
    p = mb.m2_probs(row["q"], row["edges"], s, row["floor_f"], bool(row["floor_tenths"]))
    return (p, False) if p is not None else (m1(row), True)


def mean_brier(rows: Sequence[dict], beta: tuple[float, float]) -> float:
    total = 0.0
    for r in rows:
        p, _ = m2(r, beta)
        total += mb.brier(p, r["_w"])  # type: ignore[arg-type]
    return total / len(rows)


def _labelled(rows: Sequence[dict]) -> list[dict]:
    out = []
    for r in rows:
        w = winner(r)
        if r["excluded"] is None and w is not None:
            out.append({**r, "_w": w})
    return out


def fit_beta(rows: Sequence[dict]) -> tuple[tuple[float, float], float]:
    """§3's grid fit on the kept, labelled TRAIN′ events: (β, its mean event Brier)."""
    data = _labelled(rows)
    best = None
    for b1 in GRID:
        for b2 in GRID:
            score = round(mean_brier(data, (b1, b2)), 12)
            key = (score, round(abs(b1) + abs(b2), 2), b1, b2)
            if best is None or key < best:
                best = key
    assert best is not None
    return (best[2], best[3]), best[0]


@dataclass(frozen=True)
class Gains:
    by_date: dict[str, list[float]]  # date -> per-event gains, B_market - B_member

    @property
    def n(self) -> int:
        return sum(len(v) for v in self.by_date.values())


def gains(rows: Sequence[dict], member: str, beta: tuple[float, float]) -> Gains:
    by_date: dict[str, list[float]] = defaultdict(list)
    for r in _labelled(rows):
        p = m1(r) if member == "M1" else m2(r, beta)[0]
        by_date[r["day"]].append(mb.brier(r["q"], r["_w"]) - mb.brier(p, r["_w"]))  # type: ignore[arg-type]
    return Gains(dict(sorted(by_date.items())))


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


def bootstrap_lb(g: Gains, seed: int, reps: int = B_REPS, block: int = BLOCK) -> dict:
    """§4's bootstrap-t over dates, circular blocks of ``block`` (correction (5): fixed at 3)."""
    dates = list(g.by_date)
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


def trade_pnl(p: float, bid: int | None, ask: int | None, y: int) -> int | None:
    """§5, one leg: the net P&L in cents of the one contract the rule trades, or None."""
    has_ask = ask is not None and ask <= 99
    has_bid = bid is not None and bid >= 1
    if has_ask and has_bid and ask <= bid:  # type: ignore[operator]
        return None
    buy_yes = has_ask and 100 * p - ask - kalshi_fee_cents(ask, 1) >= 1  # type: ignore[operator,arg-type]
    buy_no = has_bid and bid - 100 * p - kalshi_fee_cents(100 - bid, 1) >= 1  # type: ignore[operator]
    if buy_yes and buy_no:
        return None
    if buy_yes:
        return 100 * y - ask - kalshi_fee_cents(ask, 1)  # type: ignore[operator,arg-type]
    if buy_no:
        price = 100 - bid  # type: ignore[operator]
        return 100 * (1 - y) - price - kalshi_fee_cents(price, 1)
    return None


def cost_check(rows: Sequence[dict], member: str, beta: tuple[float, float]) -> dict:
    data = _labelled(rows)
    total, trades = 0, 0
    for r in data:
        p = m1(r) if member == "M1" else m2(r, beta)[0]
        for i, leg in enumerate(r["legs"]):
            pnl = trade_pnl(p[i], leg["bid"], leg["ask"], 1 if i == r["_w"] else 0)  # type: ignore[index]
            if pnl is not None:
                total += pnl
                trades += 1
    mean = total / len(data) if data else 0.0
    return {"events": len(data), "trades": trades, "pnl_cents": total, "mean_cents": mean,
            "passes": trades > 0 and mean > 0}  # fmt: skip


def member_verdict(boot: dict, cost: dict) -> str:
    if boot["lb"] > 0 and boot["mu"] >= DELTA_MIN and cost["passes"]:
        return "GO-BUILD"
    if boot["lb"] > 0:
        return "GO-MEASURE"
    return "NO-GO"


def decision(verdicts: dict[str, str], dates: int, events: int) -> str:
    if dates < FLOOR_DATES or events < FLOOR_EVENTS:
        return "NO-GO (insufficient sample)"
    for level in ("GO-BUILD", "GO-MEASURE"):
        if level in verdicts.values():
            return level
    return "NO-GO"


def era_of(day: str) -> str:
    return "N" if day < ERA_SPLIT else "T"
