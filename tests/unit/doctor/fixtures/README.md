# `tests/unit/doctor/fixtures/`

Verbatim captures of real host output. Nothing here is hand-written, reordered
or reformatted: the defects these fixtures exist to catch are properties of the
BYTE ORDER of the output, so a tidied-up approximation cannot catch them.

| File | Host | Captured | Command |
|---|---|---|---|
| `gmk_systemctl_show_user_2026-09-10.txt` | `gmk` (systemd 257.13-1~deb13u1), as user `sibyl` | 2026-09-10 | `systemctl --user show sibyl-dashboard.service sibyl-apns-notifier.service sibyl-daily-digest.service -p Id -p MemoryCurrent -p MemoryMax -p MemoryHigh -p ActiveState -p SubState -p MainPID` |

`gmk_systemctl_show_user_2026-09-10.txt` is the exact argv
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

Re-capturing: run the command above over `ssh gmk` and replace the file whole.
Do not edit it in place, and do not add a header comment — the tests assert on
its shape (`TestRealGmkShowOutput.test_fixture_is_the_shape_the_parser_must_survive`).
