# control_1n freeze RCA + M2 evaluability ruling (2026-08-01)

**Status:** Evidence record for the ADR-027 Phase-2 campaign decision. Written under the
D10 rule: every claim below cites the query/file and timestamp that checked it.

## Summary

The Family-A control (`control_1n`) has been frozen at 2026-07-16 not because a member
series *stalled*, but because a member's NAV went — and stayed — **negative**, and the
returns derivation correctly refuses to divide by a non-positive base. The freeze is a
consequence of the campaign's own accounting design (sleeve base vs engine sizing
mismatch), is not repairable by any honest backfill, and renders **M2 structurally
unreachable on this campaign**.

## Mechanism, each link verified

1. `data/sleeves/history_butterfly.jsonl` (read 2026-08-01 ~15:30Z on gmk) holds a
   **complete** NAV history 2026-07-08 → 2026-07-31 (18 rows, no gaps). The series is
   NOT stalled. NAV crossed zero on **2026-07-16** (`-665,700c`) and has been negative
   on every subsequent row (07-31: `-905,750c`).
2. `src/sibyl/trading/sleeves/returns_writer.py::write_returns_jsonl` emits a return
   only when `prev > 0` — comment: *"never divide by a non-positive NAV."* Correct
   arithmetic; a fractional return on a negative base is undefined. Butterfly's
   returns series therefore ends at 2026-07-16 and emits nothing after.
3. `scripts/write_options_sleeve_returns.py::compute_control_1n` (line 110) takes the
   **date-intersection across every member series** — documented pre-registered
   semantics ("a withheld day anywhere is withheld for the control too"). With
   butterfly emitting nothing past 07-16, the control froze there. `control_1n.jsonl`
   = 6 rows, last 2026-07-16 (gmk, verified 2026-08-01).
4. **Root-root cause — the base/sizing mismatch:** butterfly's checkpoint
   (`data/sleeves/options_butterfly.json`) shows `cash_cents = -3,988,600` (−$39,886)
   against the manifest's **$10,000 measurement base** — the dx engine sized orders
   against the shared ~$100k Alpaca account, not the sleeve base. The logged
   "drawdown 357.9% of base" (sibyl-options-sleeves journal, 07-31 18:15 EDT) is
   arithmetically faithful and economically meaningless: the denominator never
   described the exposure. This resolves the board-#49 "implausible drawdown" caveat —
   the accounting is internally consistent; the *base convention* was fictional.
5. **Second, independent wall (from 08-01):** both traded sleeves hold contracts that
   expired 2026-07-31 (gamma_scalp: `AAPL260731C00310000` — journal: "EXPIRED
   2026-07-31 — intrinsic settlement not implemented; sleeve withheld"; butterfly:
   `ABBV260731P00250000/-260000`). Until intrinsic-at-expiry settlement is
   implemented, both sleeves are unmarkable and withhold daily regardless of NAV sign.
   (Butterfly's 08-01 07:41 failure was additionally an httpx connection error — the
   run fired inside the boot's DNS-recovery window.)

## Ruling (prereg §4 / ADR-026 M2)

- **No reconstruction question arises.** The plan's contemplated "reconstructed gap
  rows" do not exist as a concept here: the NAV history is complete; the returns are
  *mathematically undefined* on a ≤0 base. There is nothing honest to backfill.
- **M2 cannot be met on this campaign.** The control's intersection can only advance
  if butterfly's NAV returns positive (it would need its 32 AAPL 2026-08-07 $310 puts
  to roughly double before expiry — a lottery, not a plan) — and family membership is
  pre-registration-frozen, so the member cannot be dropped without redefining the
  yardstick mid-campaign.
- **Consequence for the Aug-19 look:** every Family-A sleeve verdict is non-evaluable
  under the §4 floor and will remain so. The campaign is non-evaluable **by its own
  pre-registered construction** — ⚠️ **RETRACTED 2026-08-17:** this line originally
  read "the §8 data-quality termination path is the honest disposition". No such path
  exists. The frozen protocol contains the string `terminat` zero times; its §8 is
  fix-forward plus a §9-moved LOOK DATE; its §5 enumerates exactly three branches
  (VALIDATED / FALSIFIED / CONTINUATION), and the 2026-08-19 look reads CONTINUATION /
  C-d. This sentence propagated into docs/ROADMAP.md, the M2 gate narrative and a
  7-leg panel consult before anyone re-read the source. The honest
  disposition, and the only remaining Phase-2 question is the dx producer
  (rebuild vs subtract), not the campaign.
- The `compute_control_1n` intersection semantics and `write_returns_jsonl`'s
  non-positive-NAV refusal are both **correct and untouched** — per the standing
  decision, the yardstick is never redefined mid-campaign.

## Carry-forwards for the successor campaign design

1. **Sleeve base must equal actual sizing capital** (or sizing must be clamped to the
   base): a measurement base that exposure can exceed 4× produces negative NAV and
   silently destroys the return series. Make `NAV > 0` a monitored invariant with a
   consumer, not an implicit assumption.
2. **Intrinsic-at-expiry settlement** for sleeve marks (the "not implemented" branch in
   `options_sleeve.mark_sleeve`) is a precondition for any options campaign — an
   expired contract must settle deterministically, not wedge the sleeve.
3. **Producer-death auto-flag**: producer dead > N days ⇒ automatically FLAG the
   campaign for a §8 ruling and halt further measurement claims — termination
   itself stays a human decision (a reboot can mimic producer death, and §8 is
   irreversible; panel amendment 2026-08-01).
4. A dead-producer check (zero mark-delta + zero orders over N days) belongs in
   measurement-health so "green" attests liveness, not just accrual.
