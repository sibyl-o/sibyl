#!/usr/bin/env python3
"""Bar v4: the stress designs at high AR(1) φ, 3,000 reps (design data for ρ₁*).

Every event traded, within-date correlation 0.9, 144 dates (the planning firing point).
Part 3 of ``results_2026-11-28.txt``.

    uv run python research/weather_venue_bar_v4/focus_high_phi.py
"""

from __future__ import annotations

import time

from sibyl.research.weather_venue_sim import SimDesign, simulate


def main() -> int:
    seed = 9100
    for trader in ("longshot", "favourite"):
        for phi in (0.9, 0.95, 0.97, 0.98, 0.99):
            seed += 1
            d = SimDesign(144, 720, 720, trader, "ar1", within_corr=0.9, ar1=phi)
            t0 = time.monotonic()
            r = simulate(d, reps=3000, seed=seed, n_boot=2000)
            caps = "  ".join(f"{c:.1f}:{v:.4f}" for c, v in r.pass_full_by_cap)
            print(
                f"{trader:>9} phi {phi:.2f} reps {r.reps} | t {r.pass_t:.4f} eb {r.pass_eb:.4f} "
                f"full {r.pass_full:.4f} | lag1 mean {r.lag1_mean:+.3f} p95 {r.lag1_p95:+.3f} | "
                f"capped {caps} ({time.monotonic() - t0:.0f}s)",
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
