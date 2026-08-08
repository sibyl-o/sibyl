"""Base-rate reality check for the v1.1 RSI pre-registration — A3's trigger.

DEVELOPMENT DATA, disclosed in the pre-registration §11. Read-only against the
alpha_event_ledger. Run on a host with production DB env (gmk):

    set -a; source /etc/sibyl/env; set +a
    .venv/bin/python scripts/rsi_base_rate_check.py

Produces the three findings A3 cites:
  1. row-level identity of challenger and incumbent (the #35 vacuity, proven)
  2. v16b-vs-market D with bootstrap CI + per-event sd (the unpayable leg)
  3. accrual rate -> years-per-trial-verdict arithmetic

Role mapping (panel R2 — two reviewers conflated these):
  crypto_v16b            = the FROZEN INCUMBENT (A1-7), whose ledger rows this
                           script scores against the market
  v18 Student-t family   = the challengers' PROPOSAL SPACE, not the incumbent
  crypto_20260704_1900   = the challenger found row-level identical to the
                           incumbent (this script's section 1)

Snapshot rule (frozen, auditable): per event, the prediction tick with the
most DISTINCT non-degenerate quoted brackets (duplicate contract rows within a
tick are deduped, keeping the last), tie -> latest tick; void on
realized-bracket-missing, <3 distinct quoted brackets, or degenerate
renormalization. This is deliberately looser than §4's complete-partition
requirement — it is the trigger diagnostic, not the gate metric.

Bootstrap (panel R2): the "frozen rule" line uses the ONE-SIDED 95% lower
bound (5th percentile) under DAY-BLOCK resampling — the convention A3 pins.
The iid two-sided 95% CI is kept as a labeled diagnostic; it was the original
headline number and is preserved for provenance.
"""

import math
import random
from collections import defaultdict

from sibyl.db import SibylDatabase

LN2 = math.log(2.0)
DELTA_MIN_BITS = 0.005 / LN2
CLIP = 1e-6


