# Runbook: changing a `Persistent=true` timer's OnCalendar

**The trap (observed 2026-09-05, gmk/systemd 257 — longstanding `Persistent=`
semantics per systemd.timer(5), not a 257ism):** REMOVING the stamp file
before a calendar change does not prevent a catch-up fire — it CAUSES one.
With no stamp, a starting persistent timer treats the last scheduled elapse
as missed and triggers the service immediately. The #2100 deploy fired an
unplanned Nice=0 NFL retrain this way (sequence: stop → cp → rm stamp →
daemon-reload → start → fire at start; the timer was stopped during the
reload, so the fire is pinned to the start-with-absent-stamp path).

**The sequence (pre-touch BEFORE daemon-reload; single standard procedure):**

```bash
sudo systemctl stop <name>.timer
sudo cp deploy/systemd/<name>.timer /etc/systemd/system/
sudo touch /var/lib/systemd/timers/stamp-<name>.timer   # mtime=now suppresses catch-up
sudo systemctl daemon-reload
sudo systemctl start <name>.timer
systemctl list-timers <name>.timer    # verify NEXT is the new slot
```

If a fire happens anyway: accept it ONLY if the activated unit is fail-closed
/ pre-blessed (stop it otherwise), confirm the fresh stamp landed
(`stat /var/lib/systemd/timers/stamp-<name>.timer`), then restart the timer
and re-verify NEXT. Caveat: the stamp path is systemd-internal state — the
pre-touch is the standard workaround, not a documented API.
