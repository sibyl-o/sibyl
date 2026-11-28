"""Unit tests for scripts/unit_liveness_sweeper.py.

Fixture-driven: a fake command runner feeds canned systemctl output, so no
systemd (or network) is needed. Covers failed-unit detection in both scopes,
non-sibyl filtering, timer-drift flagging (stale vs fresh vs unparseable vs
zero-cadence), dead-user-manager handling, delta/new-vs-known alert logic,
cooldown re-alerts, scope-aware clearing, recovery notices (with retry via
pending_recovery), blind-sweep state preservation, and malformed-line
resilience.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "unit_liveness_sweeper.py"

spec = importlib.util.spec_from_file_location("unit_liveness_sweeper", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["unit_liveness_sweeper"] = mod
spec.loader.exec_module(mod)

NOW = datetime(2026, 7, 16, 12, 0, 0, tzinfo=UTC)

# The real incident record, kept before the autouse fixture below stubs it out.
_REAL_RECORD = mod._default_record


@pytest.fixture(autouse=True)
def _no_real_incident_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """run_once records through `_default_record` unless told otherwise; keep every
    test off the real incident ingress (tests that want it patch it back in)."""
    monkeypatch.setattr(mod, "_default_record", lambda *a: False)


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

SYSTEM_FAILED = (
    "● sibyl-backup.service        loaded failed failed Sibyl borg backup\n"
    "  nginx.service                loaded failed failed Web server\n"
    "ibgateway.service              loaded failed failed IB Gateway\n"
)

USER_FAILED = "sibyl-options-sleeves.service loaded failed failed Options sleeve returns\n"

_TS = "Tue 2026-07-15 12:00:00 UTC"

SYSTEM_TIMERS = (
    f"{_TS} 5min left  {_TS} 10min ago  sibyl-fresh.timer  sibyl-fresh.service\n"
    f"-  -  Mon 2026-07-07 03:00:00 UTC 1 weeks 2 days ago  "
    "sibyl-stale-daily.timer  sibyl-stale-daily.service\n"
    "-  -  -  -  sibyl-neverfired.timer  sibyl-neverfired.service\n"
    f"{_TS} 5min left  Wed 2026-07-08 09:00:00 UTC 1 weeks 0 days ago  "
    "sibyl-weekly.timer  sibyl-weekly.service\n"
    f"{_TS} 5min left  {_TS} 3 days ago  sibyl-unknowncad.timer  sibyl-unknowncad.service\n"
    f"{_TS} 5min left  {_TS} 3h ago  sibyl-zerocad.timer  sibyl-zerocad.service\n"
    f"{_TS} 5min left  {_TS} 10min ago  logrotate.timer  logrotate.service\n"
)

USER_TIMERS = (
    "-  -  Sat 2026-07-05 03:00:00 UTC 1 weeks 4 days ago  "
    "sibyl-user-stale.timer  sibyl-user-stale.service\n"
)

CADENCES = {
    "sibyl-stale-daily.timer": "*-*-* 03:00:00",  # daily → threshold 2d, quiet 9d
    "sibyl-weekly.timer": "Mon 09:00:00",  # weekly → threshold 14d, quiet 7d
    "sibyl-user-stale.timer": "*-*-* 03:00:00",  # daily → threshold 2d, quiet 11d
    "sibyl-zerocad.timer": "*:0/0",  # degenerate 0 cadence → 2d blanket rule
    # sibyl-unknowncad.timer deliberately absent → TimersCalendar={} → 2d blanket
}


def make_run_cmd(
    *,
    system_failed: str = "",
    user_failed: str = "",
    system_timers: str = "",
    user_timers: str = "",
    cadences: dict[str, str] | None = None,
    daemons: dict[str, dict[str, str]] | None = None,
    user_dead: bool = False,
    system_dead: bool = False,
):
    """Build a fake run_cmd dispatching on the systemctl subcommand.

    ``daemons`` maps a timer to the service it activates and that service's
    ``ActiveState``/``SubState``/``Restart`` (the running-daemon probe).
    """
    cadences = cadences or {}
    daemons = daemons or {}
    services = {d["unit"]: d for d in daemons.values()}
    calls: list[list[str]] = []

    def run(cmd: list[str]) -> Any:
        calls.append(list(cmd))
        user = "--user" in cmd
        if user and user_dead:
            return mod.CmdResult(1, "", "Failed to connect to bus: No medium found")
        if not user and system_dead:
            return mod.CmdResult(127, "", "systemctl not found")
        if "--failed" in cmd:
            return mod.CmdResult(0, user_failed if user else system_failed)
        if "list-timers" in cmd:
            return mod.CmdResult(0, user_timers if user else system_timers)
        if "show" in cmd and "Unit" in cmd:
            target = daemons.get(cmd[-1], {}).get("unit")
            return mod.CmdResult(0, f"Unit={target}\n" if target else "")
        if "show" in cmd and "ActiveState" in cmd:
            svc = services.get(cmd[-1], {})
            props = ("ActiveState", "SubState", "Restart")
            return mod.CmdResult(0, "".join(f"{k}={svc[k]}\n" for k in props if k in svc))
        if "show" in cmd:
            cal = cadences.get(cmd[-1])
            stdout = (
                f"TimersCalendar={{ OnCalendar={cal} ; next_elapse=n/a }}\n"
                if cal
                else "TimersCalendar={}\n"
            )
            return mod.CmdResult(0, stdout)
        return mod.CmdResult(1, "", f"unexpected command: {cmd}")

    run.calls = calls
    return run


class NotifySpy:
    """Capture notify(message, details, severity) calls; scripted results."""

    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls: list[tuple[str, dict, str]] = []

    def __call__(self, message: str, details: dict, severity: str) -> bool:
        self.calls.append((message, details, severity))
        return self.result

    def severities(self) -> list[str]:
        return [severity for _, _, severity in self.calls]


# ---------------------------------------------------------------------------
# Failed-unit detection
# ---------------------------------------------------------------------------


def test_failed_units_both_scopes_detected() -> None:
    findings, verified, ran_any = mod.sweep(
        make_run_cmd(system_failed=SYSTEM_FAILED, user_failed=USER_FAILED)
    )
    assert ran_any
    assert verified == mod.ALL_CHECK_DOMAINS
    assert "failed:system:sibyl-backup.service" in findings
    assert "failed:user:sibyl-options-sleeves.service" in findings
    for finding in findings.values():
        if finding["kind"] == "failed_unit":
            assert finding["severity"] == "critical"


def test_non_sibyl_units_filtered_but_extra_stems_kept() -> None:
    findings, _, _ = mod.sweep(make_run_cmd(system_failed=SYSTEM_FAILED))
    assert "failed:system:ibgateway.service" in findings  # extra monitored stem
    assert not any("nginx" in k for k in findings)  # non-sibyl filtered


def test_bullet_prefix_stripped() -> None:
    units = mod.parse_failed_units(SYSTEM_FAILED)
    assert units[0] == "sibyl-backup.service"


def test_malformed_failed_lines_skipped_without_crash() -> None:
    garbage = "utter garbage without a dot\n\n   \nsibyl-ok.service loaded failed failed X\n"
    assert mod.parse_failed_units(garbage) == ["sibyl-ok.service"]


# ---------------------------------------------------------------------------
# Timer drift
# ---------------------------------------------------------------------------


def test_timer_drift_stale_vs_fresh_vs_unparseable() -> None:
    findings, _, _ = mod.sweep(make_run_cmd(system_timers=SYSTEM_TIMERS, cadences=CADENCES))
    # Daily timer quiet 9 days (2d threshold) → flagged, warning severity.
    stale = findings["stale_timer:system:sibyl-stale-daily.timer"]
    assert stale["severity"] == "warning"
    # Fresh (10min ago) → not flagged.
    assert "stale_timer:system:sibyl-fresh.timer" not in findings
    # Never fired (PASSED "-") → unparseable, not flagged.
    assert "stale_timer:system:sibyl-neverfired.timer" not in findings
    # Weekly timer quiet exactly 1 week < 2x cadence → not flagged.
    assert "stale_timer:system:sibyl-weekly.timer" not in findings
    # Unknown cadence quiet 3 days → blanket 2-day rule → flagged.
    assert "stale_timer:system:sibyl-unknowncad.timer" in findings
    # Non-sibyl timers ignored.
    assert not any("logrotate" in k for k in findings)


def test_zero_cadence_uses_unknown_threshold_not_zero() -> None:
    """OnCalendar inferring to 0s must fall back to the 2-day blanket rule —
    a threshold of 0 (or the bare floor) would false-flag a 3h-quiet timer."""
    findings, _, _ = mod.sweep(make_run_cmd(system_timers=SYSTEM_TIMERS, cadences=CADENCES))
    assert "stale_timer:system:sibyl-zerocad.timer" not in findings


def test_timer_drift_covers_user_scope_too() -> None:
    findings, _, _ = mod.sweep(make_run_cmd(user_timers=USER_TIMERS, cadences=CADENCES))
    assert "stale_timer:user:sibyl-user-stale.timer" in findings


_BOOT_KICK_TIMERS = (
    "-  -  Tue 2026-07-08 09:41:31 UTC 1 weeks 1 days ago  "
    "sibyl-memory-pressure.timer  sibyl-memory-pressure.service\n"
)


def _daemon(state: str, sub_state: str, restart: str = "always") -> dict[str, dict[str, str]]:
    return {
        "sibyl-memory-pressure.timer": {
            "unit": "sibyl-memory-pressure.service",
            "ActiveState": state,
            "SubState": sub_state,
            "Restart": restart,
        }
    }


def test_boot_kick_timer_for_a_running_daemon_is_not_stale() -> None:
    """`OnBootSec=1m` + `OnUnitInactiveSec=5m` kicking a Restart=always daemon:
    systemd holds the timer in `running` while the daemon is up, so its age is
    the daemon's uptime. 8 days quiet with no calendar was a false stale."""
    findings, _, _ = mod.sweep(
        make_run_cmd(user_timers=_BOOT_KICK_TIMERS, daemons=_daemon("active", "running"))
    )
    assert "stale_timer:user:sibyl-memory-pressure.timer" not in findings


