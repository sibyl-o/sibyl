"""Build the RSI experiment's event-geometry artifact from the ledger.

Produces the EventBatch + FittedGeometry inputs the harness consumes
(`sibyl.research.rsi_experiment`), using the SAME snapshot and fit rules as
the C1 calibration instruments — one artifact, one set of rules, so the
harness, the null suite, and the parity check all see identical data.

Read-only against the ledger. Run on gmk:

    set -a; source /etc/sibyl/env; set +a
    .venv/bin/python scripts/rsi_build_geometry.py [out.npz]

Artifact schema (npz): per-event object arrays `ladders`, `lo_edges`,
`hi_edges`; scalar arrays `realized`, `mus`, `sigmas`; string arrays `days`
(ISO settle-dates), `assets`; plus `built_at_event_count` for provenance.
"""

from __future__ import annotations

import sys
from collections import defaultdict

import numpy as np

from sibyl.db import SibylDatabase


def _load_c1_module():
    """Import the C1 instrument as a real module (#1782 F15) — no more
    exec-string-surgery. Its ``main()`` is behind a ``__main__`` guard, so a
    spec-load runs only the definitions."""
    import importlib.util
    import pathlib

    c1_path = pathlib.Path(__file__).resolve().parent / "rsi_c1_calibration.py"
    spec = importlib.util.spec_from_file_location("rsi_c1_calibration", c1_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> None:
    out = sys.argv[1] if len(sys.argv) > 1 else "data/rsi_geometry.npz"
    # reuse the measured fit machinery from the C1 instrument
    mod = _load_c1_module()

    db = SibylDatabase.from_env()
    rows = db.fetch_all_dicts(
        """
        SELECT event_ticker, predicted_at, contract_id, predicted_prob,
               outcome, settled_at, strike_type, floor_strike, cap_strike
        FROM alpha_event_ledger
        WHERE domain = 'crypto' AND settled_at IS NOT NULL
          AND model_id = 'crypto_v16b'
          AND COALESCE(is_backtest, false) = false
          AND COALESCE(quarantined, false) = false
          AND predicted_prob IS NOT NULL
        """
    )
    events: dict = defaultdict(lambda: defaultdict(dict))
    settle: dict = {}
    for r in rows:
        events[r["event_ticker"]][r["predicted_at"]][r["contract_id"]] = r
        settle[r["event_ticker"]] = r["settled_at"]

    ladders, realized, days, assets = [], [], [], []
    mus, sigmas, lo_edges, hi_edges = [], [], [], []
    import math

    voided: dict[str, int] = defaultdict(int)
    for ev, ticks in sorted(events.items()):
        asset = mod.asset_of(ev)
        if asset is None:
            voided["no_asset"] += 1
            continue
        tick = max(ticks, key=lambda tk: (len(ticks[tk]), tk))
        snap = list(ticks[tick].values())
        if len(snap) < 4:
            voided["thin_ladder"] += 1
            continue

        def sort_key(r):
            st = (r["strike_type"] or "").lower()
            if st == "less":
                return -math.inf
            return float(r["floor_strike"] if r["floor_strike"] is not None else math.inf)

        snap.sort(key=sort_key)
        hit = [i for i, r in enumerate(snap) if r["outcome"]]
        if len(hit) != 1:
            voided["no_realized"] += 1
            continue

        def edges(r):
            st = (r["strike_type"] or "").lower()
            lo, hi = r["floor_strike"], r["cap_strike"]
            if st == "less":
                lo = None
            if st == "greater":
                hi = None
            return (lo, hi)

        brackets = [edges(r) for r in snap]
        probs = np.array([float(r["predicted_prob"]) for r in snap])
        tot = probs.sum()
        if tot <= 0:
            voided["degenerate"] += 1
            continue
        inc = probs / tot
        fit = mod.fit_lognormal(brackets, inc.tolist())
        if fit is None or fit[2] < 0.99:
            voided["bad_fit"] += 1
            continue
        lo = np.array(
            [math.log(b[0]) if b[0] is not None and b[0] > 0 else -np.inf for b in brackets]
        )
        hi = np.array(
            [math.log(b[1]) if b[1] is not None and b[1] > 0 else np.inf for b in brackets]
        )
        ladders.append(inc)
        realized.append(hit[0])
        days.append(settle[ev].date().isoformat())
        assets.append(asset)
        mus.append(fit[0])
        sigmas.append(fit[1])
        lo_edges.append(lo)
        hi_edges.append(hi)

    n = len(ladders)
    print(f"geometry: {n} events   voided: {dict(voided)}")
    np.savez_compressed(
        out,
        ladders=np.array(ladders, dtype=object),
        lo_edges=np.array(lo_edges, dtype=object),
        hi_edges=np.array(hi_edges, dtype=object),
        realized=np.array(realized),
        mus=np.array(mus),
        sigmas=np.array(sigmas),
        days=np.array(days),
        assets=np.array(assets),
        built_at_event_count=np.array([n]),
    )
    print(f"wrote {out}")


def load_geometry(path: str):
    """Load the artifact back into (EventBatch, FittedGeometry)."""
    from sibyl.research.rsi_experiment.gate import EventBatch
    from sibyl.research.rsi_experiment.generators import FittedGeometry

    z = np.load(path, allow_pickle=True)
    batch = EventBatch(
        ladders=list(z["ladders"]),
        realized=[int(x) for x in z["realized"]],
        days=[str(d) for d in z["days"]],
    )
    geom = FittedGeometry(
        mus=[float(x) for x in z["mus"]],
        sigmas=[float(x) for x in z["sigmas"]],
        lo_edges=list(z["lo_edges"]),
        hi_edges=list(z["hi_edges"]),
    )
    return batch, geom


if __name__ == "__main__":
    main()
