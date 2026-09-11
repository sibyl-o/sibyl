# Track A0 — containment record, 2026-09-09

Authorized by the operator 11:50 EDT ("yes go with track A0 … paste the systemctl output").
Every action below was taken on gmk and its output is quoted verbatim.

## 1. DL retrain timer — STOPPED and DISABLED

```
● sibyl-retrain-dl-experts.timer - Sibyl DL-expert retrain timer (Sun 02:00 CT, weekly)
     Loaded: loaded (/etc/systemd/system/sibyl-retrain-dl-experts.timer; enabled; preset: enabled)
     Active: active (waiting) since Fri 2026-08-14 17:06:02 EDT; 3 weeks 4 days ago

Removed '/etc/systemd/system/timers.target.wants/sibyl-retrain-dl-experts.timer'.

○ sibyl-retrain-dl-experts.timer - Sibyl DL-expert retrain timer (Sun 02:00 CT, weekly)
     Loaded: loaded (/etc/systemd/system/sibyl-retrain-dl-experts.timer; disabled; preset: enabled)
     Active: inactive (dead)
    Trigger: n/a
disabled
inactive
(no dl-experts timer scheduled)
dl_experts_timer_stopped_at=2026-09-09T15:50:51Z
```

The `-equities` variant does not exist as an active unit (`system=not-found user=disabled`).
The Sunday 09-13 03:08 EDT fire will not happen.

**Clean-from for the DL cohort: 2026-09-09T15:50:51Z.** No artifact under `models/crypto_*_v17/`
is written after this instant. The registry still counts 5 (`count_dl_experts()` on gmk,
11:20 EDT); that is Track E motion 2, a separate panelled PR.

## 2. Economics paper daemon — STOPPED (bounded pause)

There is no config knob: `cli/factory.py:3008` appends `_make_economics_settler()`
unconditionally when the paper domain list includes economics. Pausing the settler means
pausing the daemon.

```
● sibyl-paper-economics.service - Sibyl economics paper trader
     Loaded: loaded (/home/sibyl/.config/systemd/user/sibyl-paper-economics.service; enabled; preset: enabled)
    Drop-In: /home/sibyl/.config/systemd/user.control/sibyl-paper-economics.service.d

○ sibyl-paper-economics.service - Sibyl economics paper trader
     Loaded: loaded (…; enabled; preset: enabled)
inactive
economics_settler_paused_at=2026-09-09T15:51:39Z
```

**Deliberately `stop`, not `disable`**: it restarts on the next boot or on `deploy-local.sh`,
and the pause is bounded by #2162 deploying. **Restart it when #2162 is FOLDED and
deployed, not before.** The 12:20 EDT panel (7/7 request changes) and my verification
found that #2162 as written would dead-letter the 45 rows within three minutes of restart
(`_FORECAST_DEAD_LETTER_MISSES = 3` × `poll_interval_seconds = 60`), days before DFF
lands. Restarting on the unfolded PR replaces "settled wrong" with "never settled."
**A `deploy-local.sh` run before the fold lands would restart this daemon; if one is
needed for another reason, stop the daemon again immediately after.** The 45 predictions queued for the 09-16 meeting will not be settled by the old
gate on 09-18. Economics predictions also stop; they were being computed on the divergent
FOMC calendar (#2152), so nothing honest is lost.

**Clean-from for economics settlements: 2026-09-09T15:51:39Z.** The five already-written
2026 "held" rows are Decision 1's world-label case (superseding rows), not this record's.

## 3. Festina decision-price recorder — NOT paused

Left running. #2164 is green and in the merge queue behind the civil foundation; the
recorder appends one wrong price per session, which the D1 stamp policy will gate. If
#2164 has not deployed within seven days of this record, revisit.

**Clean-from for Festina decision prices: the #2164 deploy timestamp, when it exists.**

## 4. Daemon environment audit — every paper daemon carries the crypto stacker flag

Read `/proc/<pid>/environ` for every running `sibyl-paper-*` unit (user scope, 18 units)
plus `sibyl-paper-econ-mm` and `sibyl-paper-vrp` (system scope). **All 20 carry
`SIBYL_CRYPTO_STACKER_ENABLED=1` and `SIBYL_INCIDENTS_ENABLED=1`.** Source:
`/etc/sibyl/env` line 60, the live production env file, inherited via each unit's single
`EnvironmentFile=/etc/sibyl/env`. No drop-ins, not in the user manager environment.

This corrects two earlier claims of mine on 09-09: that the flag was "set nowhere" (from a
call graph, which cannot see environments), and then that it was "only in `.bak` files"
(a directory-level grep that missed the live file). It is live-configured.

**Consequence for the crypto stacker path** (`domains/crypto/model.py:1420`, needs
`stacker_flag and self._stacker and gate_decision.passed`): the flag conjunct is TRUE
wherever a crypto model would run. The path stays inert because (a) no crypto paper
daemon exists on gmk and (b) `models/crypto_v17/dirichlet_stacker.json` and
`models/crypto_v16b/dirichlet_stacker.json` are both absent on gmk. Two guards, not three,
and neither is the one I originally cited.

**Resolved, and it corrects a third claim of mine.** The flag is at line 60 of BOTH the
live file (mtime 2026-08-14) and `env.bak.pre-incident-stopbleed-2026-07-29` (mtime
07-28). It was never removed; the stop-bleed did not target it; "removed in July and
re-added" was an inference I made from the `.bak` filename, not from its contents.
`docs/runbooks/crypto_stacker_brier_gate.md:17` documents the SET state as intended:
the flag opens the path *to* the Brier gate, and the gate is the guard. So this is not a
leak. It is a documented configuration whose safety rests on `gate_decision.passed` — a
v17 cohort member beating v16b on ≥30 settlements, which the no-skill finding says none
does. Three guards after all, but the load-bearing one is the Brier gate, not the flag,
and the record should say so.

Sequence of my claims about this one variable, for the log: "set nowhere" (call graph) →
"only in `.bak` files" (directory grep) → "removed in July, re-injected" (filename) →
**in the live env, documented, gated** (file read + runbook). Three wrong readings of one
line, each from a method that could not see it. The fourth read the line.

## Clean-from summary

| stream | clean-from (UTC) | bounded by |
|---|---|---|
| DL cohort artifacts | 2026-09-09T15:50:51Z | Track E motion 2 (registry tag) |
| economics settlements | 2026-09-09T15:51:39Z | #2162 deploy → restart daemon |
| Festina decision prices | pending | #2164 deploy |
| MLB outcomes | pending | #2159 deploy (fixes the R writer itself) |
| weather realized values | pending | #2134 deploy |

Track D reads only rows after the relevant stamp. A retrain whose window includes rows
before any of these is born consistent with corruption.