def test_boot_kick_timer_is_stale_when_its_daemon_is_down() -> None:
    findings, _, _ = mod.sweep(
        make_run_cmd(user_timers=_BOOT_KICK_TIMERS, daemons=_daemon("failed", "failed"))
    )
    assert "stale_timer:user:sibyl-memory-pressure.timer" in findings


def test_timer_behind_a_remain_after_exit_oneshot_is_still_judged() -> None:
    """`active (exited)` is a oneshot that never deactivates: its timer can never
    re-fire, which is a real stall, so it must stay flagged."""
    findings, _, _ = mod.sweep(
        make_run_cmd(user_timers=_BOOT_KICK_TIMERS, daemons=_daemon("active", "exited"))
    )
    assert "stale_timer:user:sibyl-memory-pressure.timer" in findings


def test_running_service_without_restart_always_is_still_judged() -> None:
    findings, _, _ = mod.sweep(
        make_run_cmd(
            user_timers=_BOOT_KICK_TIMERS, daemons=_daemon("active", "running", restart="no")
        )
    )
    assert "stale_timer:user:sibyl-memory-pressure.timer" in findings


def test_fresh_timer_skips_cadence_probe() -> None:
    run_cmd = make_run_cmd(
        system_timers=f"{_TS} 5min left  {_TS} 10min ago  sibyl-fresh.timer  sibyl-fresh.service\n"
    )
    mod.sweep(run_cmd)
    assert not any("show" in call for call in run_cmd.calls)


