# 2026-09-09 context proposal — records

Committed copies of the records written under `.claude/handoff/2026-09-09/` (a local,
untracked directory that the SessionStart hooks read) during the 2026-09-09/10 session that
diagnosed why development had slowed to "constantly re-learning the architecture" and
executed steps 1–6 of the resulting proposal. They are here so that `CLAUDE.md`'s pointers
resolve for every clone, not only the machine that wrote them. Internal cross-references
of the form `.claude/handoff/2026-09-09/<file>` refer to the sibling file in THIS directory.

| File | What |
|---|---|
| `proposal_bootstrap_out_of_dev_hell.md` | The plan (panel-reviewed): measured root causes, the panel's reversals, steps 1–6 with one-week signals. |
| `transcript_forensics_12_claims.md` | The decisive measurement: 8 of 12 wrong claims had the correcting fact already in context; 0 of 12 had the lesson loaded. |
| `panel_raw_process_diagnosis.md` | 7/7 panel legs attacking the diagnosis and five candidate fixes (verbatim). |
| `master_plan.md` | The 28-PR sequencing plan that preceded the proposal (panel-reviewed). |
| `track_a0_record.md` | Containment actions on gmk with verbatim `systemctl` output and clean-from stamps. |
| `step1_record.md` | PR #2168: what shipped, verification, the self-caught transcription defect, the machine-local hook change. |
| `panel_raw_pr2168.md` / `panel_adjudication_pr2168.md` | #2168 review: raw legs; 17 findings adjudicated against source. |
| `panel_raw_pr2169.md` / `panel_extract_pr2169.md` / `panel_adjudication_pr2169.md` | #2169 review: raw legs (98 KB); 65-finding verbatim extraction; 25 accept / 13 decline with the deciding source line each. |
| `panel_raw_pr2168_r2.md` / `panel_adjudication_pr2168_r2.md` | #2168 round 2: raw legs; 14 accept / 9 decline, each decline with the command that decided it. |
| `gmk_state_brief_2026-09-10T0919Z.txt` | The first live output of `sibyl doctor state --brief` on gmk (PR #2171): exit 0; a historical SNAPSHOT (flag names only, never values), not current state. |

The running status table (`progress.md`) is deliberately NOT committed: it is a live
operational record and would be stale the moment it merged.

**Scope and a warning.** This directory records ONE event; it is not a template for committing
future panel raws. The raw legs contain claims that were DECLINED in the adjudications (wrong
section numbers, wrong regex readings, a wrong `gh` flag) — read the adjudication first, and never
cite a raw leg as a source. The decision itself is `docs/adr/030-claude-md-as-pointer-file.md`.
