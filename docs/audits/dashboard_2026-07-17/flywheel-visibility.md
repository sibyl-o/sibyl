I have what I need. Here is the report.

---

# Flywheel Visibility: Re-test of the 2026-07-10 "Nobody Looks At It" Claim

## 1. The headline claim is now mostly WRONG — and that is the good news

The 2026-07-10 audit's central finding was that 4 of 6 measurement surfaces had zero frontend consumers. Re-grepping the entire frontend at `9d021b84`:

| Surface | 2026-07-10 | Today | Consumer | Real or decorative? |
|---|---|---|---|---|
| `/crypto-flywheel` | NOWHERE | **consumed** | `pulse.html:279` | Real (funnel) — but its honesty guard is dead, below |
| `/paired-vs-control` | NOWHERE | **consumed** | `pulse.html:281` | **Real and prereg-legal** — best panel on the dashboard |
| `/kill-recommendations` | NOWHERE | **consumed** | `pulse.html:280` | Real |
| `/pnl/by-sleeve` | NOWHERE | **STILL DARK** | none | Correctly dark — see §4 |
| `/rolling-ic` | THIN | consumed | `pulse.html:277`, `alpha-health.html:222` | Real |
| `/measurement-health` | THIN | consumed | `pulse.html:278`, `paper-soak.html:217`, `live.html:433` | Real |

"Sleeve" now appears 5 times in the frontend (`pulse.html:163,168,171,189,257`), all in the flywheel strip. **Wave 0-3 substantially delivered the audit's core demand.** The falsification bar is the proof: `pulse.html:186-190` renders `published`, `n_obs`, and a `rail(maxObs, floor)` and *deliberately never touches* `delta_mean`, `ci_low`, or `p_value` — accrual and maturity without interim estimates. That is exactly the prereg-legal form the constraint demands, already shipped. Rendered: `"0 / 11 published"`, `"furthest sleeve 5/30 obs · first p-values ~2026-08-19 · not yet load-bearing"`.

**A correction to the brief:** I was told "the writer currently nulls delta/bh_sig below the floor — this is CORRECT, do not fix." That is half right. The writer nulls *only* `q_value`/`bh_significant` (`write_options_sleeve_returns.py:199-205`). `delta_mean`, `ci_low`, `ci_high` and `p_value` **are served at `n_obs=5`** — verified in `api/paired-vs-control.json`: `ocaml_gamma_scalp` ships `delta_mean: 1.3535, p_value: 0.234, n_obs: 5`. This is *intentional and prereg-compliant* — the writer's own docstring (`:148-149`) says "Entries below the 30-obs floor are RECORDED with published=false — the number exists, the claim doesn't." Recording ≠ publishing. **But note where the invariant lives:** the endpoint hands interim estimates to any caller, and the only thing preventing a prereg violation is the discipline of one renderer. The invariant is enforced at the last possible layer, by convention. Don't "fix" the writer — but any new panel touching this endpoint needs review against ADR-023 invariant 5.

## 2. The real finding: the dashboard sees the kills. The decision artifact cannot.

This is what the per-page fan-out structurally could not see, because it spans the dashboard and the Aug-19 decision pipeline.

`scripts/generate_decision_look.py:413-426`:

```python
for stem, entry in (payload.get("strategies") or {}).items():
    states[stem] = bool(entry.get("kill") or entry.get("recommend_kill"))
```

The artifact it reads has **no `strategies` key**. `write_options_sleeve_returns.py:495-498` emits `{"generated_at", "as_of", "verdicts": [...]}` — a **list** under `verdicts`. The portal route confirms the on-disk shape is the API shape (`portal_routes.py:5984`: `return {"status": "ok", **payload}` — no reshape).

I executed the real function against the real production artifact:

```
top-level keys : ['generated_at', 'as_of', 'verdicts']
tripped sleeves: ['butterfly', 'gamma_scalp']
_load_kill_states(real artifact) -> {}
payload.get("strategies") -> None
=> kill path yields 0 states while 2 sleeves have actually tripped
```

