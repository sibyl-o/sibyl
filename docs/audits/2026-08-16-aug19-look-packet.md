# 2026-08-19 look packet — prepared 2026-08-16 (NON-NORMATIVE)

Preparation for the frozen 2026-08-19 decision look. This file changes no rule,
threshold, family or booking convention; it derives what the **frozen protocol
as written** prescribes, and stages the evidence so the look can be executed
same-day. Rule changes happen only via §9 amendments in the protocol itself.

Written under the D10 rule: every claim cites the file and line that was read.

---

## 0. Headline correction — there is no "§8 termination path"

**The plan of record has been wrong, and this packet does not execute it.**

`docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md:58` states "the §8
data-quality termination path is the honest disposition", and that phrasing
propagated into `docs/ROADMAP.md` ("Path R = §8-terminate"), into the M2 gate
narrative, and into every downstream plan including an expert-panel consult on
2026-08-16 that ranked "prepare the §8 termination packet" as the week's top
priority.

Checked against the frozen text:

1. **The string `terminat` does not occur** anywhere in
   `docs/preregistration/2026-08-19-decision-protocol.md` or in any of its three
   `-amendment-0*.md` files. Verified by grep over all four.
2. **§8 is not a termination clause.** In full
   (`2026-08-19-decision-protocol.md:256-264`), §8 "Data-quality precondition"
   says a material defect in the accrued series is handled per ADR-023
   invariant 3 — *fix forward, never rewrite* — and that **"if the defect
   invalidates the accrued window, the LOOK DATE moves by §9 amendment rather
   than the data moving."** Its remedy is a moved date, not a terminated
   campaign.
3. **§5 enumerates exactly three outcome branches** (`:172-217`): **VALIDATED**,
   **FALSIFIED**, **CONTINUATION**. There is no fourth. A look cannot emit a
   verdict the protocol does not define.

Executing a "termination" on 2026-08-19 would therefore be applying a
disposition the pre-registration does not contain — which is the precise class
of post-hoc discretion the whole pre-registration exists to prevent, and which
this campaign's own log already refused once (`2026-08-19-campaign-log.md:24-30`,
the gamma_scalp dissent: "overriding a fired pre-registered trigger after
observing the recovery is exactly the post-hoc discretion pre-registration
exists to prevent").

---

## 1. What the frozen protocol prescribes for 2026-08-19

### Family-A membership at the look

