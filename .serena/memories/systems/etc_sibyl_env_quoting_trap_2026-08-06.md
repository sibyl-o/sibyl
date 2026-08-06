# /etc/sibyl/env: one unquoted `(` took out six units (2026-08-06)

## The trap

`/etc/sibyl/env` is a systemd `EnvironmentFile=`, **but several units SHELL-SOURCE it**
from their `ExecStart` (via the wrapper scripts). Those are two different parsers with
different rules:

- systemd's own `EnvironmentFile=` parser **tolerates** an unquoted value containing
  `(`, `)`, `#`, spaces.
- **bash does not.** `VAR=#1619 (defects …)` is a syntax error at the `(`.

So a value that looks fine to systemd — and to anyone eyeballing the file — silently
breaks exactly the subset of units that shell-source it, which is why the failure set
looks arbitrary rather than systematic.

## What happened

An ops-settable variable (the #1620 release-clock watchdog's look-defect list) was filled
in with prose:

```
SIBYL_RELEASE_LOOK_DEFECT_PRS=#1619 (defects 2/3/4 extraction — ticketed, not yet filed)
```

Six units then failed `status=2/INVALIDARGUMENT`, all shell-sourcing ones:
`sibyl-crypto-on-freshness`, `sibyl-dashboard-audit-hourly`,
`sibyl-festina-cohort-backfill`, `sibyl-festina-partial-ic-backfill`,
`sibyl-mlb-on-completion`, `sibyl-nhl-on-completion`. Only ONE of them logged the actual
cause (`/etc/sibyl/env: line 106: syntax error near unexpected token '('`) — the other
five just showed exit 2, so the root cause was findable in exactly one journal.

The consumer (`monitoring/incident_digest.py`) reads it as free text via `getenv` and its
own test fixture passes `"#1700 filed"`, so **quoting is safe** — it changes what BASH
does with the line, not what Python receives.

## Rules

1. **ALWAYS quote values in `/etc/sibyl/env`.** Especially ops-settable free-text ones.
2. **Validate after ANY edit: `sudo bash -n /etc/sibyl/env`.** This catches it in one
   second and is the only check that exercises the same parser the units use.
3. When a scattered set of units fails `2/INVALIDARGUMENT` with no obvious link, **read
   every journal, not the first** — the shared cause may be logged by only one of them.

## The second trap, from repairing the first

Rewriting the file atomically left it `root:root` instead of `root:sibyl`, and every
**user-scope** unit then failed `Failed to load environment files: Permission denied` —
a louder failure than the one being fixed. `sibyl-incident-sweep` was the casualty.

**`shutil.copystat` / `cp -p` carry mode and timestamps but NOT ownership.** Set uid/gid
explicitly (`os.chown` with the pre-read `st.st_uid`/`st.st_gid`), and re-check with
`ls -l` before walking away. Correct ownership for these files is **root:sibyl 0640**.

Better still, create the file with its final identity up front:
`sudo install -m 640 -o root -g sibyl /dev/null /etc/sibyl/<name>.env`

The verification that missed it only checked that bash could PARSE the file — not that
the service user could READ it. A permissions bug is invisible to a syntax check.