def main():
    db = SibylDatabase.from_env()

    print("== 1. Row-level identity, sampled ==")
    sample = db.fetch_all_dicts(
        """
        SELECT contract_id, predicted_at, predicted_prob
        FROM alpha_event_ledger
        WHERE domain = 'crypto' AND model_id = 'crypto_20260704_1900'
          AND settled_at IS NOT NULL
        ORDER BY random() LIMIT 400
        """
    )
    n_match = n_differ = n_material = n_missing = 0
    max_diff = 0.0
    for s in sample:
        twin = db.fetch_all_dicts(
            """
            SELECT predicted_prob FROM alpha_event_ledger
            WHERE domain = 'crypto' AND model_id = 'crypto_v16b'
              AND contract_id = %s AND predicted_at = %s
            LIMIT 1
            """,
            (s["contract_id"], s["predicted_at"]),
        )
        if not twin:
            n_missing += 1
            continue
        d = abs(float(twin[0]["predicted_prob"]) - float(s["predicted_prob"]))
        max_diff = max(max_diff, d)
        if d > 1e-6:
            n_material += 1  # materially different — a REAL divergence
        elif d > 1e-12:
            n_differ += 1  # float noise: same forecaster, different rounding
        else:
            n_match += 1
    print(
        f"   sampled {len(sample)}: identical(<=1e-12)={n_match}  "
        f"float-noise(1e-12..1e-6)={n_differ}  materially_differ(>1e-6)={n_material}  "
        f"no-twin-row={n_missing}  max|diff|={max_diff:.2e}"
    )
    print("   NOTE: this row-level 1e-12 check is a DISCOVERY diagnostic; the gate's")
    print("   canonical identity predicate is event-level |dlog-score|<=1e-9 nats on")
    print("   >=99% of paired events (A3-1).")

    print("\n== 2/3. v16b (the incumbent) vs market: distribution + bootstrap ==")
    rows = db.fetch_all_dicts(
        """
        SELECT event_ticker, predicted_at, contract_id, predicted_prob,
               market_price_cents, outcome, settled_at
        FROM alpha_event_ledger
        WHERE domain = 'crypto' AND settled_at IS NOT NULL
          AND model_id = 'crypto_v16b'
          AND COALESCE(is_backtest, false) = false
          AND COALESCE(quarantined, false) = false
          AND market_price_cents IS NOT NULL
          AND market_price_cents BETWEEN 1 AND 99
          AND predicted_prob IS NOT NULL
        """
    )
    # event -> tick -> {contract_id: (q, m_cents, outcome)}; dict dedupes
    # repeated contract rows within a tick (panel R2: row counts are not
    # bracket counts), keeping the last row read.
    events = defaultdict(lambda: defaultdict(dict))
    settle_times = {}
    for row in rows:
        events[row["event_ticker"]][row["predicted_at"]][row["contract_id"]] = (
            float(row["predicted_prob"]),
            int(row["market_price_cents"]),
            bool(row["outcome"]),
        )
        settle_times[row["event_ticker"]] = row["settled_at"]

    incs, used_settles = [], []
    for ev, ticks in events.items():
        # snapshot = tick with the most DISTINCT contracts, tie -> latest
        tick = max(ticks, key=lambda t: (len(ticks[t]), t))
        snap = list(ticks[tick].values())
        if len(snap) < 3:
            continue
        real = [x for x in snap if x[2]]
        if len(real) != 1:
            continue
        sq, sm = sum(x[0] for x in snap), sum(x[1] for x in snap)
        if sq <= 0 or sm <= 0:
            continue
        q = min(1 - CLIP, max(CLIP, real[0][0] / sq))
        m = min(1 - CLIP, max(CLIP, real[0][1] / sm))
        incs.append((math.log(q) - math.log(m)) / LN2)
        used_settles.append(settle_times[ev])

    n = len(incs)
    mean = sum(incs) / n
    srt = sorted(incs)
    print(
        f"   n={n}  D mean={mean:+.4f} bits  median={srt[n // 2]:+.4f}  "
        f"IQR=[{srt[n // 4]:+.4f},{srt[3 * n // 4]:+.4f}]"
    )
    print(
        f"   min={srt[0]:+.2f}  max={srt[-1]:+.2f}  "
        f"|inc|>2bits: {sum(1 for x in incs if abs(x) > 2)}"
    )

    # iid two-sided 95% — the ORIGINAL headline CI, kept as a labeled diagnostic
    rng = random.Random(0)
    boots = sorted(sum(incs[rng.randrange(n)] for _ in range(n)) / n for _ in range(10_000))
    print(
        f"   iid bootstrap two-sided 95% CI (diagnostic): [{boots[249]:+.4f}, {boots[9749]:+.4f}]"
    )

    # DAY-BLOCK bootstrap, one-sided 95% lower bound — the convention A3 pins.
    # Resamples whole settlement DAYS, preserving within-day (incl. BTC/ETH
    # contemporaneous) dependence that an iid bootstrap ignores.
    by_day = defaultdict(list)
    for inc, ts in zip(incs, used_settles):
        by_day[ts.date() if ts is not None else None].append(inc)
    days = [v for k, v in by_day.items() if k is not None]
    rng2 = random.Random(1)
    day_boots = []
    for _ in range(10_000):
        picked = [days[rng2.randrange(len(days))] for _ in range(len(days))]
        flat = [x for d in picked for x in d]
        day_boots.append(sum(flat) / len(flat))
    day_boots.sort()
    lo_one_sided = day_boots[499]  # 5th percentile = one-sided 95% lower bound
    print(
        f"   day-block bootstrap ({len(days)} days), one-sided 95% lower bound: {lo_one_sided:+.4f}"
    )
    print(
        f"   frozen rule (one-sided 95% lower bound >= {DELTA_MIN_BITS:.4f}): "
        f"{'PASS' if lo_one_sided >= DELTA_MIN_BITS else 'FAIL'}"
    )

    sd = (sum((x - mean) ** 2 for x in incs) / (n - 1)) ** 0.5
    n_50 = (1.645 * sd / DELTA_MIN_BITS) ** 2
    n_80 = ((1.645 + 0.842) * sd / DELTA_MIN_BITS) ** 2
    print("\n== 4. Accrual vs required n ==")
    print(f"   per-event sd = {sd:.3f} bits")
    print(f"   n @ 50% power (1.645*sd/delta)^2:          ~{n_50:,.0f}")
    print(f"   n @ 80% power ((1.645+0.842)*sd/delta)^2:  ~{n_80:,.0f}")
    print("   NOTE: these are the historical trigger figures (sample sd, no ACF")
    print("   inflation, no sigma upper bound); C1's n_min adds those guards and")
    print("   will therefore be LARGER for the same sd (A3-2).")
    ts = sorted(t for t in used_settles if t is not None)
    if len(ts) > 10:
        span_days = (ts[-1] - ts[0]).total_seconds() / 86400
        rate = n / span_days if span_days > 0 else 0.0
        print(f"   usable-event accrual: {n} over {span_days:.0f} days = {rate:.1f}/day")
        if rate > 0:
            print(
                f"   time to n @50%: {n_50 / rate / 365:.1f} YEARS   "
                f"@80%: {n_80 / rate / 365:.1f} YEARS"
            )


main()
