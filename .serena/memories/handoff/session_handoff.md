# Session handoff — 2026-08-01 (afternoon): the twelve-PR train, M2 ruled unreachable, Path R default

**Board state: CLEAN.** Open PRs: #1561 (dependabot, parked past the look), #1622 (NOT ours — operator's other surface). All 16 audited units on their declared broker accounts (oracle green).

## What this session established (read these before touching strategy)

1. **M2 is structurally unreachable on the current options campaign** —
   `docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md`. Butterfly NAV negative
   since 07-16 (engine sized vs the ~$100k shared account; sleeve base $10k);
   `returns_writer.py` correctly refuses returns on a ≤0 base; family membership is
   prereg-frozen. No honest reconstruction exists. Never redefine the
   `compute_control_1n` intersection mid-campaign.
2. **Path R is the DEFAULT** (6-leg panel voided the earlier Path-M vote — it predated
   the dead-producer evidence): §8-terminate + fix dx via board #6→#7→#47→#49
   (~2–4 solo OCaml weeks), reseal prospectively. The ~Aug-8 conversation decides HOW
   (incl. rebuild-vs-subtract), reading the RCA doc + the plan file
   (`~/.claude/plans/i-have-a-fundamental-wild-dusk.md`). Crypto decides separately
   (rescore gates on the #1600-completion PR, still unbuilt — see #1619's sibling work).
3. **The dx arms are stopped, DISABLED, and SIGKILL-protected** — do NOT start any
   `sibyl-strat@*` until the chain ships (#1605 alone is NOT sufficient). dx-paper runs
   but is kill-latched (expected; #1551 stays accurate). The 2 orphan AAPL puts have
   resting GTC closes (`operator_flatten:2026-08-01:1/2`) — VERIFY FILLS Mon 08-03
   after open, update `data/dx_manual_closes.jsonl` fill_pending, broker-verify zero
   positions on PA3XOZNPY2Y4.

## Shipped (all panel-reviewed, all deployed via the new deploy-local postcondition)

#1557 #1562 #1614 #1609(doctor) #1606(polarity) #1607(memory) #1605(ownership mint)
#1582(oracle+union discovery) #1615(paper-mlb unit+PG gates+RCA doc) #1620(release-clock
watchdog — digest ALWAYS posts when clocks populated; live-verified 13:46)
#1593(deploy postcondition, round-7) #1623(dx-kernel isolation — the oracle's first live
catch, 11 min post-deploy). Closed: #1403→#1618, #1541→#1619. New issues: #1617
(kill-eval 11th-stem vs max_active=10 — strategies map EMPTY while sleeves are
kill-recommended; do NOT silently raise the cap), #1621 (watchdog follow-ups).

## Standing verifications

- Sun 03:05 first DL-retrain under OOMPolicy=continue → close #1602/#1588 on success.
- Sun 05:30 borg under #1546 — verify via journal + `systemctl show -p Result`, NEVER the digest (#1564).
- Daily 08:30 oracle + 09:00 release-clocks digest — the clocks are the attention surface now.
- M4 fresh rows from weekend MLB games (70/100 at last check).

## Method notes that paid for themselves today

- Panel findings ≈ half refuted when adjudicated against source — payload compression
  makes legs hallucinate (`ReadWritePaths` "relative paths", `mtime.date()` "on a float",
  `env=None` "crash" — all artifacts). Adjudicate per-finding vs source, always.
- CI false-red tally: 7/7 environmental (dune timeouts under 4-concurrent-job pool
  saturation + audit_wiring/msgarch/borg-shell flakes). Serial re-runs cleared all.
  Board #36's case strengthens.
- `new-claude-session.sh` hangs in non-interactive contexts (venv bootstrap); plain
  `git worktree add` + the primary's venv for scripts works.
