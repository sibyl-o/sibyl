"""Correlation-stress check runner (#12) — compute + persist the position-limit multiplier.

Builds a cross-domain (T, N_domains) P&L matrix from the per-domain weekly walk-forward
snapshots (``data/walkforward/<domain>.json``), fits ``CorrelationShockTester``, and
persists the resulting position-limit multiplier (1.0 / 0.5 / 0.2) to
``data/correlation_stress.json``. The RiskManager reads it OBSERVE-FIRST (default OFF).

Fail-safe at every step: missing/sparse data → multiplier 1.0 (no stress). Always exits 0
(a monitor must not wedge its own timer). Run via ``sibyl-correlation-stress.timer`` (weekly).
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from sibyl.risk.correlation_stress_state import compute_stress, write_state

logger = logging.getLogger(__name__)


def gather_pnl_matrix(walkforward_dir: Path) -> Any | None:
    """Build a (T, N_domains) per-period P&L matrix from data/walkforward/<domain>.json.

    Robust to schema drift: extracts the first numeric P&L-looking field per row, aligns
    domains to a common length, and returns period-over-period deltas. Returns None when
    fewer than 2 domains have usable history (→ caller treats as no-stress).
    """
    import numpy as np

    series: dict[str, list[float]] = {}
    for p in sorted(walkforward_dir.glob("*.json")):
        try:
            hist = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        rows = (
            hist
            if isinstance(hist, list)
            else hist.get("history", [])
            if isinstance(hist, dict)
            else []
        )
        vals: list[float] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key in ("realized_pnl_cents", "pnl_cents", "cumulative_pnl_cents", "pnl"):
                if key in row and row[key] is not None:
                    try:
                        vals.append(float(row[key]))
                    except (TypeError, ValueError):
                        pass
                    break
        if len(vals) >= 3:
            series[p.stem] = vals

    if len(series) < 2:
        return None
    t = min(len(v) for v in series.values())
    domains = sorted(series)
    mat = np.array([series[d][-t:] for d in domains], dtype=float).T  # (T, N)
    return np.diff(mat, axis=0) if mat.shape[0] >= 2 else mat  # period-over-period deltas


def _walkforward_dir() -> Path:
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "walkforward"
        cur = cur.parent
    return Path.cwd() / "data" / "walkforward"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Correlation-stress check (compute + persist multiplier)"
    )
    ap.add_argument("--walkforward-dir", default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    wf = Path(args.walkforward_dir) if args.walkforward_dir else _walkforward_dir()
    try:
        matrix = gather_pnl_matrix(wf) if wf.exists() else None
    except Exception as exc:  # noqa: BLE001 — never wedge the timer
        logger.warning("correlation_stress: gather failed (%s)", exc)
        matrix = None

    multiplier, intensity, n_domains = compute_stress(matrix)
    write_state(multiplier, intensity, n_domains=n_domains)
    print(
        json.dumps(
            {"multiplier": multiplier, "intensity": intensity, "n_domains": n_domains}, indent=2
        )
    )
    if multiplier < 1.0:
        logger.warning(
            "correlation stress %s — position-limit multiplier=%.2f (n_domains=%d)",
            intensity,
            multiplier,
            n_domains,
        )
    else:
        logger.info("correlation stress normal — multiplier 1.0 (n_domains=%d)", n_domains)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
