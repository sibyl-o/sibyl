"""Base-rate reality check for the v1.1 RSI pre-registration — A3's trigger.

DEVELOPMENT DATA, disclosed in the pre-registration §11. Read-only against the
alpha_event_ledger. Run on a host with production DB env (gmk):

    set -a; source /etc/sibyl/env; set +a
    .venv/bin/python scripts/rsi_base_rate_check.py

Produces the three findings A3 cites:
  1. row-level identity of challenger and incumbent (the #35 vacuity, proven)
  2. v16b-vs-market D with bootstrap CI + per-event sd (the unpayable leg)
  3. accrual rate -> years-per-trial-verdict arithmetic

Snapshot rule (frozen, auditable): per event, the prediction tick with the most
non-degenerate quoted brackets, tie -> latest tick; void on realized-bracket-
missing, <3 quoted brackets, or degenerate renormalization.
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
    n_match = n_differ = n_missing = 0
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
        if d > 1e-12:
            n_differ += 1
        else:
            n_match += 1
    print(
        f"   sampled {len(sample)}: identical={n_match}  differ={n_differ}  "
        f"no-twin-row={n_missing}  max|diff|={max_diff:.2e}"
    )

    print("\n== 2/3. v16b vs market: distribution + bootstrap CI ==")
    rows = db.fetch_all_dicts(
        """
        SELECT event_ticker, predicted_at, predicted_prob,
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
    events = defaultdict(lambda: defaultdict(list))
    settle_times = {}
    for row in rows:
        events[row["event_ticker"]][row["predicted_at"]].append(
            (float(row["predicted_prob"]), int(row["market_price_cents"]), bool(row["outcome"]))
        )
        settle_times[row["event_ticker"]] = row["settled_at"]

    incs, used_settles = [], []
    for ev, ticks in events.items():
        tick = max(ticks, key=lambda t: (len(ticks[t]), t))
        snap = ticks[tick]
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

    rng = random.Random(0)
    boots = sorted(sum(incs[rng.randrange(n)] for _ in range(n)) / n for _ in range(10_000))
    lo, hi = boots[249], boots[9749]
    print(f"   bootstrap 95% CI for D: [{lo:+.4f}, {hi:+.4f}]")
    print(
        f"   frozen rule (CI lower bound >= {DELTA_MIN_BITS:.4f}): "
        f"{'PASS' if lo >= DELTA_MIN_BITS else 'FAIL'}"
    )

    sd = (sum((x - mean) ** 2 for x in incs) / (n - 1)) ** 0.5
    n_needed = (1.645 * sd / DELTA_MIN_BITS) ** 2
    print("\n== 4. Accrual vs required n ==")
    print(f"   per-event sd = {sd:.3f} bits -> n needed (true D = 2x bar): ~{n_needed:,.0f}")
    ts = sorted(t for t in used_settles if t is not None)
    if len(ts) > 10:
        span_days = (ts[-1] - ts[0]).total_seconds() / 86400
        rate = n / span_days if span_days > 0 else 0.0
        print(f"   usable-event accrual: {n} over {span_days:.0f} days = {rate:.1f}/day")
        if rate > 0:
            print(f"   time to n_needed at that rate: {n_needed / rate / 365:.1f} YEARS")


main()