def test_malformed_timer_lines_skipped_without_crash() -> None:
    rows = mod.parse_list_timers("no timer token here\n\nx y z\n")
    assert rows == []


# ---------------------------------------------------------------------------
# User-manager reachability + verified domains
# ---------------------------------------------------------------------------


def test_dead_user_manager_is_critical_finding_not_crash() -> None:
    findings, verified, ran_any = mod.sweep(
        make_run_cmd(system_failed=SYSTEM_FAILED, user_timers=USER_TIMERS, user_dead=True)
    )
    assert ran_any  # system scope still swept → the sweep itself ran
    unreachable = findings[mod.USER_MANAGER_KEY]
    assert unreachable["severity"] == "critical"
    assert unreachable["kind"] == "user_manager_unreachable"
    # User timer check skipped (would just re-fail against the dead manager).
    assert not any(k.startswith("stale_timer:user:") for k in findings)
    # System findings unaffected.
    assert "failed:system:sibyl-backup.service" in findings
    # User-scope query domains NOT verified; system + probe verified.
    assert verified == frozenset(
        {
            ("system", "failed_unit"),
            ("system", "stale_timer"),
            ("user", "user_manager_unreachable"),
        }
    )


def test_everything_dead_means_sweep_could_not_run() -> None:
    findings, verified, ran_any = mod.sweep(make_run_cmd(user_dead=True, system_dead=True))
    assert not ran_any
    assert mod.USER_MANAGER_KEY in findings
    assert verified == frozenset({("user", "user_manager_unreachable")})


