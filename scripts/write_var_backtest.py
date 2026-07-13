"""Nightly VaR/CVaR backtest watch — score the risk ladder's tail forecasts.

`sibyl monitor var-backtest --from-pnl-history` rolls the production
historical-simulation VaR/ES forecast over the realized NAV return curve and
scores it (Kupiec coverage + Christoffersen independence + an ES backtest), but
only prints to the console. This wrapper runs the SAME computation (shared
`sibyl.risk.var_backtest` helpers — no reimplementation), writes a JSON+MD
artifact under data/research/, and prints ONE machine-greppable verdict line for
the journal.

Observe-only (ADR-021 discipline): reads `portfolio_nav_history`, never touches
a model, calibrator, or the order path. Exits 0 even on MISCALIBRATED /
INSUFFICIENT_DATA — the verdict line + artifact are the signal, the timer must
not crash-loop on an honest "not enough data yet" (the 30-forecast floor; same
accrual pattern as sibyl-v17-signal-watch).

Deployed as sibyl-var-backtest.{service,timer} (nightly 05:35 UTC).
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.risk.var_backtest import returns_from_nav_history, var_backtest_payload

REPO = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = REPO / "data" / "research"


def render_md(payload: dict) -> str:
    """Human-readable mirror of the JSON artifact."""
    lines = [
        "# VaR/CVaR backtest — latest",
        "",
        f"- generated_at: {payload['generated_at']}",
        f"- verdict: **{payload['verdict']}**",
        f"- confidence: {payload['confidence']:g}   window: {payload['window']}",
        f"- daily returns available: {payload['n_returns']}",
    ]
    if payload["verdict"] == "INSUFFICIENT_DATA":
        lines.append(f"- reason: {payload.get('reason', 'insufficient data')}")
    else:
        es = payload["es_ratio"]
        es_txt = "n/a" if es is None else f"{es:.2f}"
        lines += [
            f"- out-of-sample forecasts scored: {payload['n_obs']}",
            f"- breaches: {payload['n_breaches']} "
            f"(expected {payload['expected_breaches']:.1f}, "
            f"rate {payload['breach_rate']:.3f})",
            f"- Kupiec p: {payload['kupiec_p']:.3f}   "
            f"independence p: {payload['christoffersen_p']:.3f}   "
            f"conditional-coverage p: {payload['cc_p']:.3f}",
            f"- ES exceedance ratio: {es_txt}",
        ]
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "VaR/CVaR backtest watch").splitlines()[0])
    ap.add_argument("--confidence", type=float, default=0.95)
    ap.add_argument("--window", type=int, default=60, help="trailing window per forecast")
    ap.add_argument("--lookback-days", type=int, default=365, help="NAV span (days)")
    ap.add_argument("--min-forecasts", type=int, default=30, help="floor → INSUFFICIENT_DATA")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    args = ap.parse_args()

    generated_at = datetime.now(UTC).isoformat()
    returns = returns_from_nav_history(args.lookback_days)
    payload = var_backtest_payload(
        returns,
        confidence=args.confidence,
        window=args.window,
        min_forecasts=args.min_forecasts,
        generated_at=generated_at,
    )

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    # JSON first so a formatting slip in the MD can never lose the machine artifact.
    # default=float is belt-and-suspenders: var_backtest.py is stdlib-math-only
    # (no numpy), but coerces any stray non-native float rather than raising.
    (out_dir / "var_backtest_latest.json").write_text(
        json.dumps(payload, indent=2, default=float) + "\n"
    )
    (out_dir / "var_backtest_latest.md").write_text(render_md(payload))

    line = payload.get("summary_line") or (
        f"var_backtest={payload['verdict']} n_returns={payload['n_returns']} "
        f"window={payload['window']} ({payload.get('reason', '')})"
    )
    print(f"VAR_BACKTEST_WATCH: {line}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
