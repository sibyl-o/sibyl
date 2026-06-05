# Festina OCaml `--shadow → --live` flip (O1-OP-1)

The promotion step that `festina_ocaml_shadow_soak.md` defers. It turns the
running shadow soak into a real contribution to the **live** Festina conviction
composite. This is an **operator action on gmk**, gated on the soak — it is
deliberately *not* a code change (ADR-005: shadow→live capital routing requires
explicit operator sign-off, never auto-promotion).

## What's already true (no action needed)

- The OCaml writers ship and run on gmk (`sibyl-dx-festina-writer.timer`,
  `-enable-bates` on); the realized-variance / realized-tail feeders and
  `spot_prices` service are live and fresh.
- The Python consumer runs `--live` against the **real** OCaml IPC artifacts
  (`score-ocaml-* --live`), and now warns loudly on a missing/stale pipe.
- The three OCaml sources carry **non-zero** weight in `DEFAULT_WEIGHTS`
  (`vol_term 0.05`, `vrp 0.05`, `stress_headroom 0.10` = 20% of the composite).
- gmk is in **`FESTINA_OCAML_MODE=--shadow`**: the scored output is archived to
  `data/festina_shadow/` and the live composite is untouched. The flip below is
  the only remaining lever.

## Pre-flip gate (review before flipping)

Do NOT flip until all hold:

1. **≥ 14 daily soak cycles** accumulated:
   ```bash
   ssh gmk
   wc -l /home/sibyl/sibyl/data/festina_shadow/conviction_deltas.jsonl
   ```
2. **OCaml magnitudes are sane** (right sign, not pinned at the proxy guard
   `|·|=1.0`), per `festina_ocaml_shadow_soak.md` Step 2.
3. **Verdict-change rate is plausible** (a tiny fraction of names flip
   HOLD/WATCH/TRIM/EXIT — neither 0% "no signal" nor a flood):
   ```bash
   jq -c 'select(.verdict_changed == true)' \
      /home/sibyl/sibyl/data/festina_shadow/conviction_deltas.jsonl | wc -l
   ```
4. **No staleness warnings** in the scorer journal:
   ```bash
   journalctl --user -u sibyl-festina-ocaml-scoring.service --since "-14 days" \
     | grep -Ei 'festina_ocaml_artifact_(missing|stale)' || echo "clean"
   ```
   (Any hit means the writer/timer dropped out during the soak — fix that and
   restart the soak clock; a stale pipe contaminates the deltas.)

If the soak shows **no signal** (deltas ≈ 0, no verdict changes), do not flip —
either keep soaking or demote and open a ticket; the OCaml triad isn't earning
its 20%.

## The flip

```bash
ssh gmk
# Atomic edit (avoid the partial-write window of a manual sed-in-place):
sudo sed -i 's/^FESTINA_OCAML_MODE=.*/FESTINA_OCAML_MODE=--live/' /etc/sibyl/env
sudo grep FESTINA_OCAML_MODE /etc/sibyl/env   # expect: FESTINA_OCAML_MODE=--live

# One immediate cycle to confirm the live path writes real scores.
sudo systemctl start sibyl-festina-ocaml-scoring.service
journalctl --no-pager -u sibyl-festina-ocaml-scoring.service -n 40
# Expect: scores written to data/festina/{vol_term,vrp,stress_headroom}.json
#         (NOT data/festina_shadow/), and NO 'artifact MISSING/STALE' warning.
```

In `--live` the scorer writes `data/festina/{source}.json`, which the three
`Ocaml*Source(FileBackedSource)` adapters read into the composite at their
configured weights — so the OCaml triad now contributes 20% of conviction.

## Optional weight retune

`DEFAULT_WEIGHTS` ships the triad at 0.05/0.05/0.10. To change the contribution,
edit `src/sibyl/trading/festina/__init__.py:DEFAULT_WEIGHTS` (a code PR, the
other sources re-normalize proportionally) — do this only with soak evidence
that a different weight improves the composite. The env flip alone activates the
current 20%.

## Verify (post-flip)

```bash
# Live artifacts fresh (< ~26h) and non-empty:
for s in vol_term vrp stress_headroom; do
  echo "$s:"; jq '.as_of, (.scores | length)' \
    /home/sibyl/sibyl/data/festina/$s.json
done
# Dashboard: the Festina conviction panel should show the OCaml sources
# contributing (non-zero by_source entries for vol_term/vrp/stress_headroom).
```

## Rollback

```bash
ssh gmk
sudo sed -i 's/^FESTINA_OCAML_MODE=.*/FESTINA_OCAML_MODE=--shadow/' /etc/sibyl/env
sudo systemctl start sibyl-festina-ocaml-scoring.service
```
Back to shadow (composite untouched) within one cycle. No code revert needed —
the mode is purely an env switch.

## Cross-references

- Soak instrument + daily inspection: `festina_ocaml_shadow_soak.md`
- Bates stress path soak: `es_bates_shadow_soak.md`
- TODO tracker item: **O1-OP-1**
