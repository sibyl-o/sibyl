# OCaml/R Expansion Audit — Execution Progress (2026-06-20)

Companion to `mem:systems/ocaml_r_alpha_expansion_audit_2026-06-20` (findings) and
`docs/audits/ocaml_r_expansion_audit.md` (#1029, the plan). PR-per-chunk; each verified base
truth before coding, TDD, full gating (`just pre-push` / `dune test`).

## DONE — 6 code PRs + 1 docs, all merge-ready (open)
- **PR-1 #1029** — docs: audit + todolist.
- **PR-2 #1030** — feat(festina): emit per-name uncertainty widths from v7 scorer. Lit the dark
  uncertainty column (audit mislocated gap at the reader; it was the producer). EWMA realized-vol width.
  Footgun caught: tz-aware as_of vs tz-naive store dates.
- **PR-4 #1031** — feat(festina): tail-inflated covariance (lights monitoring/tail_dependence, 0 callers).
  Lower-tail (co-crash) λ_L not audit's λ_U; PSD-repaired; κ=0 byte-identical; dark via SIBYL_FESTINA_TAIL_KAPPA.
- **PR-3 #1033** — fix(ocaml): true net-Greeks gate input for the iron condor. Real BS net-greeks replace
  count×constant feeding the live gate (ADR-012 deep hedger inherits it). Footgun: |gamma| not monotone in
  spot for a condor (wings cap it) — assert delta. Scope IC only (vrp/gamma_scalp follow-up).
- **PR-8 #1034** — feat(nhl): wire orphaned XGoalsCalculator into the extractor. PIT-safe, supplementary,
  non-breaking. Footgun: audit said nhl/extractor.py; real path features/extractor.py. (skill_xgoals follow-up.)
- **PR-6 #1035** — feat(flywheel): OCaml paper returns-tap (stateful equity accumulator). DEEPER FIX (per
  operator steer) not a mirror: OCaml checkpoint is a snapshot, so accumulate equity history → derive returns;
  reset-aware (cycle_count segmentation). + script + sibyl-ocaml-returns-writer.{service,timer}.

## REMAINING — surfaced with honest judgment, NOT mechanically built (per "meaningful not path-of-least-resistance")
- **PR-7 r_strategy_runner — DEFER.** Adapter for R continuous-PnL strategies that DON'T EXIST yet. Hollow
  infra w/ no consumer (audit: justified "only if 2-3 future R overlays"). Build WITH a real R strategy
  (e.g. Johansen-VECM sleeve), not before.
- **PR-5 regime gross-scaling — backtest-first, likely flat.** Base truth: regime_sizing.py is a VIX step-fn
  for TACTICAL sleeves, not Festina (audit conflated). Real work = dark Stan equities_sector_regime probs →
  Festina gross knob. Same family as γ (backtested to 0, #1024) under the binding cap. Do only if an offline
  FestinaIC backtest first shows it's not flat.
- **PR-9 MLB Statcast NA — real bug, locally-unverifiable.** whiff/sprint/chase hardcoded NA → always-NaN
  feature. Fix = R pitch-level statcast_search pull + MLB v2 retrain; can't verify NaN→real locally (no
  Statcast data, R/gmk-lib risk). MLB also off the strategic path. Do when R+data available to validate.

## THE REAL HIGH-VALUE NEXT STEP (operator-gated, needs sign-off)
ADR-020 live-routing — the actual binding constraint (everything above is paper / earns $0 until it lands).
Touches REAL $ → not executed autonomously. See `mem:project_soak_prep_4items_2026-06-20`.

## Working notes
- Commit form that passes the primary-checkout guard: `git -C /literal/worktree/path commit -F <file>`.
  Push + `gh pr create --head <branch>` from inside the worktree.
- Worktrees on disk (tear down after merge): ../sibyl-{ocaml-r-audit-docs,festina-uncertainty,
  festina-tail-sigma,ocaml-ic-net-greeks,nhl-xgoals-wiring,ocaml-returns-tap}.
