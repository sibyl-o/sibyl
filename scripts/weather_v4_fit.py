#!/usr/bin/env python3
"""Fit M2 on TRAIN′ and measure what the prereg measures on TRAIN (§7 step 2; correction (5)).

Writes ``--out`` (JSON):
- β and the mean event Brier of M2, M1 and the market on the kept, labelled TRAIN′ events;
- the events with no surviving M2 mass, excluded and counted per β (correction (8)): at the
  fitted β, and anywhere on the grid;
- it refuses any input but the frozen TRAIN′ file (``--expect-sha256``) and TRAIN′'s rows;
- the report-only CV: 5 contiguous date folds, each refit on the other four, with the
  held-out mean gain (§3: they never change the registered fit);
- the lag-1 autocorrelation of M2's date-level mean gains (§4), REPORTED only, since correction
  (5) fixed the bootstrap to circular 3-date blocks;
- ρ, the within-date correlation of event gains (§8), as a one-way ANOVA ICC over dates;
- M1's effective n: the floor-active share of the kept events (§8).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path

from sibyl.research.weather_v4 import members as mb
from sibyl.research.weather_v4 import stats as st
from sibyl.research.weather_v4.fetch_plan import TRAIN_PRIME


def load(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def mean_gain(rows: list[dict], beta: tuple[float, float]) -> float | None:
    g = st.gains(rows, "M2", beta)
    if not g.n:
        return None
    sums = [math.fsum(v) for v in g.by_date.values()]
    return st.mu_se(sums, [len(v) for v in g.by_date.values()])[0]


def lag1(series: list[float]) -> float | None:
    if len(series) < 3:
        return None
    x, y = series[:-1], series[1:]
    mx, my = sum(x) / len(x), sum(y) / len(y)
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True))
    sxx = math.sqrt(sum((a - mx) ** 2 for a in x) * sum((b - my) ** 2 for b in y))
    return sxy / sxx if sxx else None


def icc(groups: list[list[float]]) -> float | None:
    groups = [g for g in groups if g]
    d, n = len(groups), sum(len(g) for g in groups)
    if d < 2 or n <= d:
        return None
    grand = sum(sum(g) for g in groups) / n
    msb = sum(len(g) * (sum(g) / len(g) - grand) ** 2 for g in groups) / (d - 1)
    msw = sum((v - sum(g) / len(g)) ** 2 for g in groups for v in g) / (n - d)
    n0 = (n - sum(len(g) ** 2 for g in groups) / n) / (d - 1)
    denom = msb + (n0 - 1) * msw
    return (msb - msw) / denom if denom else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--train", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--expect-sha256", required=True, help="the frozen TRAIN′ file's sha256")
    args = ap.parse_args(argv)
    raw = args.train.read_bytes()
    if hashlib.sha256(raw).hexdigest() != args.expect_sha256:
        print("refusing: the input is not the frozen TRAIN′ file", file=sys.stderr)
        return 1
    rows = [json.loads(x) for x in raw.decode().splitlines() if x.strip()]
    first, last = (d.isoformat() for d in TRAIN_PRIME)
    if any(r["split"] != "train_prime" or not first <= r["day"] <= last for r in rows):
        print("refusing: a row is outside TRAIN′ (split or date)", file=sys.stderr)
        return 1
    beta, brier_m2 = st.fit_beta(rows)
    data = st._labelled(rows)
    zero_at_beta = sum(1 for r in data if st.m2(r, beta) is None)
    b_market = sum(mb.brier(r["q"], r["_w"]) for r in data) / len(data)
    m1_forecasts = [st.m1(r) for r in data]
    if any(p is None for p in m1_forecasts):  # a kept event passed floor_kills_all
        raise SystemExit("a kept TRAIN′ event has no M1 forecast")
    b_m1 = math.fsum(
        mb.brier(p, r["_w"]) for p, r in zip(m1_forecasts, data, strict=True) if p
    ) / len(data)
    days = sorted({r["day"] for r in data})
    folds = [days[k * len(days) // 5 : (k + 1) * len(days) // 5] for k in range(5)]
    cv = []
    for k, held in enumerate(folds):
        train_k = [r for r in rows if r["day"] not in held]
        test_k = [r for r in rows if r["day"] in held]
        beta_k, _ = st.fit_beta(train_k)
        cv.append(
            {
                "fold": k,
                "dates": [held[0], held[-1]],
                "beta": beta_k,
                "held_out_mean_gain": mean_gain(test_k, beta_k),
            }
        )
    g = st.gains(rows, "M2", beta)
    date_means = [sum(v) / len(v) for v in g.by_date.values()]
    kept = [r for r in rows if r["excluded"] is None]
    out = {
        "beta": list(beta),
        "events": len(data),
        "dates": len(days),
        "label_not_unique": sum(1 for r in rows if r["excluded"] is None and st.winner(r) is None),
        "brier": {"market": b_market, "M1": b_m1, "M2": brier_m2},
        "m2_zero_mass_excluded_at_beta": zero_at_beta,
        "m2_zero_mass_on_grid": st.grid_exclusions(rows),
        "cv_report_only": cv,
        "lag1_autocorr_date_mean_gain_M2": lag1(date_means),
        "rho_icc_event_gain_M2": icc(list(g.by_date.values())),
        "rho_icc_event_gain_M1": icc(list(st.gains(rows, "M1", beta).by_date.values())),
        "floor_active_kept": f"{sum(1 for r in kept if r['floor_active'])} of {len(kept)}",
        "bootstrap": "circular block over dates, block length 3 (pre-unseal correction (5))",
    }  # fmt: skip
    args.out.write_text(json.dumps(out, indent=1))
    print(
        json.dumps(
            {
                k: out[k]
                for k in ("beta", "events", "dates", "brier", "m2_zero_mass_excluded_at_beta")
            },
            indent=1,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
