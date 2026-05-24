# ES Bates shadow soak (FU2 PR-3)

## What this is

`es_stress_headroom.json` is the ES-futures counterpart to `stress_headroom.json`.
The OCaml writer (`Festina_writer.write_es_stress_headroom`) feeds the same
Bates-vs-proxy machinery used for equity stress headroom, but consumes the
**ES vol surface** (`Es_surface.calibrate`) instead of the equities surface
(`Live_surface.calibrate_all`).

Per ADR-003 §"Phase 2 trigger" the downstream consumer is
`PortfolioOrchestrator`, which will read this artifact and bias the
`futures_share` allocation in `[0.20, 0.40]` (default 0.30). That wiring is
**PR-4.FU2** and is intentionally not yet shipped — this PR delivers the
producer side only.

## Why an env-flag gate

The writer is gated by `SIBYL_FESTINA_ES_BATES_ENABLED=1`. When the flag is
not set, the CLI skips the ES write step entirely; equity stress_headroom
output is unchanged.

The reason: the ES surface's Bates calibration shares the same machinery as
the equity path (validated under PR #357) but operates on a different
strike-density profile (ES options are sparser than SPY chains, and IBKR's
NaN-on-no-quote sentinel is unique to the FU2 fetcher). Even though the math
is identical, the **magnitude and sign** of the output need a side-by-side
soak against the existing equity proxy before any downstream code starts
gating on the value.

## Soak procedure

**Day 0 (deploy day)**: Land this PR and the FU2 substrate PR (#380). The
fetcher writes `/tmp/sibyl-dx/es_options_chain.json` every 5 minutes during
market hours via `sibyl-es-options-chain.timer`. The OCaml CLI ships with
the env gate **OFF** by default.

**Days 1-7 (flag OFF, journaling only)**: Each day's `sibyl-dx-festina-writer.timer`
fires at 22:15 ET and writes the three equity artifacts. The ES artifact is
NOT written. Operator runs by hand once per day:

```bash
ssh gmk
cd /home/sibyl/sibyl/ocaml
SIBYL_FESTINA_ES_BATES_ENABLED=1 ./_build/default/bin/main.exe festina-write \
  --ipc-base /tmp/sibyl-dx --enable-bates
cat /tmp/sibyl-dx/es_stress_headroom.json | jq '.scores'
cat /tmp/sibyl-dx/stress_headroom.json | jq '.scores'
```

Log the two `tail_headroom` values side-by-side. Acceptance criteria:

- Sign of ES headroom matches the equity-skew prediction (negative under
  the typical downside-skewed ES regime)
- Magnitude is within ~3x of the equity-side value (order-of-magnitude
  agreement is enough; the surfaces are not the same underlying)
- The Bates path consistently returns a value (not falling back to proxy
  due to fit failure or sparse chain)

**Day 7 (review)**: If all three criteria hold across 5+ trading days,
flip the env flag ON in the systemd unit:

```bash
ssh gmk
sudo systemctl edit --user sibyl-dx-festina-writer.service
# Add to [Service]:
#   Environment=SIBYL_FESTINA_ES_BATES_ENABLED=1
sudo systemctl daemon-reload
sudo systemctl restart --user sibyl-dx-festina-writer.timer
```

**Day 7+ (flag ON)**: The CLI writes `es_stress_headroom.json` daily. PR-4.FU2
work begins (`PortfolioOrchestrator` consumer).

## Rollback

Remove the `Environment=` line and reload. The next run skips the ES write;
existing `es_stress_headroom.json` becomes stale but doesn't break the
equity path (different files, atomic writes).

## Failure modes

| Symptom | Likely cause | Fix |
|---|---|---|
| CLI reports "ES surface unavailable" | `es_options_chain.json` missing or sparse | Check `sibyl-es-options-chain.timer` ran; IB Gateway connected |
| `es_stress_headroom.json` written but `scores: []` | SVI fit failed (too few IV points) | Check chain has ≥6 contracts with valid IV — usually means the IBKR market-data subscription is missing the FOP feed |
| ES headroom sign disagrees with equity sign for >2 consecutive days | Bates calibration unstable on ES surface | Revert to proxy path: unset env flag |
| Magnitude is 100x equity value | Strike-density issue or normalize_expiry not applied | Inspect raw chain — IBKR expiries should be YYYYMMDD; check `Es_surface.normalize_expiry` is hitting that path |