**Three independent breaks, any one of which is fatal:**
1. Key: `strategies` vs actual `verdicts`
2. Shape: `.items()` on a dict vs an actual list
3. Field: `kill`/`recommend_kill` vs actual `kill_recommended`

And a fourth that would survive fixing all three: `sleeve_stem()` (`:61-64`) returns `ocaml_butterfly` for OCaml runners, while the kill artifact keys on bare `butterfly`. Raw key intersection between the two artifacts is **empty** (verified). Fixing the parse alone still yields zero joins.

**Why it matters, per the prereg:** `r.killed` is permanently `False`, so `apply_gates_and_branches` (`:186-191`) can never take the kill path. The comment at `:188-190` — *"a killed sleeve can never validate the campaign, checked before the gates"* — describes a protection that does not execute. A sleeve that gave back 121.8% of its base could clear Gate 1 + Gate 2 and be branded **VALIDATED**. Simultaneously, §5 (`:212-220`) biases toward CONTINUATION because tripped sleeves stay in `blockers`. Both directions are wrong; the VALIDATED one is dangerous.

**Why it's green:** `grep _load_kill_states tests/` returns **nothing**. The look tests exercise the kill path by constructing `_row("s1", ..., killed=True)` directly (`test_generate_decision_look.py:79,86,94`) — they test the branch *logic*, which is correct, and never the artifact *parsing*, which is broken. The unit boundary is drawn one inch inside the bug. The suite is fully green and the kill path is fully dead.

The fail-soft docstring — *"Fail-soft to no kills (a missing file must not fabricate a kill)"* — converts a schema mismatch into a silent, plausible-looking zero. This is the same class as the `dashboard_visual_audit.py` swallowed exception and the "filters returning success for dropped input" lesson in memory: **verified-looking silence.**

This must be fixed before 2026-08-19. It is the only finding here with a hard deadline.

## 3. Two panels, one strip, unjoinable — 10 vs 11 sleeves

Look at the screenshot: `"2 kills / of 10 sleeves · butterfly, gamma_scalp"` sits directly beside `"0 / 11 published"`. Same strip, same word "sleeve", different denominators, **zero raw key overlap** (`butterfly` vs `ocaml_butterfly`). The 11th is `vrp_harvest_paper` — present in the falsification family, absent from the kill board entirely.

An operator cannot answer "is the killed butterfly one of the 11?" from this screen. More seriously: prereg `:137` forbids a sleeve squatting in a family slot, and `:162-169` makes the kill path the *only* falsification route for a non-evaluable sleeve. If `vrp_harvest_paper` is in Family A and has no kill evaluation, it can neither reach n=30 nor be kill-falsified — a permanent CONTINUATION blocker. **I could not determine from the frozen evidence whether `vrp_harvest_paper` is a Family-A manifest row**; that requires the manifest, which isn't in the captured payloads. It should be checked. If it is, that is a second decision-blocking defect.

## 4. `/pnl/by-sleeve` is dark for a *good* reason — and the audit's metric was confounded

The endpoint returns `{"status": "not_tracked", "detail": "No PnL attribution artifact yet..."}`. `PnLAttributor.attribute_trade` has **zero production callers** — grep finds only its own module and the route's error string. Building a consumer would render `not_tracked` forever. **Do not wire this.** Either give it a writer or retire it; a frontend consumer is the wrong end of the problem.

Worth flagging: **"sleeve" is overloaded across two unrelated systems.** `/pnl/by-sleeve` means asset-class book buckets (equities/futures/commodity/fx/options-overlay, `portal_routes.py:6861-6862`). ADR-023 sleeves mean per-strategy options arms (butterfly, gamma_scalp). The 2026-07-10 audit's "the word sleeve appears 0 times in the frontend" silently merged them, which is why one line item resolved to "shipped" and the other to "should never ship." Any Wave-4 IA work should rename one of these.

## 5. The honest-money band is defeated by the chrome two inches above it

