# The equities measurement chain (VS-20's inputs) — state as of 2026-09-06

Three surfaces feed **TODOS VS-20**, which will re-arm a live trading halt floor as
`floor = reference − k·sd`. The asymmetry that governs every decision here: **a dispersion
measured too SMALL raises the floor and halts a healthy book.** Narrow is the dangerous
direction, and the series is append-only, so a wrong row is permanent.

## 1. The quarterly gate — `cli/equities_revalidate.py` (PR #2091, UNMERGED)

- It has **never produced a verdict**. `model_revalidations` holds exactly one row ever:
  tag `closeout_validation_20260510`, `new_ic = 0.1391` (retired basis), notes "row authored
  by Mac session for proof".
- Three independent live defects, all in the systemd unit:
  1. `ExecStart` invokes `sibyl revalidate-equities` — the real command is
     `sibyl equities revalidate`. Two of its three flags don't exist either.
  2. `%s` is the systemd **user-shell specifier**; the Slack payload rendered as
     `"/usr/bin/zsh Sibyl Equities revalidation /usr/bin/zsh on tag /usr/bin/zsh"`.
  3. **systemd consumes `$?`** (`?` is not a valid variable-name char; `$$` is the escape).
     `EXIT=$?` rendered as `EXIT=`, so every verdict — PASS/WARN/HALT/ADVISORY/BROKEN —
     reported to systemd as **exit 0** while Slack posted `:question: error`.
     Across all 274 user units on gmk this was the ONLY one putting `$?` in an ExecStart.
- **Read the RENDERED unit, never the file**: `systemctl --user show <unit> -p ExecStart`.
  `systemctl cat` prints the file and hides both rewrites.
- Live bands are **retired-basis 0.111 / 0.08** and stay so. A restatement to 0.0478/0.0394
  was written and WITHDRAWN: governance (no numeric band before VS-20 without an
  operator-signed prereg ID) and independently invalid — mis-scaled 7–10× (a within-run SE
  gating a between-run draw) and mis-CENTRED (0.0563 is the largest draw on record, ~1.8
  across-draw sd above the operational mean). Replay: **0 PASS of 9** either way.
- `SuccessExitStatus=0 3` — exit 3 blessed by operator 2026-09-05, because with retired bands
  it is the guaranteed quarterly outcome and a unit that fails on schedule teaches the
  operator to ignore failed units. Paid for by escalating 3 → 10 when the advisory's page
  fails. **Revisit when VS-20 lands** — the blessing is an artefact of the interim regime.

## 2. The draw series — `domains/equities/draw_series.py` (PR #2113, UNMERGED)

One contract, two writers: the harvester CLI walks disk, `EquitiesModelTrainer` appends live.
The contract lives in `src/` (not `scripts/`) because reimplementing an identity hash is how
two writers drift, and a drifted hash SPLITS one observation into two.

`append_live_row` does NOT build a row from in-memory metrics — it reads back the
`metadata.json` just written **through the same parser**, so the two writers are identical by
construction and the live path inherits every refusal free.

Refusals that matter (each was a live defect):
- `trained_on_retired_basis` — `models/equities_v7` carries the corrected basis stamp AND
  `artifact_trained_on_basis="per_ticker_phase"`. It is a RE-SCORE, contributes no retrain
  variance, and was locally the ONLY draw admitted.
- `no_measurement` — the trainer's sentinel (`rank_ic=0.0, n_periods=0`, written when no
  cross-section reached the 10-name floor) is a fabricated value at the mean: −18% on a
  3-draw sd.
- `superseded`, `rank_ic_invalid` (NaN serialises as a bare `NaN`, invalid JSON, permanent).

**`replicate_group` is a floor on the collapse, not a guarantee** — it is derived from the
measurement because the metadata carries no run id or replicate slot, so it collapses only
replicates that agree exactly. A replicate-aware trial writer is the real fix.

## 3. Measured on gmk, 2026-09-05 (the numbers VS-20 should use)

12 rows → **9 distinct observations**. Weeklies (n=5) sd **0.0369**; frozen-store seeds (n=3)
sd **0.0278**; quadrature **0.0462**. Operational mean of the 8 non-anchor draws: **−0.0028**.

The collapse rule, measured rather than asserted:

| basis | sd | −2σ floor | draws halting |
|---|---|---|---|
| 9 observations | 0.0462 | −0.0361 | 2 of 8 |
| 12 raw rows | 0.0266 | +0.0031 | 4 of 8 |

**The replicate bug would have doubled the halt rate.**

Excluded by design: v7 (+0.0474, a re-score) and the gate bar (0.0563, `ab_sharedcal/model_out`,
trained 2026-08-02 before #1644 added the basis stamp — prose-attested only, and at the path
named it matches no prefix, so it is never even a candidate).

Every admitted artifact classifies `native_retrain_unattested` — not one carries
`artifact_trained_on_basis`, so that label is load-bearing: native-ness is inferred from
absence, not attested. Only v7 carries the field, and it is refused.

## Gotchas worth keeping
- `data/equities/` is gitignored — the series lives only where it was run.
- The default series path must be **repo-anchored**: CWD-relative + `mkdir(parents=True)` means
  a trainer started elsewhere SUCCEEDS into an orphan file. A wrong-target success is invisible
  to a fail-soft contract.
- lightgbm is in the **`crypto-ml` extra**; the `domains` CI shard installs only `--extra dev`.
  A local venv synced richer than CI hides this. Use `pytest.importorskip`.

Related: `mem:handoff/session_handoff`, `mem:systems/flywheel_honesty_layer_adr023`.