Family A is frozen at 11 sleeves (§7, `:242-254`; "No other sleeve may be added
or removed before the first look"), and m = 11 is baked into Gate 1
(`:140-141`).

Two of the eleven are **kill-path falsified**: `butterfly` and `gamma_scalp`,
operator-executed 2026-07-17 (`2026-08-19-campaign-log.md:12-30`). Per the
protocol's own frozen rule, a pre-look-killed sleeve **keeps its Family-A slot
with its series through the kill date**.

The remaining nine are **non-evaluable**: `control_1n` is frozen at 6 rows
against the §4 evaluability floor of 30
(`docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md`), so no paired excess
can be computed for any member.

### The derived verdict: CONTINUATION, sub-branch C-d

- **VALIDATED** requires ≥1 sleeve passing Gate 1 **and** Gate 2 (`:185`).
  Impossible: a non-evaluable sleeve "**cannot** pass any gate" (`:133-134`).
- **FALSIFIED** requires **every** Family-A sleeve to meet the §4 falsification
  criterion, and states explicitly that "**Non-evaluable sleeves that have not
  been kill-path falsified block this branch (the verdict is then
  CONTINUATION** …)" (`:189-193`). Nine such sleeves exist.
- **CONTINUATION** — "everything else (the expected branch)" (`:203`), and the
  matching sub-branch is **C-d: non-evaluable — Continue; two consecutive
  non-evaluable looks trigger the §4 review obligation** (`:210`).

This also matches §5's own pre-declared expectation for this date:
"**Pre-declared expectation for 2026-08-19: CONTINUATION**" (`:174-175`).

### What C-d obliges, and when

§4 (`:135-138`): a sleeve non-evaluable **at two consecutive looks** is flagged
for mandatory operator review, and "a §9 amendment must then either grant it a
dated runway or move it to the kill path — it may not squat in the family
indefinitely."

2026-08-19 is the **first** look. The mandatory-review trigger therefore fires
at the **second** consecutive non-evaluable look (2026-09-19), not now.

---

## 2. Consequence for the successor campaign and for M2

**Nothing in the protocol starts a successor campaign, and nothing in it
requires waiting for one either.** The successor is not a protocol outcome; it
is new pre-registration. Two independent facts follow:

- A successor campaign needs a **§9 amendment** — append-only, dated, filed by a
  panel-reviewed PR, stating effective date and forward-only cutover, exact
  scope, the §-references it modifies for future looks (never retroactively),
  the panel-review record, and confirmation that no historical data or persisted
  look table is rewritten (`:266-272`).
- That amendment is **not gated on the 2026-08-19 look**. §9 amendments may be
  filed at any time; the two-look obligation makes one *mandatory* at 09-19, it
  does not make one *unavailable* before then.

**So the Aug-19 date is not the gate on M2 that the roadmap assumed.** The gate
is the §9 amendment plus the sizing fix. Filing the amendment earlier moves the
30-observation-day clock earlier, and waiting for 08-19 to "rule termination"
buys nothing because no such ruling exists to make.

⚠️ This does **not** license starting successor observations early or
back-dating them. Forward-only, from the amendment's stated effective date.

---

## 3. Evidence bundle for the look (already extant)

| Item | Location | Status |
|---|---|---|
| control_1n freeze RCA + mechanism, each link verified | `docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md` | complete |
| Kill executions for butterfly / gamma_scalp | `docs/preregistration/2026-08-19-campaign-log.md:12-30` | complete |
| Live row counts (`control_1n` = 6; 9 members at 27; 2 frozen) | measured on gmk 2026-08-16 | see §4 below |
| Non-binding risk limits (the missing half of the root cause) | #1859, fixed by #1863 | shipped |
| Base-vs-sizing design | #1860 | design only, not implemented |

### Live measurement, gmk, 2026-08-16

```
control_1n.jsonl            6      <- frozen 2026-07-16, §4 floor is 30
benchmark_putwrite.jsonl  585      <- RESERVED_NAMES yardstick, not a member
9 member sleeves           27      <- three rows short of the floor
ocaml_gamma_scalp.jsonl    16      <- frozen at kill
ocaml_butterfly.jsonl       7      <- frozen at kill
```

Note the nine live members are at **27 of 30** rows. Their own floor is nearly
met; it is the *control* that is frozen, and the control is a date-intersection
across all members, so a single frozen member freezes it for everyone.

---

## 4. Recommended sequence (no protocol change required for steps 1-3)

1. **Correct the record.** Amend the RCA's "§8 termination path" phrasing and
   `docs/ROADMAP.md`'s "Path R = §8-terminate" to what the protocol actually
   provides. Non-normative documents, ordinary PR.
2. **Execute the 2026-08-19 look as CONTINUATION / C-d**, persisting the full
   look table §5 requires (raw p both directions, BH-adjusted p both
   directions, DSR, PSR-diagnostic, n, evaluability) so 09-19 compares against
   a fixed record. For non-evaluable sleeves the honest table records
   `degenerate/NA`, not an imputed value.
3. **Log it in the campaign log**, append-only, as an observation.
4. **Draft the §9 amendment establishing the successor campaign** — the only
   step that actually moves M2, and the one worth doing first. It must carry a
   corrected sizing basis (per-sleeve measurement base that exposure cannot
   exceed, #1860) and a control construction whose intersection cannot be
   frozen by one dead member, since that is the defect that voided this
   campaign. Panel-reviewed PR, forward-only, no historical rewrite.

---

## 5. What this packet deliberately does NOT do

- It does not terminate, exclude, or re-scope any Family-A sleeve.
- It does not move the 2026-08-19 look date (§8 permits that only for a defect
  invalidating the accrued window, and it requires a §9 amendment to do it).
- It does not alter m = 11, family membership, any gate, or any threshold.
- It does not start, back-date, or pre-accrue any successor observation.
