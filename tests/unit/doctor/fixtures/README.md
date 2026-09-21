# `tests/unit/doctor/fixtures/`

Verbatim captures of real host output. Nothing here is hand-written, reordered
or reformatted: the defects these fixtures exist to catch are properties of the
BYTE ORDER of the output, so a tidied-up approximation cannot catch them.

| File | Host | Captured | Command |
|---|---|---|---|
| `gmk_systemctl_show_user_2026-09-10.txt` | `gmk` (systemd 257.13-1~deb13u1), as user `sibyl` | 2026-09-10 | `systemctl --user show sibyl-dashboard.service sibyl-apns-notifier.service sibyl-daily-digest.service -p Id -p MemoryCurrent -p MemoryMax -p MemoryHigh -p ActiveState -p SubState -p MainPID` |
| `gmk_systemctl_show_system_2026-09-12.txt` | same host, **system** scope | 2026-09-12 08:38 EDT | `systemctl show sibyl-dashboard.service sibyl-paper-mlb.service sibyl-tournament-crypto.timer --property=Id --property=LoadState --property=UnitFileState --property=ActiveState --property=SubState --property=MainPID --property=ExecMainStartTimestamp --property=NextElapseUSecRealtime --property=LastTriggerUSec` |
| `gmk_systemctl_show_user_2026-09-12.txt` | same host, **user** scope | 2026-09-12 08:38 EDT | the same command with `--user` |
| `gmk_systemctl_show_user_2026-09-16.txt` | same host, **user** scope | 2026-09-16 | `systemctl --user show sibyl-dashboard.service sibyl-apns-notifier.service sibyl-daily-digest.service -p Id -p LoadState -p MemoryCurrent -p MemoryMax -p MemoryHigh -p ActiveState -p SubState -p MainPID` |
| `gmk_systemctl_show_user_phantom_2026-09-16.txt` | same host, **user** scope | 2026-09-16 | `systemctl --user show sibyl-dashboard.service postgresql.service -p Id -p LoadState -p MemoryCurrent -p MemoryMax -p MemoryHigh -p ActiveState -p SubState -p MainPID` |

`gmk_systemctl_show_user_2026-09-16.txt` is the exact argv
`UnitsProbe._show_units` builds. It shows the convention that issue #2172 turned
on: systemd prints properties in ITS order, so `MainPID`/`Memory*` come **before**
`Id` and `ActiveState`/`SubState` after it, with a blank line between units. A
parser that closes a record at the next `Id` therefore files each unit's leading
properties under the unit before it. The dump deliberately includes a failed
unit (`MainPID=0`, `MemoryCurrent=[not set]`) so the "no process" and "not
accounted" renderings are covered by real bytes rather than by a guess.

The `-p` list in the command above is not decoration: it is the one
`UnitsProbe._show_units` builds, and
`TestRealGmkShowOutput.test_the_fixture_is_the_argv_the_probe_actually_issues`
fails if the probe starts asking for a property this command did not capture.
Otherwise a "verbatim" dump silently stops modelling the probe's real input,
which is the failure this directory exists to prevent.

`gmk_systemctl_show_user_2026-09-10.txt` is the same three units WITHOUT
`-p LoadState`, kept because it is the capture issue #2172 was diagnosed from.
It is no longer the probe's current argv — the 09-16 row is.

## `..._user_phantom_2026-09-16.txt` (the other half of #2178)

`postgresql.service` is `LoadState=not-found` in gmk's USER manager and is
nevertheless returned by `systemctl --user list-units --type=service --all`
(verbatim: `postgresql.service not-found inactive dead postgresql.service`).
Its `show` record in this fixture is the point:

    MainPID=0
    MemoryCurrent=[not set]
    MemoryHigh=infinity
    MemoryMax=infinity
    Id=postgresql.service
    LoadState=not-found
    ActiveState=inactive
    SubState=dead

Every property `UnitsProbe` requested BEFORE this PR — `MainPID`,
`MemoryCurrent`, `MemoryMax`, `MemoryHigh`, `ActiveState`, `SubState` — is
identical to what a healthy stopped unit returns. `LoadState` is the only line
that separates them, which is why it is now requested. The fixture pairs the
phantom with a live `active/running` unit from the same manager in the same
call, so a test cannot pass by treating every unit as a phantom.

## The 2026-09-12 pair (issue #2178)

`gmk_systemctl_show_{system,user}_2026-09-12.txt` are the SAME three unit names
asked of the two managers within the same minute. They are a pair on purpose:
the defect they exist to catch is that **the two answers disagree and both exit
0**, which no single capture can show. What the bytes say:

| Unit | system scope | user scope |
|---|---|---|
| `sibyl-dashboard.service` | `LoadState=not-found`, `inactive/dead`, empty `ExecMainStartTimestamp` | `loaded`, `active/running`, pid 2902384 |
| `sibyl-paper-mlb.service` | `loaded`, `inactive/dead`, `disabled` | `loaded`, `active/running`, `enabled` |
| `sibyl-tournament-crypto.timer` | `loaded`, `active/waiting`, `enabled` | `LoadState=not-found`, `inactive/dead` |

Three different disagreements, in both directions, all `rc=0`. The first row is
the trap in issue #2178: asked at system scope, a live user-scope daemon is
reported `inactive` with an empty start timestamp and no error — indistinguishable
from a healthy idle unit unless `LoadState` is read. The third row is the same
trap pointing the other way, and it is why the probe may not simply prefer the
user scope.

**A CRLF variant is derived in the test** (`.replace("\n", "\r\n")` over these
bytes) rather than stored: systemd emits LF, so a stored CRLF file would be a
hand-made artifact claiming to be a capture. Deriving it from a verbatim dump
keeps it anchored to real output. Note that the probe's own runner never yields
CRLF anyway — `subprocess.run(text=True)` decodes with universal newlines — so
the CRLF test is a guard on the parser, not a reproduction of a live fault.

**`rc=0` with zero bytes of stdout is real, not synthetic.** Observed on the same
host, same day: `systemctl --user show sibyl-dashboard.service
--property=NoSuchProperty` exits 0 and prints nothing. It is not stored as a
fixture because an empty file cannot be told apart from a failed capture; the
reproduction command is the provenance.

Re-capturing: run the command in the row over `ssh gmk` and replace the file
whole. Do not edit it in place, and do not add a header comment — the tests
assert on its shape (`TestRealGmkShowOutput.test_fixture_is_the_shape_the_parser_must_survive`,
`TestScopesDisagree.test_fixtures_are_the_verbatim_disagreement_they_claim`).