def test_run_cmd_pins_locale_and_pager(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured.update(kwargs)
        return _Proc()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    res = mod._run_cmd(["systemctl", "--version"])
    assert res.returncode == 0
    env = captured["env"]
    assert env["LC_ALL"] == "C"
    assert env["LANG"] == "C"
    assert env["SYSTEMD_COLORS"] == "0"
    assert env["SYSTEMD_PAGER"] == ""


# ---------------------------------------------------------------------------
# Alert policy: delta, cooldown, recovery
# ---------------------------------------------------------------------------


def _finding(key: str, severity: str = "critical", scope: str = "system") -> dict:
    kind = "stale_timer" if severity == "warning" else "failed_unit"
    return {
        "key": key,
        "kind": kind,
        "scope": scope,
        "unit": key.rsplit(":", 1)[-1],
        "severity": severity,
        "summary": f"summary for {key}",
    }


def test_new_findings_alert_grouped_by_severity() -> None:
    current = {
        "failed:system:sibyl-a.service": _finding("failed:system:sibyl-a.service"),
        "failed:system:sibyl-b.service": _finding("failed:system:sibyl-b.service"),
        "stale_timer:system:sibyl-c.timer": _finding("stale_timer:system:sibyl-c.timer", "warning"),
    }
    notify = NotifySpy()
    state = mod.apply_alert_policy(current, {}, NOW, notify)
    assert notify.severities() == ["critical", "warning"]
    critical_msg = notify.calls[0][0]
    assert "sibyl-a.service" in critical_msg and "sibyl-b.service" in critical_msg
    for key in current:
        assert state["findings"][key]["last_alert_at"] == NOW.isoformat()
        assert state["findings"][key]["first_seen"] == NOW.isoformat()
    assert state["pending_recovery"] == []


def test_unknown_severity_still_batches_after_known_ones() -> None:
    current = {
        "failed:system:sibyl-a.service": _finding("failed:system:sibyl-a.service"),
        "odd:system:sibyl-x.service": {
            **_finding("odd:system:sibyl-x.service"),
            "severity": "bizarre",
        },
    }
    notify = NotifySpy()
    mod.apply_alert_policy(current, {}, NOW, notify)
    assert notify.severities() == ["critical", "bizarre"]


def test_known_finding_within_cooldown_does_not_realert() -> None:
    key = "failed:system:sibyl-a.service"
    current = {key: _finding(key)}
    prev = mod.apply_alert_policy(current, {}, NOW, NotifySpy())
    notify = NotifySpy()
    later = NOW + timedelta(minutes=30)
    state = mod.apply_alert_policy(current, prev, later, notify)
    assert notify.calls == []
    # first_seen + last_alert_at carried forward unchanged.
    assert state["findings"][key]["first_seen"] == NOW.isoformat()
    assert state["findings"][key]["last_alert_at"] == NOW.isoformat()


def test_persisting_finding_realerts_after_cooldown() -> None:
    """An unchanged critical set re-alerts at WARNING, never critical: it is not
    a state change, so it must not page (until 2026-11-28 a standing failed-unit
    set re-paged the operator on every cooldown)."""
    key = "failed:system:sibyl-a.service"
    current = {key: _finding(key)}
    prev = mod.apply_alert_policy(current, {}, NOW, NotifySpy())
    notify = NotifySpy()
    later = NOW + timedelta(seconds=mod.REALERT_SECONDS + 60)
    state = mod.apply_alert_policy(current, prev, later, notify)
    assert notify.severities() == ["warning"]
    message, details, _ = notify.calls[0]
    # The header keeps the FINDING severity, so it is the critical family.
    assert message.startswith("Unit liveness: 1 critical finding(s), 1 triggering\n")
    assert details["changed"] == []
    assert state["findings"][key]["last_alert_at"] == later.isoformat()
    assert state["findings"][key]["first_seen"] == NOW.isoformat()


def test_new_finding_alerts_even_while_old_one_in_cooldown() -> None:
    old_key = "failed:system:sibyl-a.service"
    prev = mod.apply_alert_policy({old_key: _finding(old_key)}, {}, NOW, NotifySpy())
    new_key = "failed:system:sibyl-b.service"
    current = {old_key: _finding(old_key), new_key: _finding(new_key)}
    notify = NotifySpy()
    state = mod.apply_alert_policy(current, prev, NOW + timedelta(minutes=5), notify)
    # ONE alert, TRIGGERED by the new finding only (the old one is in cooldown).
    assert len(notify.calls) == 1
    message, details, sev = notify.calls[0]
    # The set GREW: that is a state change, so it pages.
    assert sev == "critical"
    assert details["changed"] == [new_key]
    # ...but it REPORTS the complete current set (#1712). A due-filtered message
    # made the downstream incident signature a PARTIAL set, so each newly-failing
    # unit minted a disjoint singleton incident that supersede could never
    # collapse. `due` gates WHETHER to send, never WHAT is reported.
    assert "sibyl-b.service" in message
    assert "sibyl-a.service" in message
    assert details["findings"] == [old_key, new_key]
    assert details["triggering"] == [new_key]
    # The cooldown finding is reported but NOT re-stamped — it keeps its own
    # re-alert clock, so a drip of new failures cannot silence it forever.
    assert state["findings"][old_key]["last_alert_at"] == NOW.isoformat()
    assert state["findings"][new_key]["last_alert_at"] == (NOW + timedelta(minutes=5)).isoformat()


def test_unchanged_fully_due_set_realerts_byte_identical() -> None:
    """Guards message VOLATILITY, not the #1712 partial-set bug.

    HONEST SCOPE (7/7 panel + local mutation testing agree): this test passes on
    the PRE-FIX code too. Both sweeps have every finding due, so `batch ==
    reported` in both and the old batch-only message was identical as well. It
    therefore does NOT discriminate #1712 — do not read it as that regression
    lock. Byte-equality is only achievable in the fully-due case anyway; a
    STAGGERED realert legitimately differs in the triggering count.

    What it does pin, which is still worth having: nothing nondeterministic
    (timestamp, hostname, dict ordering) leaks into the message, so an unchanged
    fully-due condition hashes to one signature.

    The real #1712 discriminators are
    `test_same_unit_set_different_triggering_subset_keeps_signature_stable`,
    `test_growing_finding_set_reports_a_strict_superset`, and the extended
    `test_new_finding_alerts_even_while_old_one_in_cooldown` — all three
    mutation-verified to redden when `reported` is reverted to `batch`.
    """
    keys = ["failed:system:sibyl-a.service", "failed:system:sibyl-b.service"]
    current = {k: _finding(k) for k in keys}
    first = NotifySpy()
    state = mod.apply_alert_policy(current, {}, NOW, first)
    later = NOW + timedelta(seconds=mod.REALERT_SECONDS + 60)
    second = NotifySpy()
    mod.apply_alert_policy(current, state, later, second)
    assert first.calls[0][1]["findings"] == second.calls[0][1]["findings"] == keys
    # Byte-identical enumeration => identical downstream dedup signature.
    assert first.calls[0][0] == second.calls[0][0]


def test_same_unit_set_different_triggering_subset_keeps_signature_stable() -> None:
    """Same units down, DIFFERENT triggering subset -> the signature-bearing part
    of the message (the unit enumeration) must be byte-identical.

    The header carries `len(batch)`, which legitimately varies for one unchanged
    unit set (one finding due vs both). That is safe ONLY because the downstream
    canonicalizer collapses NUMBERS to `<n>`. This test pins the part that is not
    number-protected: if anyone ever puts non-numeric volatility in the header or
    the per-unit lines (a status word, a timestamp, a "(new)" marker), the sets
    would fork into separate incident rows again — the #1712 failure mode.
    """
    a, b = "failed:system:sibyl-a.service", "failed:system:sibyl-b.service"
    current = {a: _finding(a), b: _finding(b)}

    # Sweep 1: `a` alone is known and due; `b` arrives new -> both due.
    both_due = NotifySpy()
    state = mod.apply_alert_policy(current, {}, NOW, both_due)

    # Sweep 2: same set, but only `a` has aged past its cooldown.
    # Poking the returned state is deliberate: `state` is the public,
    # persisted-between-sweeps return value, and this exact shape IS reachable in
    # production — `b` first appearing while `a` was in cooldown stamps `b`
    # later. Driving it through 3-4 real sweeps would obscure the assertion.
    state["findings"][b]["last_alert_at"] = (
        NOW + timedelta(seconds=mod.REALERT_SECONDS)
    ).isoformat()
    one_due = NotifySpy()
    mod.apply_alert_policy(
        current, state, NOW + timedelta(seconds=mod.REALERT_SECONDS + 60), one_due
    )

    # Triggering subsets genuinely differ...
    assert both_due.calls[0][1]["triggering"] == [a, b]
    assert one_due.calls[0][1]["triggering"] == [a]
    # ...but the reported set — and the enumeration body — do not.
    assert both_due.calls[0][1]["findings"] == one_due.calls[0][1]["findings"] == [a, b]
    body_first = both_due.calls[0][0].split("\n", 1)[1]
    body_second = one_due.calls[0][0].split("\n", 1)[1]
    assert body_first == body_second
    # The headers differ ONLY in digits (what `<n>` canonicalization erases).
    # Deliberate proxy: stripping digits is strictly COARSER than the real
    # `\d+ -> <n>` substitution, so it cannot false-PASS on a numeric change —
    # and a word-level fork (`finding` vs `findings`) still fails it, which is
    # the case that actually matters here.
    strip_digits = str.maketrans("", "", "0123456789")
    head_first = both_due.calls[0][0].split("\n", 1)[0].translate(strip_digits)
    head_second = one_due.calls[0][0].split("\n", 1)[0].translate(strip_digits)
    assert head_first == head_second


def test_growing_finding_set_reports_a_strict_superset() -> None:
    """A set that GROWS emits a strict superset — the relation
    run_supersede_sweep needs to retire the narrower incident. Before #1712 the
    second alert named only the new unit, yielding a disjoint singleton.
    """
    a, b = "failed:system:sibyl-a.service", "failed:system:sibyl-b.service"
    first = NotifySpy()
    state = mod.apply_alert_policy({a: _finding(a)}, {}, NOW, first)
    second = NotifySpy()
    mod.apply_alert_policy(
        {a: _finding(a), b: _finding(b)}, state, NOW + timedelta(minutes=5), second
    )
    before = set(first.calls[0][1]["findings"])
    after = set(second.calls[0][1]["findings"])
    # Exact sets, not just `after > before` — a bare superset check would also
    # accept stale or spurious extra members and still pass.
    assert before == {a}
    assert after == {a, b}
    assert second.calls[0][1]["triggering"] == [b]


def test_new_finding_with_a_due_realert_pages_once_at_critical() -> None:
    """A growing set whose old member is also due: ONE critical page covers
    both, and both are stamped (the page told the operator about both)."""
    a, b = "failed:system:sibyl-a.service", "failed:system:sibyl-b.service"
    state = mod.apply_alert_policy({a: _finding(a)}, {}, NOW, NotifySpy())
    later = NOW + timedelta(seconds=mod.REALERT_SECONDS + 60)
    notify = NotifySpy()
    state = mod.apply_alert_policy({a: _finding(a), b: _finding(b)}, state, later, notify)
    assert notify.severities() == ["critical"]
    assert notify.calls[0][1]["triggering"] == [a, b]
    assert notify.calls[0][1]["changed"] == [b]
    assert state["findings"][a]["last_alert_at"] == later.isoformat()
    assert state["findings"][b]["last_alert_at"] == later.isoformat()


def test_stale_timer_realert_stays_warning_and_separate_from_critical() -> None:
    """Warning findings keep their own batch and family: a critical reminder
    and a stale-timer re-alert are two warning sends with distinct headers."""
    a = "failed:system:sibyl-a.service"
    t = "stale_timer:system:sibyl-t.timer"
    current = {a: _finding(a), t: _finding(t, "warning")}
    state = mod.apply_alert_policy(current, {}, NOW, NotifySpy())
    notify = NotifySpy()
    mod.apply_alert_policy(
        current, state, NOW + timedelta(seconds=mod.REALERT_SECONDS + 60), notify
    )
    assert notify.severities() == ["warning", "warning"]
    assert notify.calls[0][0].startswith("Unit liveness: 1 critical finding(s)")
    assert notify.calls[1][0].startswith("Unit liveness: 1 warning finding(s)")


def test_failed_reminder_is_retried_at_warning_not_promoted() -> None:
    """A reminder whose send failed keeps the previous delivered stamp, so the
    retry is still a re-alert (warning). Only an undelivered PAGE retries at
    critical."""
    key = "failed:system:sibyl-a.service"
    current = {key: _finding(key)}
    state = mod.apply_alert_policy(current, {}, NOW, NotifySpy())
    later = NOW + timedelta(seconds=mod.REALERT_SECONDS + 60)
    failing = NotifySpy(result=False)
    state = mod.apply_alert_policy(current, state, later, failing)
    assert failing.severities() == ["warning"]
    assert state["findings"][key]["last_alert_at"] == NOW.isoformat()
    retry = NotifySpy()
    mod.apply_alert_policy(current, state, later + timedelta(minutes=15), retry)
    assert retry.severities() == ["warning"]


def test_reminder_lands_on_the_same_incident_signature_as_the_page() -> None:
    """The warning reminder must coalesce onto the page's incident, never open
    a second one: same membership-free critical family key, same template."""
    from sibyl.monitoring.incident_signature import (
        canonical_membership_free,
        compute_signature,
    )

    a, b = "failed:system:sibyl-a.service", "failed:system:sibyl-b.service"
    current = {
        a: {**_finding(a), "summary": "system-scope unit sibyl-a.service is in failed state"},
        b: {**_finding(b), "summary": "system-scope unit sibyl-b.service is in failed state"},
    }
    page = NotifySpy()
    state = mod.apply_alert_policy(current, {}, NOW, page)
    reminder = NotifySpy()
    mod.apply_alert_policy(
        current, state, NOW + timedelta(seconds=mod.REALERT_SECONDS + 60), reminder
    )
    assert page.severities() == ["critical"]
    assert reminder.severities() == ["warning"]
    page_msg, reminder_msg = page.calls[0][0], reminder.calls[0][0]
    family = canonical_membership_free(reminder_msg)
    assert family is not None and family[0] == "unit liveness failed_units=*"
    assert compute_signature("system", None, None, page_msg) == compute_signature(
        "system", None, None, reminder_msg
    )


def test_failed_send_leaves_alert_unstamped_for_retry() -> None:
    key = "failed:system:sibyl-a.service"
    current = {key: _finding(key)}
    state = mod.apply_alert_policy(current, {}, NOW, NotifySpy(result=False))
    assert state["findings"][key]["last_alert_at"] is None
    # Next sweep (still within what would be the cooldown) retries.
    notify = NotifySpy()
    mod.apply_alert_policy(current, state, NOW + timedelta(minutes=15), notify)
    assert notify.severities() == ["critical"]


def test_corrupt_last_alert_at_treated_as_due_not_crash() -> None:
    key = "failed:system:sibyl-a.service"
    prev = {
        "findings": {key: {**_finding(key), "first_seen": NOW.isoformat(), "last_alert_at": 12345}}
    }
    notify = NotifySpy()
    state = mod.apply_alert_policy({key: _finding(key)}, prev, NOW, notify)
    assert notify.severities() == ["critical"]
    assert state["findings"][key]["last_alert_at"] == NOW.isoformat()


def test_cleared_finding_sends_recovery_notice() -> None:
    key = "failed:system:sibyl-a.service"
    prev = mod.apply_alert_policy({key: _finding(key)}, {}, NOW, NotifySpy())
    notify = NotifySpy()
    state = mod.apply_alert_policy({}, prev, NOW + timedelta(hours=1), notify)
    assert notify.severities() == ["info"]
    assert "recovered" in notify.calls[0][0]
    assert key in notify.calls[0][1]["cleared"]
    assert state["findings"] == {}
    assert state["pending_recovery"] == []


def test_corrupt_prev_state_treated_as_fresh() -> None:
    key = "failed:system:sibyl-a.service"
    notify = NotifySpy()
    state = mod.apply_alert_policy({key: _finding(key)}, {"findings": "not-a-dict"}, NOW, notify)
    assert notify.severities() == ["critical"]
    assert state["findings"][key]["first_seen"] == NOW.isoformat()


# ---------------------------------------------------------------------------
# Scope-aware clearing (unverified domains carry forward)
# ---------------------------------------------------------------------------

_SYSTEM_ONLY_VERIFIED = frozenset(
    {
        ("system", "failed_unit"),
        ("system", "stale_timer"),
        ("user", "user_manager_unreachable"),
    }
)


def test_unverified_scope_findings_carry_forward_not_cleared() -> None:
    user_key = "failed:user:sibyl-x.service"
    prev = mod.apply_alert_policy(
        {user_key: _finding(user_key, scope="user")}, {}, NOW, NotifySpy()
    )
    notify = NotifySpy()
    state = mod.apply_alert_policy(
        {}, prev, NOW + timedelta(minutes=30), notify, verified=_SYSTEM_ONLY_VERIFIED
    )
    # No recovery notice, no re-alert (still in cooldown), bookkeeping intact.
    assert notify.calls == []
    entry = state["findings"][user_key]
    assert entry["first_seen"] == NOW.isoformat()
    assert entry["last_alert_at"] == NOW.isoformat()
    assert entry["summary"] == f"summary for {user_key}"


def test_carried_finding_still_realerts_on_cooldown() -> None:
    user_key = "failed:user:sibyl-x.service"
    prev = mod.apply_alert_policy(
        {user_key: _finding(user_key, scope="user")}, {}, NOW, NotifySpy()
    )
    notify = NotifySpy()
    later = NOW + timedelta(seconds=mod.REALERT_SECONDS + 60)
    state = mod.apply_alert_policy({}, prev, later, notify, verified=_SYSTEM_ONLY_VERIFIED)
    # A carried finding is not new either: its reminder goes out at warning.
    assert notify.severities() == ["warning"]
    assert user_key in notify.calls[0][1]["findings"]
    assert state["findings"][user_key]["last_alert_at"] == later.isoformat()


def test_verified_scope_clearing_still_works() -> None:
    user_key = "failed:user:sibyl-x.service"
    prev = mod.apply_alert_policy(
        {user_key: _finding(user_key, scope="user")}, {}, NOW, NotifySpy()
    )
    notify = NotifySpy()
    state = mod.apply_alert_policy(
        {}, prev, NOW + timedelta(hours=1), notify, verified=mod.ALL_CHECK_DOMAINS
    )
    assert notify.severities() == ["info"]
    assert state["findings"] == {}


def test_user_manager_dead_does_not_clear_prior_user_findings() -> None:
    """End-to-end: a dead user manager must not 'recover' user-scope findings."""
    run1 = make_run_cmd(user_failed="sibyl-x.service loaded failed failed X\n")
    findings1, verified1, _ = mod.sweep(run1)
    prev = mod.apply_alert_policy(findings1, {}, NOW, NotifySpy(), verified=verified1)
    assert "failed:user:sibyl-x.service" in prev["findings"]

    run2 = make_run_cmd(user_dead=True)
    findings2, verified2, ran_any2 = mod.sweep(run2)
    assert ran_any2
    notify = NotifySpy()
    state = mod.apply_alert_policy(
        findings2, prev, NOW + timedelta(minutes=15), notify, verified=verified2
    )
    # The user_manager finding itself alerts (new, critical)…
    assert notify.severities() == ["critical"]
    assert mod.USER_MANAGER_KEY in notify.calls[0][1]["findings"]
    # …no recovery notice fired, and the prior user finding is carried.
    assert state["findings"]["failed:user:sibyl-x.service"]["first_seen"] == NOW.isoformat()
    assert state["pending_recovery"] == []


# ---------------------------------------------------------------------------
# Recovery retry via pending_recovery
# ---------------------------------------------------------------------------


def test_failed_recovery_send_persists_and_retries() -> None:
    key = "failed:system:sibyl-a.service"
    prev = mod.apply_alert_policy({key: _finding(key)}, {}, NOW, NotifySpy())
    # Recovery send fails → key parked under pending_recovery.
    failing = NotifySpy(result=False)
    state = mod.apply_alert_policy({}, prev, NOW + timedelta(hours=1), failing)
    assert failing.severities() == ["info"]
    assert state["pending_recovery"] == [key]
    assert state["findings"] == {}
    # Next sweep with a working notify sends the grouped recovery.
    notify = NotifySpy()
    state2 = mod.apply_alert_policy({}, state, NOW + timedelta(hours=2), notify)
    assert notify.severities() == ["info"]
    assert key in notify.calls[0][1]["cleared"]
    assert state2["pending_recovery"] == []


def test_pending_recovery_dropped_when_finding_reappears() -> None:
    key = "failed:system:sibyl-a.service"
    prev = {"findings": {}, "pending_recovery": [key]}
    notify = NotifySpy()
    state = mod.apply_alert_policy({key: _finding(key)}, prev, NOW, notify)
    # The finding is live again: alert fires, no recovery notice for it.
    assert notify.severities() == ["critical"]
    assert state["pending_recovery"] == []


# ---------------------------------------------------------------------------
# run_once end-to-end (state + status files, exit codes)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# The incident record is separate from the Slack send (review 2026-11-28)
# ---------------------------------------------------------------------------


def test_every_sweep_records_the_incident_at_the_finding_severity() -> None:
    """Inside the cooldown Slack hears nothing, but the incident is refreshed,
    at critical, so its TTL never runs out while the unit is failing."""
    key = "failed:system:sibyl-a.service"
    current = {key: _finding(key)}
    recorded = NotifySpy()
    state = mod.apply_alert_policy(current, {}, NOW, NotifySpy(), record=recorded)
    notify = NotifySpy()
    mod.apply_alert_policy(current, state, NOW + timedelta(minutes=15), notify, record=recorded)
    assert notify.calls == []
    assert recorded.severities() == ["critical", "critical"]


def test_a_reminder_goes_to_slack_at_warning_but_is_recorded_critical() -> None:
    key = "failed:system:sibyl-a.service"
    current = {key: _finding(key)}
    state = mod.apply_alert_policy(current, {}, NOW, NotifySpy(), record=NotifySpy())
    notify, recorded = NotifySpy(), NotifySpy()
    mod.apply_alert_policy(
        current,
        state,
        NOW + timedelta(seconds=mod.REALERT_SECONDS + 60),
        notify,
        record=recorded,
    )
    assert notify.severities() == ["warning"]
    assert recorded.severities() == ["critical"]
    assert recorded.calls[0][0] == notify.calls[0][0]


def test_each_finding_class_is_recorded_once_per_sweep() -> None:
    a = "failed:system:sibyl-a.service"
    t = "stale_timer:system:sibyl-t.timer"
    recorded = NotifySpy()
    mod.apply_alert_policy(
        {a: _finding(a), t: _finding(t, "warning")}, {}, NOW, NotifySpy(), record=recorded
    )
    assert recorded.severities() == ["critical", "warning"]


def test_no_findings_records_nothing() -> None:
    recorded = NotifySpy()
    mod.apply_alert_policy({}, {}, NOW, NotifySpy(), record=recorded)
    assert recorded.calls == []


def test_default_notify_sends_without_the_webhook_incident_hook(monkeypatch) -> None:
    """The webhook stack would record the event at the SEND severity (a reminder
    is warning): Slack sends must go out with its incident hook disabled."""
    from sibyl.monitoring import incident_delivery, webhooks

    seen: dict[str, Any] = {}

    class _Notifier:
        class config:  # noqa: N801 — mimics WebhookConfig's attributes
            enabled = True
            urls = ["https://hooks.example/x"]

        def notify_sync(self, event_type, message, details=None, *, severity):
            seen["sent"] = (event_type, severity)
            return True

    def from_env(*, incident_hook: Any = None) -> _Notifier:
        seen["hook"] = incident_hook
        return _Notifier()

    monkeypatch.setattr(webhooks.WebhookNotifier, "from_env", staticmethod(from_env))
    assert mod._default_notify("Unit liveness: 1 critical finding(s), 1 triggering", {}, "warning")
    assert seen["hook"] is incident_delivery._no_hook
    assert seen["sent"] == ("system", "warning")


class _TtlStore:
    """`scripts/incident_replay_harness.FakeIncidentStore` plus what the TTL close
    needs: `last_seen` per row, `ttl_due_closes`, `get`, and a log of inserts."""

    def __init__(self, clock) -> None:
        hmod = sys.modules.get("incident_replay_harness")
        if hmod is None:
            harness = importlib.util.spec_from_file_location(
                "incident_replay_harness", REPO_ROOT / "scripts" / "incident_replay_harness.py"
            )
            assert harness is not None and harness.loader is not None
            hmod = importlib.util.module_from_spec(harness)
            # Registered before exec: its dataclasses resolve their own module.
            sys.modules["incident_replay_harness"] = hmod
            harness.loader.exec_module(hmod)
        self._inner = hmod.FakeIncidentStore(clock=clock)
        self._clock = clock
        self.last_seen: dict[str, float] = {}
        self.inserted: list[tuple[int, str]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def record(self, **kw: Any) -> Any:
        res = self._inner.record(**kw)
        self.last_seen[kw["signature_hash"]] = self._clock()
        if res.inserted:
            self.inserted.append((res.id, kw["severity"]))
        return res

    def active(self) -> list[dict[str, Any]]:
        return list(self._inner._by_sig.values())

    def ttl_due_closes(self, ttl_seconds: int) -> list[int]:
        now = self._clock()
        return [
            row["id"]
            for sig, row in self._inner._by_sig.items()
            if now - self.last_seen[sig] > ttl_seconds
        ]

    def get(self, incident_id: int) -> dict[str, Any]:
        return {"id": incident_id, "gh_issue_number": None}


def test_a_unit_failing_past_ttl_and_realert_keeps_one_critical_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The review's blocker, end to end through the REAL ingress and TTL close.

    gmk's config: REALERT 7 days (604800), incident TTL 3 days (the sweep's
    default 259200). A unit fails for 10 days, swept every 15 minutes, with the
    TTL close running after each sweep. It must keep ONE open incident, at
    critical, and page critical ONCE. Before this split the warning reminder
    was also the incident's record: the TTL closed the quiet critical row on day
    3 and the day-7 reminder opened a new row at WARNING.
    """
    from unittest.mock import MagicMock

    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import IncidentIngress
    from sibyl.monitoring.incident_reconcile import run_ttl_close_sweep

    ttl_s = 259200
    monkeypatch.setattr(mod, "REALERT_SECONDS", 604800)
    t = {"now": NOW}
    store = _TtlStore(clock=lambda: t["now"].timestamp())
    projector = MagicMock()
    ingress = IncidentIngress(store=store, projector=projector)
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: ingress)

    key = "failed:system:sibyl-a.service"
    current = {
        key: {**_finding(key), "summary": "system-scope unit sibyl-a.service is in failed state"}
    }
    slack = NotifySpy()
    state: dict[str, Any] = {}
    ttl_closed = 0
    for i in range(10 * 96):
        t["now"] = NOW + timedelta(minutes=15 * i)
        state = mod.apply_alert_policy(current, state, t["now"], slack, record=_REAL_RECORD)
        ttl_closed += run_ttl_close_sweep(store, MagicMock(), ttl_seconds=ttl_s)

    assert store.inserted == [(1, "critical")], "one incident, opened at critical"
    [row] = store.active()
    assert row["severity"] == "critical"
    assert ttl_closed == 0
    # One page; the only other Slack line is the day-7 reminder, at warning.
    assert slack.severities() == ["critical", "warning"]


def test_run_once_records_through_the_default_record(tmp_path: Path, monkeypatch) -> None:
    recorded = NotifySpy()
    monkeypatch.setattr(mod, "_default_record", recorded)
    mod.run_once(
        make_run_cmd(system_failed=SYSTEM_FAILED),
        state_path=tmp_path / "state.json",
        status_path=tmp_path / "status.json",
        notify=NotifySpy(),
        now=NOW,
    )
    assert recorded.severities() == ["critical"]


def test_run_once_writes_state_and_status(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    status_path = tmp_path / "status.json"
    notify = NotifySpy()
    rc = mod.run_once(
        make_run_cmd(
            system_failed=SYSTEM_FAILED,
            user_failed=USER_FAILED,
            system_timers=SYSTEM_TIMERS,
            cadences=CADENCES,
        ),
        state_path=state_path,
        status_path=status_path,
        notify=notify,
        now=NOW,
    )
    assert rc == 0
    status = json.loads(status_path.read_text())
    assert status["sweep_ok"] is True
    assert status["counts"]["failed_units"] == 3  # backup + ibgateway + options-sleeves
    assert status["counts"]["stale_timers"] == 2  # stale-daily + unknowncad
    assert status["counts"]["critical"] == 3
    assert status["counts"]["warning"] == 2
    assert status["counts"]["user_manager_unreachable"] is False
    state = json.loads(state_path.read_text())
    assert set(state["findings"]) == {f["key"] for f in status["findings"]}
    assert notify.severities() == ["critical", "warning"]
    # Atomic writes leave no temp droppings behind.
    assert list(tmp_path.glob("*.tmp")) == []


def test_run_once_second_run_is_quiet_within_cooldown(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    status_path = tmp_path / "status.json"
    run_cmd = make_run_cmd(system_failed=SYSTEM_FAILED)
    mod.run_once(
        run_cmd, state_path=state_path, status_path=status_path, notify=NotifySpy(), now=NOW
    )
    notify = NotifySpy()
    rc = mod.run_once(
        run_cmd,
        state_path=state_path,
        status_path=status_path,
        notify=notify,
        now=NOW + timedelta(minutes=15),
    )
    assert rc == 0
    assert notify.calls == []


def test_run_once_recovery_flow(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    status_path = tmp_path / "status.json"
    mod.run_once(
        make_run_cmd(system_failed=SYSTEM_FAILED),
        state_path=state_path,
        status_path=status_path,
        notify=NotifySpy(),
        now=NOW,
    )
    notify = NotifySpy()
    mod.run_once(
        make_run_cmd(),  # everything healthy now
        state_path=state_path,
        status_path=status_path,
        notify=notify,
        now=NOW + timedelta(hours=1),
    )
    assert notify.severities() == ["info"]
    assert json.loads(state_path.read_text())["findings"] == {}


def test_blind_sweep_preserves_state_and_sends_nothing(tmp_path: Path) -> None:
    """ran_any=False must not wipe state or fire false recoveries."""
    state_path = tmp_path / "state.json"
    status_path = tmp_path / "status.json"
    # Seed real state with a finding.
    mod.run_once(
        make_run_cmd(system_failed=SYSTEM_FAILED),
        state_path=state_path,
        status_path=status_path,
        notify=NotifySpy(),
        now=NOW,
    )
    seeded = state_path.read_text()
    # Blind sweep: nothing succeeded.
    notify = NotifySpy()
    rc = mod.run_once(
        make_run_cmd(system_dead=True, user_dead=True),
        state_path=state_path,
        status_path=status_path,
        notify=notify,
        now=NOW + timedelta(minutes=15),
    )
    assert rc == 1
    assert notify.calls == []  # no alerts, no false recoveries
    assert state_path.read_text() == seeded  # state untouched
    status = json.loads(status_path.read_text())
    assert status["sweep_ok"] is False  # status still records the blind sweep


def test_run_once_exit_1_only_when_nothing_ran(tmp_path: Path) -> None:
    rc = mod.run_once(
        make_run_cmd(system_dead=True, user_dead=True),
        state_path=tmp_path / "state.json",
        status_path=tmp_path / "status.json",
        notify=NotifySpy(),
        now=NOW,
    )
    assert rc == 1
    # Blind sweep never writes the state file at all.
    assert not (tmp_path / "state.json").exists()
    # Dead user manager alone is a finding, not a sweep failure → exit 0.
    rc = mod.run_once(
        make_run_cmd(user_dead=True),
        state_path=tmp_path / "state2.json",
        status_path=tmp_path / "status2.json",
        notify=NotifySpy(),
        now=NOW,
    )
    assert rc == 0
