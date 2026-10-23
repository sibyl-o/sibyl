"""Extract the committed G1 TRAIN cluster population (``clusters.json``) for the #2670
simulated-sd pin.

Source: the 2026-W43 weather packet's ``train.sqlite`` (packets_A, pr3_cycle1b), sha256
``b0f51acd8e70bfa8543f62942d61b5b952a25691f3d9b73118c3575e39600815`` (the same sandbox as
``../hunt_weather_w43``). Run::

    uv run python tests/unit/research/fixtures/hunt_g1_train_clusters/extract.py \
        .claude/handoff/2026-10-22/pr3_cycle1b/packets_A/2026-W43/weather/train.sqlite

The population is cycle-1 attempt-2's G1 (weather YES, ask 41-60c, 24 <= ttc_h < 48, the
catalog rule ``band_ttc_side``, size 1, ``size_unverified``) run through the harness's own
path, :func:`hunt_rules.rule_for` + :func:`hunt_weather.train_book` +
:func:`hunt._train_fills`: one ``[T_g, m_g]`` pair per cluster (net cents, settled
contracts), plus the settled fills' win count and ask sum (the matched p and price). The
sandbox is opened read-only; the sha is checked before anything is read.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from sibyl.research import hunt, hunt_rules, hunt_weather

SOURCE_SHA256 = "b0f51acd8e70bfa8543f62942d61b5b952a25691f3d9b73118c3575e39600815"
HERE = Path(__file__).resolve().parent
G1_SPEC = {
    "domain": "weather",
    "decision_time": {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120},
    "trade_rule": {"size": 1, "fill_mode": "size_unverified"},
    "signal": {
        "kind": "rule_ref",
        "rule_ref": "sibyl.research.hunt_rules:band_ttc_side",
        "params": {
            "side": "YES",
            "ask_lo_c": 41,
            "ask_hi_c": 60,
            "ttc_lo_h": 24,
            "ttc_hi_h": 48,
            "require_two_sided": False,
        },  # fmt: skip
    },
}


def main(src: str) -> int:
    path = Path(src)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != SOURCE_SHA256:
        print(f"refused: {path} sha256 {digest} is not {SOURCE_SHA256}", file=sys.stderr)
        return 2
    train, outcomes = hunt_weather.train_book(G1_SPEC, path)
    fills = hunt._train_fills(G1_SPEC, hunt_rules.rule_for(G1_SPEC), train)
    settled = [f for f in fills if outcomes.get(f.ticker) in hunt.SIDES]
    pnl = hunt.cluster_pnl(fills, outcomes, {})
    contracts = hunt.cluster_contracts(fills, outcomes)
    out = {
        "source_sha256": SOURCE_SHA256,
        "spec": G1_SPEC,
        "settled_fills": len(settled),
        "wins": sum(1 for f in settled if outcomes[f.ticker] == f.side),
        "ask_sum": sum(f.ask for f in settled),
        "clusters": sorted([pnl[c], contracts[c]] for c in contracts),
    }
    (HERE / "clusters.json").write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
    print(json.dumps({"clusters": len(out["clusters"]), "settled_fills": len(settled)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
