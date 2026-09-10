# Adjudication — PR #2168 panel round 1 (7/7 legs) — 2026-09-10 ~05:00 EDT

Raw legs: `panel_raw_pr2168.md`. Method per `feedback_panel_review_before_merge`: each finding checked against SOURCE, both directions, before accept/decline. Source checks run: `rg -l 'def _get_device' src/sibyl/` (6 files); `ls -d src/sibyl/exchanges/*/ | wc -l` (10 entries); `rg -n "def test.*basis" tests/unit/domains/equities/test_draw_series_live_hook.py` (`test_the_trainer_basis_constant_matches_the_series_gate`, line 202); `sed -n 176,192p scripts/sync_stats.py` (regex substitution is match-scoped, not line-scoped).

| # | Finding | Legs | Source check | Ruling |
|---|---|---|---|---|
| 1 | `sibyl doctor state` named as ONLY oracle; command not on `main`; untagged; non-actionable | 7/7 | manifest item + `gh api` 404 on the sibling branch at review time | **ACCEPT.** Row rewritten: today's real sources first, planned command tagged `[UNVERIFIED — branch named]`. Observed bullet no longer leads with it. |
| 2 | Deep-hedger "no production weights ship until gate passes" demoted to on-demand | OpenAI | `OPERATING_CONTEXT.md:32` carries it; new `CLAUDE.md` did not | **ACCEPT.** One sentence restored under a renamed "Enforced orderings and fail-closed gates". |
| 3 | Legacy-0.08 revisit-trigger prohibition demoted | OpenAI | `OPERATING_CONTEXT.md:34`; new equities section said "pre-ADR-028 invalidated" but not "do not evaluate 0.08" | **ACCEPT.** One sentence restored in the equities section. |
| 4 | Incumbent IC/IR lead the framing paragraph; policy forbids comparing against them | Grok | new `CLAUDE.md` framing line vs equities section | **ACCEPT.** Numbers removed from framing. |
| 5 | `~1300 source files` — unsourced, scope-drifted vs `~1335 Python src` anchor | Grok, DeepSeek, GLM, Kimi, Mistral, OpenAI | anchor says 1335 Python; total incl. R/SQL/Stan/OCaml ≈ 1682 | **ACCEPT.** Removed. |
| 6 | `9 exchange clients` — unsourced hand count | Grok, DeepSeek, GLM, Kimi, Mistral, Gemini | `ls` shows 10 dirs (one is `__pycache__` or shared); OpenAI notes the old map enumerated 9 by name | **ACCEPT.** Removed; replaced by "one client per venue under `src/sibyl/exchanges/`". |
| 7 | `six DL modules` unsourced | DeepSeek | `rg -l` → exactly 6 | **ACCEPT the principle, not the tag.** Count replaced by the producing command. |
| 8 | "Everything removed lives verbatim" false | OpenAI, Kimi | 5 footer-declared edits | **ACCEPT.** Qualified. |
| 9 | "Eight of twelve" cites a memory name = third state | OpenAI | forensic record exists in repo at `.claude/handoff/2026-09-09/transcript_forensics_12_claims.md` | **ACCEPT.** Pointer → repo path. |
| 10 | `CLAUDE.md` + `docs/superpowers/plans/` missing from doc-sync | Gemini | old list had "This CLAUDE.md"; live plans dir named in the compact hook text | **ACCEPT.** Both added. |
| 11 | Archive durability rests on an unversioned machine-local hook; add a pre-push guard | Kimi (F4); DeepSeek, Grok, Gemini note the coupling | hook lib line 46 confirmed as the writer | **ACCEPT.** `scripts/check_legacy_plans_dir.sh` + justfile line; self-tested absent/present/empty. Versioning the hook under the repo = follow-up. |
| 12 | Inline frozen marker on MODULE_MAP deploy row | Kimi (F5) | footer is 7 lines away from the row | **ACCEPT.** |
| 13 | Name the pinning test in the `draw_series.py` README row | Kimi (F7) | test located | **ACCEPT.** |
| 14 | Stats block renders as header-only table | Kimi (F8) | regex is match-scoped → bullet is safe | **ACCEPT.** Bullet; `--check` re-verified after. |
| 15 | Remove the MODULE_MAP `deploy/` count now | OpenAI, Mistral | Grok: fights the byte-identical extract | **DECLINE.** Footer + inline marker + #2169 sunset. |
| 16 | Tag `7 domains` | GLM | inherited from old Overview ("All 7 domains"), enumerated inline | **DECLINE.** |
| 17 | Move the #2169 kill condition to TODOS.md | Kimi (F5b) | — | **DEFER** to next `/sync`; recorded in `progress.md`. |

Residuals (question c): 7/7 accept as footer-declared. Omission (question a): 7/7 no must-fire rule dropped, with OpenAI's two exceptions accepted above.

What the round cost: one panel call, ~20 KB payload (scoped: new file + headers/footers + small diffs + manifest), high effort. What it caught that the mechanical check could not: the check proves nothing was LOST; it says nothing about what was ADDED. Every accepted finding above is about ADDED text. Next time the claims manifest gets a "new assertions" section listing every `= N` / "exists" / "is the" sentence introduced by the rewrite, each with a source or a tag — that is the check the panel performed by hand.