The Pulse band shipped verbatim and correctly: `$786.0k` paper (ghosted) / `$194.8k` live / `$0` live-confirmed alpha. But `index.html:47-48` — **global chrome on all 23 pages** — renders `NAV $980.7k` and `Day P&L +$9.7k` from `total_nav_cents`.

The arithmetic is an exact identity:

```
paper_equity_cents  78,596,445
live_cash+value     19,477,373
                   ------------
sum                 98,073,818  == total_nav_cents (topbar) -> $980.7k
```

**The topbar renders the precise blend the band exists to abolish, on the same screen, in a sticky header, above every page.** 80.1% of that $980.7k is simulated paper. Folding in the controller's established finding that ~$171.0k of the "real capital" tile is Alpaca paper, actual real capital is ~$23.8k — **2.4% of the headline number**. And `Day P&L +$9.7k` is the number that reads as *performance* — it is overwhelmingly simulated.

Grade on quick-win #01: not "half-done." **Contradicted.** A page-scoped fix cannot win against global chrome; this is why only a cross-cutting pass sees it.

## 6. Where the shipped honesty guard is dead code

Already a survivor in the merged findings, but I can now put a number on it. `pulse.html:150-151` guards against degenerate challenger IC with `Math.max(ics) - Math.min(ics) < 1e-9`. Actual production ICs:

```
[0.805743, 0.804727, 0.805560, 0.805538, 0.805612]
max-min = 1.0167e-3   >>   1e-9   -> caveat NEVER fires
```

So the page renders the reassuring else-branch instead: `"the loop is flowing (throughput, not alpha)"`. The tolerance was written for exact float equality; the data is near-equal-but-not-exact. Separately — **a crypto IC of 0.8056 is not a real IC.** The canonical production equities model runs Rank IC 0.139. Five models agreeing to the 3rd decimal at 0.805 is a scoring artifact, and it is precisely what the dead caveat was built to disclose. Fix: replace the absolute epsilon with a relative spread test (e.g. `(max-min)/max < 1e-2`), which fires on this payload.

## 7. What ships before Aug-19 vs after

**Before Aug-19 (must):**
1. **Fix `_load_kill_states`** — parse `verdicts` (list), read `kill_recommended`, and map bare→`ocaml_`-prefixed stems via `sleeve_stem()`. Add a test that feeds it a *real* artifact, not a hand-built dict. This is a decision-integrity bug with a hard deadline, not a dashboard bug.
2. **Determine whether `vrp_harvest_paper` is Family A.** If yes, it needs a kill evaluation or an explicit non-membership record, or it permanently blocks FALSIFIED.
3. **Fix the degenerate-IC epsilon** — a one-line change that restores a disclosure the team already decided to make.

**Before Aug-19 (should, low risk):**
4. **Un-blend the topbar.** Prereg-neutral (no sleeve stats involved). Replace `NAV $980.7k` with the live figure, or label it `NAV (blended, 80% paper)`. The band's whole argument is that the blend is dishonest; the chrome shouldn't keep printing it.
5. **Reconcile the two sleeve panels** onto one key namespace and one denominator.

**Must wait until Aug-19:** anything rendering `delta_mean`/`ci_low`/`p_value`/`q_value` from `/paired-vs-control`. The forest plot the 2026-07-10 audit asked for is **not legal today** and the current accrual rail is its correct pre-look form. Tension resolved honestly: the audit asked for the wrong artifact; Wave 0-3 shipped the right one.

**Never (as scoped):** a `/pnl/by-sleeve` consumer. Fix the writer or retire the route.

## What I could not determine

- Whether `vrp_harvest_paper` is a Family-A manifest row (manifest not in frozen evidence).
- Whether the 2026-07-15 `kill_recommendations.json` on gmk is byte-identical to the API capture — I inferred the on-disk shape from `portal_routes.py:5984`'s no-reshape passthrough plus the writer at `:495-498`. The inference is tight, but I did not read the file on disk (no-ssh constraint).
- Whether `generate_decision_look.py` has ever been run against a real kill artifact in production. If it has, its output has silently recorded zero kills — worth checking any existing `decision_look_*.json` for a `killed: true` row. I predict there are none.