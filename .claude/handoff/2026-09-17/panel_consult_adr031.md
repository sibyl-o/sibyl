# ADR-031 premise consult — the panel refuted the draft's central ordering

`panel_consult`, 7 legs, `reasoning_effort=medium`, `gpt-6-astra`. 6 answered.
`[ERROR] DeepSeek (deepseek-v4-pro) HTTP 402: Insufficient Balance`

Asked on the PREMISE, not the prose: would the three proposed forms actually have caught each of
the five named defects; what class do all three miss; when does a partition identity hold
numerically while the system still scores the wrong event; what does timer-based operation
introduce that CI does not.

## Folded — form (1) was mis-ranked, and the reason matters

The draft called structural identities "strongest, because they need no external fetch and
survive a venue changing its parameters." Four legs refuted it independently.

> **Grok:** Form (1) is a **parser-consistency** check. It is useful for "we did not settle a
> ladder as nested thresholds." It does not certify "we settled **Kalshi's** event."

> **Kimi:** No fetch = no information. A check with zero external bits can only test internal
> coherence, never identification... Form (1) detects *not-a-probability-measure*. Most of the
> seven sweep findings were *wrong-measure* — and identities are invariant under exactly those.

> **OpenAI:** "Survives parameter changes" is particularly misleading: the invariant may survive
> precisely because it cannot detect the parameter change that invalidated your interpretation.

The identity is invariant under any bijection on the event space. Enumerated by the legs as
holding numerically while the wrong event is scored: wrong station; annual-revised vs monthly
CPI; home/away permutation; uniform off-by-one strike parse; uniform one-day date shift; venue
bits copied onto misparsed tickers; and a single-rung ledger where `sum==1` is a tautology.

GLM adds a boundary hazard: integer weather data makes ties routine, so "exactly 1" either
false-alarms on legitimate boundary hits or gains a tolerance — and the tolerance is where a
defect firing on 5% of days hides.

**Reordered by what each form can IDENTIFY, not by cost.**

## Folded — a whole class none of the forms can see (payoff, not event)

Unanimous across all six answering legs: the dropped-multiplier defect is silent under all three
forms. Partitions are scale-free, calibration is frequency-based, settled records carry outcomes
not P&L. GLM and Grok both name the same generalisation — wrong side routed, mis-booked fill
quantity, omitted fees, collateral mis-sizing.

Added as **form (1) account reconciliation**, promoted to first.

## Folded — the unexercised-branch class (Kimi, the sharpest single finding)

> Divergence confined to states of the world that have not yet occurred — the unexercised
> branches of the settlement rule. Fallbacks, voids, ties, halts, source substitutions,
> revisions-after-cutoff. All three forms are retrospective... A wrong branch with zero
> historical firings is invisible to every one of them, and it fires under stress, correlated
> across the whole book.

With a worked example now in both documents: primary station plus designated fallback, eleven
months green, then an ice storm. Countermeasure is a fixture per branch including never-fired
ones — not another statistic.

## Folded — the anchoring precondition

Several legs, same point: if the ledger's outcome is computed by the parser that priced the
contract, calibration measures us against us and the partition is satisfied by construction.
Now stated as a precondition governing all four forms, to be established per domain before any
check is written.

## Folded — CI + timer, not timer alone

> **Kimi:** "fail when the world moves, not when our code moves" is a false dichotomy — all seven
> defects entered through code moves. Pin venue-derived fixtures into CI so commits fail against
> frozen truth; run the timer to detect drift *from* that truth, where a drift alarm means
> "review the fixture," not "edit it quietly."

## Folded — the self-erasing check (Grok and GLM, independently)

Specific to this system's quarantine architecture, and not considered in the draft: a check that
writes `quarantined` is read back through `AND NOT COALESCE(quarantined,FALSE)` by every reader
**including its own next run**, so it goes green by erasing its own evidence over a history that
is still poisoned. Checks are now specified read-only, reading WITH flagged rows visible.

## Folded — three states, and the dead-man's switch

Green on an empty sample, a failed fetch or an off-season domain converts "unknown" into
"verified". Now pass / fail / insufficient-or-stale, with coverage and distinct-contract counts,
and absence-of-run alarming on its own.

## The line worth keeping

> **Grok:** A permanently green form (1) on **our** ladders plus a form (2) that calibrates **us
> against us**, plus form (3) sampling only what the API still serves, plus quarantine that hides
> the rows that would fail. That is the original system: 34,000 tests, dozens of ratchets, ~500
> units, **all comparing code to code**, with a dashboard that says the world agreed.

## Not folded

Mistral's answer was thin and partly wrong — it claimed calibration bands would catch the
multiplier defect ("if P&L miscalibration skewed bands"), which the other five legs correctly
identify as impossible since calibration contains no magnitude. Third weak showing this week.

Mistral's Q2 answer — "the venue's settlement is semantically wrong" — is real but out of scope:
the venue's record is the contract we trade against, so its correctness is not ours to assert.
