#!/usr/bin/env python3
"""Bar v4 coverage simulations (ADR-026 Amendment 2026-10-19, build item 4 and control 4).

DESIGN DATA, never gate evidence: no ledger row is read. The generator and the rule are
``sibyl.research.weather_venue_sim`` (the production bounds of
``sibyl.research.weather_venue_bounds``); this script only drives them and prints the
tables. Two parts:

1. CONTROL 4: the zero-EV favourite and longshot buyers at 10, 20, 50, 100 and 150
   trades, with i.i.d., date-clustered (ρ_w 0.3) and AR(1)-across-dates (φ 0.5) outcomes,
   at K_cum = 11, at the floors (40 dates, 150 events), at the 450-event cut-off and at
   the look's firing point (the first date count whose range term is at most the
   PLANNING design Δ of 20¢: 144 dates at K_cum = 11). Each row is a false-pass rate.
2. THE LAG-1 SWEEP for ρ₁*: AR(1) φ from 0 to 0.99 at the firing point, for the
   control-4 trader at 150 trades and for a STRESS trader that trades every event with a
   within-date correlation of 0.9, reporting each bound's false-pass rate and the
   measured lag-1 autocorrelation's mean and 95th percentile.

    uv run python research/weather_venue_bar_v4/coverage_sim.py --reps 1000 --n-boot 2000

The amendment's rule is n_boot 10,000; a simulation's c_own is a 0.95 quantile, which
2,000 replicates estimate closely, and the z floor (2.609 at K_cum 11) binds on most rows.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict

from sibyl.research.weather_venue_bounds import dates_needed, range_term_cents
from sibyl.research.weather_venue_sim import (
    PLANNING_DESIGN_DELTA_CENTS,
    SimDesign,
    control4_designs,
    simulate,
    with_ar1,
)
from sibyl.research.weather_venue_spec import VENUE_PNL_GATE_V1 as SPEC

PHIS = (0.0, 0.2, 0.4, 0.6, 0.8, 0.9, 0.95, 0.99)


def _row(r) -> str:  # noqa: ANN001 — a SimResult
    d = r.design
    rho_w = 0.0 if d.dependence == "iid" else d.within_corr
    lag = "  n/a " if r.lag1_mean is None else f"{r.lag1_mean:+.3f}"
    p95 = "  n/a " if r.lag1_p95 is None else f"{r.lag1_p95:+.3f}"
    return (
        f"{d.n_dates:>4} {d.n_events:>4} {d.trader:>9} {d.n_trades:>5} {d.dependence:>9} "
        f"{rho_w:>4.2f} {d.ar1:>4.2f} | t {r.pass_t:.4f}  eb {r.pass_eb:.4f}  "
        f"both {r.pass_both:.4f}  full {r.pass_full:.4f} | lag1 {lag} p95 {p95}"
    )


def _capped(r) -> str:  # noqa: ANN001 — a SimResult
    return "      full with lag-1 cap: " + "  ".join(
        f"{cap:.1f}:{rate:.4f}" for cap, rate in r.pass_full_by_cap
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--reps", type=int, default=1000)
    ap.add_argument("--n-boot", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=20261128)
    ap.add_argument("--json", help="also write every result here")
    ap.add_argument("--part", choices=("all", "control4", "lag1"), default="all")
    args = ap.parse_args(argv)

    k = SPEC.k_cum_start
    fire = dates_needed(PLANNING_DESIGN_DELTA_CENTS, k, SPEC)
    print(
        f"spec {SPEC.version} {SPEC.digest()}  alpha {SPEC.alpha}  K_cum {k}  "
        f"planning design Δ {PLANNING_DESIGN_DELTA_CENTS}¢ -> firing point {fire} dates  "
        f"(range term {range_term_cents(fire, k, SPEC):.3f}¢; at 40 dates "
        f"{range_term_cents(40, k, SPEC):.3f}¢)  reps {args.reps}  n_boot {args.n_boot}"
    )
    print("   D    N    trader  trades       dep  ρ_w    φ | false-pass rates")
    results = []
    t0 = time.monotonic()
    seed = args.seed
    if args.part in ("all", "control4"):
        print("== control 4: zero-EV traders ==")
        for design in control4_designs(fire):
            seed += 1
            r = simulate(design, reps=args.reps, seed=seed, n_boot=args.n_boot)
            results.append(r)
            print(_row(r), flush=True)
    if args.part in ("all", "lag1"):
        print("== lag-1 sweep at the firing point ==")
        bases = (
            SimDesign(fire, 600, 150, "favourite", "ar1"),
            SimDesign(fire, 600, 150, "longshot", "ar1"),
            SimDesign(fire, 5 * fire, 5 * fire, "favourite", "ar1", within_corr=0.9),
            SimDesign(fire, 5 * fire, 5 * fire, "longshot", "ar1", within_corr=0.9),
        )
        for base in bases:
            for phi in PHIS:
                seed += 1
                r = simulate(with_ar1(base, phi), reps=args.reps, seed=seed, n_boot=args.n_boot)
                results.append(r)
                print(_row(r), flush=True)
                print(_capped(r), flush=True)
    print(f"elapsed {time.monotonic() - t0:.0f}s")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "spec": SPEC.version,
                    "spec_digest": SPEC.digest(),
                    "reps": args.reps,
                    "n_boot": args.n_boot,
                    "seed": args.seed,
                    "results": [asdict(r) for r in results],
                },
                fh,
                indent=1,
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
