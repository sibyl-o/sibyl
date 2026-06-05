# Festina OCaml weight-soak runbook (O1 / ADR-002 W2)

The three OCaml-DX-derived sources (`vol_term`, `vrp`, `stress_headroom`)
now carry **non-zero** weight in `DEFAULT_WEIGHTS` (0.05 / 0.05 / 0.10 =
20% of the composite, post-PR #660 — the earlier `0.0` placeholder is
gone). The OCaml IPC writers (PR #160 / #162 / #167 / #171) emit fresh
artifacts daily. What gates their *live* contribution is the
`FESTINA_OCAML_MODE` env switch on gmk, NOT the weights: this runbook is
the **measurement instrument** (shadow mode), and
`festina_ocaml_live_flip.md` is the **cutover** (the `--shadow → --live`
flip, O1-OP-1).

## Overview

| Stage | Mode | Writes | Composite | Operator action |
|---|---|---|---|---|
| Pre-soak | `FESTINA_OCAML_MODE=--live` | `data/festina/{vol_term,vrp,stress_headroom}.json` | Reads them; weight 0.0 → no contribution | None — current default |
| **Soak** | `FESTINA_OCAML_MODE=--shadow` | `data/festina_shadow/{vol_term,vrp,stress_headroom}.json` + `data/festina_shadow/conviction_deltas.jsonl` | Production composite untouched | Flip env, watch deltas |
| Promote | `FESTINA_OCAML_MODE=--live` + weight bump | Same as pre-soak | Reads them; weight 0.05/0.05/0.10 → real contribution | Merge weight-bump PR |
| Demote | `FESTINA_OCAML_MODE=--shadow` | Same as soak | Same as pre-soak | If soak shows no signal |

The shadow mode is the **measurement instrument**. Each daily cycle
appends one row per ticker to `data/festina_shadow/conviction_deltas.jsonl`
with composite_prod, composite_shadow, verdict_prod, verdict_shadow, the
OCaml raw magnitudes, and the overrides under test.

## Step 1 — Flip gmk into shadow mode

```bash
ssh gmk
# Update /etc/sibyl/env atomically (sudo edit avoids the partial-write
# window that a manual sed could leave).
sudo sed -i 's/^FESTINA_OCAML_MODE=.*/FESTINA_OCAML_MODE=--shadow/' /etc/sibyl/env

# Verify the flip.
sudo grep FESTINA_OCAML_MODE /etc/sibyl/env
# Expected: FESTINA_OCAML_MODE=--shadow

# Trigger one immediate cycle so day-1 has a row.
sudo systemctl start sibyl-festina-ocaml-scoring.service
journalctl --no-pager -u sibyl-festina-ocaml-scoring.service -n 50
# Expected tail: "festina-shadow-emit: wrote N rows to .../conviction_deltas.jsonl
#                 (verdict_changed=K/N)"
```

The unit's `ExecStart` branches on the mode: `--shadow` routes the
artifact writes to `data/festina_shadow/` and runs
`scripts/festina_shadow_emit.py` to append deltas. Production
`data/festina/*.json` is untouched, so the production composite
continues to score with weight 0.0 on the OCaml triad.

## Step 2 — Daily inspection (light-touch)

```bash
ssh gmk
# How many cycles so far?
wc -l /home/sibyl/sibyl/data/festina_shadow/conviction_deltas.jsonl

# What fraction of rows changed verdict?
jq -c 'select(.verdict_changed == true)' \
   /home/sibyl/sibyl/data/festina_shadow/conviction_deltas.jsonl | wc -l

# Recent OCaml raw magnitude distribution (sanity check vs sign-convention).
tail -200 /home/sibyl/sibyl/data/festina_shadow/conviction_deltas.jsonl | \
   jq -c '{ticker, composite_delta, verdict_prod, verdict_shadow, ocaml_raw_magnitudes}' | \
   head -30
```

Soak signal we're looking for:

* **Real signal** — verdict changes concentrate on tickers where the
  OCaml raw magnitudes are large; composite deltas have a coherent sign
  across the universe; subsequent forward returns favour the shadow
  verdicts. Pattern: ~5-15% of cycles trigger a verdict shift.
* **Noise** — verdict changes scatter randomly across tickers; OCaml
  magnitudes are near zero on cycles that move verdicts; forward
  returns show no preference. Pattern: either ~0% or ~50% verdict
  shift rate (degenerate signs).

## Step 3 — After ~2 weeks (10+ daily cycles)

Stop the soak in one of three ways:

**(a) Bump weights — real signal**

Open a follow-up PR editing `src/sibyl/trading/festina/__init__.py`:

```python
DEFAULT_WEIGHTS: dict[str, float] = {
    "equities_v7": 0.16,        # was 0.20, scaled down × 0.80
    "accumulation": 0.16,       # was 0.20
    "dark_pool": 0.12,          # was 0.15
    "analyst": 0.104,           # was 0.13
    "options_flow": 0.088,      # was 0.11
    "fundamentals": 0.088,      # was 0.11
    "insider": 0.080,           # was 0.10
    "vol_term": 0.05,           # was 0.0
    "vrp": 0.05,                # was 0.0
    "stress_headroom": 0.10,    # was 0.0
}
```

These are exactly the weights `shadow_weights_from(DEFAULT_WEIGHTS,
DEFAULT_SHADOW_OVERRIDES)` produces — verify in a REPL before
committing. Flip gmk back to `--live`:

```bash
ssh gmk
sudo sed -i 's/^FESTINA_OCAML_MODE=.*/FESTINA_OCAML_MODE=--live/' /etc/sibyl/env
sudo systemctl restart sibyl-festina-ocaml-scoring.service
```

**(b) Demote — no signal**

Keep weights at 0.0 and revert the soak to silence. Leave `--shadow` on
indefinitely as cheap insurance (the daily cycle costs ~30s and writes
~1 MB/day of deltas).

**(c) Stage a smaller bump**

If deltas suggest the signal is there but weaker than the proposed
0.05/0.05/0.10, edit `DEFAULT_SHADOW_OVERRIDES` in
`src/sibyl/trading/festina/ocaml_shadow.py` and re-soak.

## Rollback

```bash
ssh gmk
sudo sed -i 's/^FESTINA_OCAML_MODE=.*/FESTINA_OCAML_MODE=--live/' /etc/sibyl/env
sudo systemctl restart sibyl-festina-ocaml-scoring.service
```

This reverts to the pre-soak state. `data/festina_shadow/` is preserved
for post-mortem inspection.

## Implementation references

- Pure math: `src/sibyl/trading/festina/ocaml_shadow.py`
- CLI orchestrator: `scripts/festina_shadow_emit.py`
- Systemd unit (mode-branching): `deploy/systemd/sibyl-festina-ocaml-scoring.service`
- Tests: `tests/unit/trading/test_festina_ocaml_shadow.py`
- Planning context: `~/.claude/plans/system-reminder-you-re-running-in-gentle-wirth.md` (2026-05-23 substrate-activation cascade, Track 2)
