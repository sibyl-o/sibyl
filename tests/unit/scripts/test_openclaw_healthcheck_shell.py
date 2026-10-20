"""Behavioural tests for `scripts/openclaw_healthcheck.sh`, driven with stub binaries.

WHY. From 2026-10-14 to 10-19 the healthcheck paged "OpenClaw plugins degraded
loaded=0 < min=3" 131 times (journal of `openclaw-healthcheck.service` on gmk).
Nothing was degraded: `openclaw plugins list --json` on gmk at 2026-10-19 09:5x
EDT counted 34 `loaded` and 32 `disabled` of 66. OpenClaw 2026.9.2 no longer
prints the `│ Loaded:` / `│ Errors:` rows the script scraped out of the
human-readable `openclaw doctor`, so the scrape came back empty and the script
defaulted the empty value to 0. An unreadable answer was reported as a measured
zero.

In the same window the journal shows 90 `ok: loaded=0 errors=0` lines, each
preceded by `line 40: 1.64555e+10: syntax error: invalid arithmetic operator`:
awk printed the uptime in microseconds in exponent form, the arithmetic error
aborted the top-level `if` that held `alert` and `exit 3`, and the script fell
through to "ok". A degraded gateway reported healthy.

Meanwhile the gateway's own agent failed every hourly heartbeat
("Embedded agent failed before reply: Prompt is too long", 127 times) and the
healthcheck could not see it. These tests pin:

* the plugin count and error count come from `--json` output (flags checked
  against `openclaw plugins list --help` / `openclaw plugins doctor --help`,
  OpenClaw 2026.9.2 (3928bad) on gmk);
* an absent binary or an unparseable answer is its own alert, "OpenClaw
  healthcheck broken", never `loaded=0`;
* the grace-window arithmetic survives a fractional uptime;
* repeated heartbeat failures alert once per state change, with a cool-down,
  independent of the 1 h suppress file the other alerts keep using.

Every external command (`systemctl`, `curl`, `openclaw`, `journalctl`,
`timeout`, `stat`) is a stub, so the suite runs the same on a Mac and on the
Linux runner.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "openclaw_healthcheck.sh"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the script parses with jq")

_HEARTBEAT_FAIL = "Embedded agent failed before reply: Prompt is too long"

# An active gateway always has lines in a 3 h window: on gmk 2026-10-14 02:01 ..
# 10-19 10:33 EDT, 5,274 lines with a largest gap of 168 s (0 gaps over 600 s).
# A window with none is a read that saw nothing, not a quiet heartbeat.
_QUIET = "2026-10-19T09:17:16.386-04:00 [ws] res channels.status 344ms\n"


def _plugins_list(loaded: int, disabled: int = 32) -> str:
    """The `openclaw plugins list --json` shape measured on gmk (top-level keys
    diagnostics, plugins, registry, workspaceDir, workspaceScope)."""
    plugins = [{"id": f"p{i}", "enabled": True, "status": "loaded"} for i in range(loaded)]
    plugins += [{"id": f"d{i}", "enabled": False, "status": "disabled"} for i in range(disabled)]
    return json.dumps(
        {
            "workspaceDir": "/home/sibyl/sibyl",
            "workspaceScope": "selected",
            "registry": {"source": "persisted", "diagnostics": []},
            "diagnostics": [],
            "plugins": plugins,
        }
    )


def _plugins_list_with_errors(loaded: int, broken: int) -> str:
    """Enabled plugins whose status is not `loaded` must not count."""
    doc = json.loads(_plugins_list(loaded, disabled=0))
    doc["plugins"] += [{"id": f"e{i}", "enabled": True, "status": "error"} for i in range(broken)]
    return json.dumps(doc)


def _plugins_doctor(errors: list[str]) -> str:
    """The `openclaw plugins doctor --json` shape measured on gmk."""
    return json.dumps(
        {
            "ok": not errors,
            "pluginErrors": [
                {"id": e, "failurePhase": "load", "error": "SyntaxError: x", "source": "~/x"}
                for e in errors
            ],
            "diagnostics": [],
            "sourceShadowing": [],
            "compatibility": [],
            "configurationWarnings": [],
        }
    )


# The 2026.9.2 human doctor prints no "│ Loaded:" row. This is what the old
# scrape read; the fixed script never calls bare `openclaw doctor`.
_HUMAN_DOCTOR = (
    "OpenClaw 2026.9.2 (3928bad)\n│\n◇  Plugins (34/66 enabled)\n│\n└  Doctor complete.\n"
)


def _write(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(0o755)
    return path


def _q(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


class Host:
    """A stubbed gmk. Each `run()` executes the script once and returns the result."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.sent = tmp_path / "sent.txt"
        self.calls = tmp_path / "calls.txt"
        self.data = tmp_path / "data"
        self.data.mkdir()
        self.uptime = tmp_path / "uptime"
        # Defaults: a healthy gateway, out of its grace window.
        self.set(
            list_out=_plugins_list(34),
            list_rc=0,
            doctor_out=_plugins_doctor([]),
            doctor_rc=0,
            journal=_QUIET,
            journal_rc=0,
            journal_err="",
            notify_rc=0,
            enter_mono="0",
        )
        self.uptime.write_text("16455.53 1000.00\n")
        jq = shutil.which("jq")
        assert jq
        os.symlink(jq, self.bin / "jq")
        self._stubs()
        self.openclaw_on_path = True

    def set(self, **kw: object) -> None:
        for k, v in kw.items():
            (self.data / k).write_text(str(v))

    def _stubs(self) -> None:
        d = _q(str(self.data))
        calls = _q(str(self.calls))
        _write(
            self.bin / "systemctl",
            f"""#!/usr/bin/env bash
echo "systemctl $*" >>{calls}
case "$*" in
  *is-active*) exit 0 ;;
  *ActiveEnterTimestampMonotonic*) cat {d}/enter_mono; echo; exit 0 ;;
esac
exit 0
""",
        )
        _write(self.bin / "curl", "#!/usr/bin/env bash\nprintf 200\n")
        # `date +%s` reads a pinned clock when one is set; anything else is real.
        _write(
            self.bin / "date",
            f"""#!/usr/bin/env bash
if [ "$1" = "+%s" ] && [ -s {d}/now ]; then cat {d}/now; echo; exit 0; fi
exec /bin/date "$@"
""",
        )
        _write(
            self.bin / "timeout",
            f'#!/usr/bin/env bash\necho "timeout $*" >>{calls}\nshift\nexec "$@"\n',
        )
        _write(
            self.bin / "journalctl",
            f"""#!/usr/bin/env bash
echo "journalctl $*" >>{calls}
cat {d}/journal
cat {d}/journal_err >&2
exit "$(cat {d}/journal_rc)"
""",
        )
        # `stat -c %Y FILE` (GNU) on any host.
        _write(
            self.bin / "stat",
            f"#!{sys.executable}\nimport os, sys\nprint(int(os.stat(sys.argv[-1]).st_mtime))\n",
        )
        self.openclaw = _write(
            self.tmp / "openclaw",
            f"""#!/usr/bin/env bash
echo "openclaw $*" >>{calls}
case "$*" in
  "plugins list --json") cat {d}/list_out; exit "$(cat {d}/list_rc)" ;;
  "plugins doctor --json")
     echo "[plugins] firecrawl failed to load" >&2
     cat {d}/doctor_out; exit "$(cat {d}/doctor_rc)" ;;
  doctor*) printf '%s' {_q(_HUMAN_DOCTOR)}; exit 0 ;;
esac
exit 2
""",
        )
        _write(
            self.tmp / "notify.sh",
            f"""#!/usr/bin/env bash
{{ echo "SUBJECT: $1"; echo "$2"; echo "FAST=${{SIBYL_TELEGRAM_FAST:-unset}}"; echo "---"; }} >>{_q(str(self.sent))}
rc="$(cat {_q(str(self.data))}/notify_rc)"
# A list of rcs, one per call: pop the first; the last one sticks.
set -- $rc
[ $# -gt 1 ] && {{ shift; echo "$*" >{_q(str(self.data))}/notify_rc; }}
exit "${{rc%% *}}"
""",
        )

    def run(self, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        link = self.bin / "openclaw"
        if self.openclaw_on_path and not link.exists():
            os.symlink(self.openclaw, link)
        if not self.openclaw_on_path and link.exists():
            link.unlink()
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.home),
            "OPENCLAW_HC_STATE_DIR": str(self.state),
            "OPENCLAW_HC_NOTIFY": str(self.tmp / "notify.sh"),
            "OPENCLAW_HC_UPTIME_FILE": str(self.uptime),
        }
        env.update(extra_env or {})
        bash = shutil.which("bash") or "/bin/bash"
        return subprocess.run(
            [bash, str(_SCRIPT)], env=env, capture_output=True, text=True, timeout=60
        )

    def alerts(self) -> list[str]:
        if not self.sent.exists():
            return []
        return [b.strip() for b in self.sent.read_text().split("---") if b.strip()]

    def subjects(self) -> list[str]:
        return [a.splitlines()[0].removeprefix("SUBJECT: ") for a in self.alerts()]

    def run_n(self, n: int) -> list[subprocess.CompletedProcess[str]]:
        return [self.run() for _ in range(n)]


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def _no_bash_errors(r: subprocess.CompletedProcess[str]) -> None:
    out = r.stdout + r.stderr
    assert "syntax error" not in out, out
    assert "unbound variable" not in out, out
    assert "command not found" not in out, out


# ── plugin count / errors from machine output ────────────────────────────────


def test_gmk_2026_10_19_shape_is_healthy_not_loaded_zero(host: Host) -> None:
    """34 loaded of 66, no plugin errors, no heartbeat failures: exit 0, no alert."""
    for r in host.run_n(4):
        _no_bash_errors(r)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "ok: loaded=34 errors=0" in r.stdout
    assert host.alerts() == []


def test_the_count_is_loaded_status_not_enabled_or_total(host: Host) -> None:
    """Only `status == "loaded"` counts: two loaded among many disabled is degraded."""
    host.set(list_out=_plugins_list(2, disabled=64))
    rs = host.run_n(3)
    assert [r.returncode for r in rs] == [3, 3, 3]
    assert host.subjects() == ["OpenClaw plugins degraded"]
    assert "loaded=2 < min=3" in host.alerts()[0]


def test_enabled_but_not_loaded_does_not_count(host: Host) -> None:
    host.set(list_out=_plugins_list_with_errors(2, broken=40))
    host.run_n(3)
    assert host.subjects() == ["OpenClaw plugins degraded"]
    assert "loaded=2 < min=3" in host.alerts()[0]


def test_exactly_min_loaded_is_healthy(host: Host) -> None:
    host.set(list_out=_plugins_list(3, disabled=0))
    r = host.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.alerts() == []


def test_plugin_load_errors_alert_and_name_the_plugin(host: Host) -> None:
    """`plugins doctor --json` exits 1 when ok=false (measured on gmk); that is a
    parsed answer with one error, not a broken healthcheck."""
    host.set(doctor_out=_plugins_doctor(["firecrawl"]), doctor_rc=1)
    rs = host.run_n(3)
    assert [r.returncode for r in rs] == [4, 4, 4]
    assert host.subjects() == ["OpenClaw plugin errors"]
    assert "errors=1" in host.alerts()[0]
    assert "firecrawl" in host.alerts()[0]


def test_never_calls_the_human_doctor(host: Host) -> None:
    host.run()
    assert "openclaw doctor" not in host.calls.read_text()


# ── an unreadable answer is its own alert ───────────────────────────────────


@pytest.mark.parametrize(
    "list_out,list_rc,doctor_out,doctor_rc",
    [
        ("not json at all", 0, _plugins_doctor([]), 0),
        ("", 1, _plugins_doctor([]), 0),
        (json.dumps({"diagnostics": []}), 0, _plugins_doctor([]), 0),  # no plugins array
        (json.dumps({"plugins": "x"}), 0, _plugins_doctor([]), 0),
        (_plugins_list(34), 0, "garbage", 1),
        (_plugins_list(34), 0, json.dumps({"ok": True}), 0),  # no pluginErrors array
        (_plugins_list(34), 0, "", 0),
    ],
    ids=[
        "list-not-json",
        "list-empty-rc1",
        "list-no-plugins",
        "list-plugins-not-array",
        "doctor-not-json",
        "doctor-no-pluginErrors",
        "doctor-empty",
    ],
)
def test_unparseable_plugin_output_is_healthcheck_broken(
    host: Host, list_out: str, list_rc: int, doctor_out: str, doctor_rc: int
) -> None:
    host.set(list_out=list_out, list_rc=list_rc, doctor_out=doctor_out, doctor_rc=doctor_rc)
    rs = host.run_n(3)
    for r in rs:
        _no_bash_errors(r)
        assert r.returncode == 6, r.stdout + r.stderr
        assert "loaded=0" not in r.stdout
    assert host.subjects() == ["OpenClaw healthcheck broken"]


def test_missing_openclaw_binary_is_healthcheck_broken(host: Host) -> None:
    host.openclaw_on_path = False
    rs = host.run_n(3)
    for r in rs:
        assert r.returncode == 6, r.stdout + r.stderr
        assert "loaded=0" not in r.stdout
    assert host.subjects() == ["OpenClaw healthcheck broken"]
    assert "openclaw binary not found" in host.alerts()[0]


def test_openclaw_found_under_nvm_when_not_on_path(host: Host) -> None:
    """A manual run from an ssh shell has no nvm bin on PATH; the unit sets it."""
    host.openclaw_on_path = False
    nvm_bin = host.home / ".nvm" / "versions" / "node" / "v24.15.0" / "bin"
    nvm_bin.mkdir(parents=True)
    os.symlink(host.openclaw, nvm_bin / "openclaw")
    r = host.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.alerts() == []


def test_openclaw_bin_override_wins(host: Host) -> None:
    host.openclaw_on_path = False
    r = host.run({"OPENCLAW_BIN": str(host.openclaw)})
    assert r.returncode == 0, r.stdout + r.stderr


# ── the grace window must not fail open ──────────────────────────────────────


def test_fractional_uptime_does_not_turn_degraded_into_ok(host: Host) -> None:
    """gmk 10-14 06:35: `1.64555e+10: syntax error` then `ok: loaded=0`. A gateway
    that entered active long ago is out of grace; degraded must alert."""
    host.set(list_out=_plugins_list(1), enter_mono="1000000000")  # 1000 s after boot
    rs = host.run_n(3)
    for r in rs:
        _no_bash_errors(r)
        assert r.returncode == 3, r.stdout + r.stderr
        assert "ok:" not in r.stdout
    assert host.subjects() == ["OpenClaw plugins degraded"]


@pytest.mark.parametrize("enter_mono", ["", "n/a", "12.5"])
def test_unreadable_gateway_start_time_is_not_a_grace_window(host: Host, enter_mono: str) -> None:
    host.set(list_out=_plugins_list(1), enter_mono=enter_mono)
    for r in host.run_n(3):
        _no_bash_errors(r)
        assert r.returncode == 3, r.stdout + r.stderr
    assert host.subjects() == ["OpenClaw plugins degraded"]


def test_a_gateway_never_active_is_not_in_grace_on_a_fresh_boot(host: Host) -> None:
    """ActiveEnterTimestampMonotonic=0 means never entered; 120 s of uptime must
    not read as "entered 120 s ago"."""
    host.uptime.write_text("120.50 10.00\n")
    host.set(list_out=_plugins_list(1), enter_mono="0")
    host.run_n(3)
    assert host.subjects() == ["OpenClaw plugins degraded"]


def test_unreadable_uptime_is_not_a_grace_window(host: Host) -> None:
    host.uptime.unlink()
    host.set(list_out=_plugins_list(1), enter_mono="1000000000")
    for r in host.run_n(3):
        _no_bash_errors(r)
        assert r.returncode == 3, r.stdout + r.stderr
    assert host.subjects() == ["OpenClaw plugins degraded"]


def test_grace_window_still_holds_alerts_after_a_recent_restart(host: Host) -> None:
    # uptime 16455.53 s; gateway active since 16400 s -> 55 s ago, inside 300 s.
    host.set(list_out=_plugins_list(1), enter_mono="16400000000")
    rs = host.run_n(3)
    for r in rs:
        _no_bash_errors(r)
        assert r.returncode == 3
        assert "grace window" in r.stdout
    assert host.alerts() == []


def test_grace_window_ends_at_300s(host: Host) -> None:
    # 16455.53 - 16155 = 300.53 s: just outside.
    host.set(list_out=_plugins_list(1), enter_mono="16155000000")
    host.run_n(3)
    assert host.subjects() == ["OpenClaw plugins degraded"]


# ── existing suppress-file behaviour is kept ─────────────────────────────────


def test_suppress_file_still_rate_limits_plugin_alerts(host: Host) -> None:
    host.set(list_out=_plugins_list(1))
    host.run_n(6)
    assert host.subjects() == ["OpenClaw plugins degraded"]
    sup = host.state / "openclaw-healthcheck-suppressed"
    assert sup.exists()
    old = time.time() - 3700
    os.utime(sup, (old, old))
    host.run()
    assert host.subjects() == ["OpenClaw plugins degraded"] * 2


def test_healthy_run_clears_suppress_and_failcount(host: Host) -> None:
    host.set(list_out=_plugins_list(1))
    host.run_n(3)
    host.set(list_out=_plugins_list(34))
    assert host.run().returncode == 0
    assert not (host.state / "openclaw-healthcheck-suppressed").exists()
    assert not (host.state / "openclaw-healthcheck-failcount").exists()


def test_alerts_use_the_fast_bot_api_path(host: Host) -> None:
    host.set(list_out=_plugins_list(1))
    host.run_n(3)
    assert "FAST=1" in host.alerts()[0]


# ── heartbeat failures: once per state change ────────────────────────────────


def _journal(n: int) -> str:
    return (
        "".join(f"2026-10-19T0{7 + i}:17:16.102-04:00 {_HEARTBEAT_FAIL}\n" for i in range(n))
        + "2026-10-19T09:17:16.386-04:00 [telegram] outbound send ok\n"
    )


def test_repeated_heartbeat_failure_alerts_once_not_per_run(host: Host) -> None:
    host.set(journal=_journal(3))
    rs = host.run_n(6)
    for r in rs:
        _no_bash_errors(r)
        assert r.returncode == 7, r.stdout + r.stderr
    assert host.subjects() == ["OpenClaw agent heartbeat failing"]
    body = host.alerts()[0]
    assert "3 " in body and "Prompt is too long" in body


def test_heartbeat_alert_reads_the_gateway_unit_over_3h(host: Host) -> None:
    host.set(journal=_journal(3))
    host.run()
    jc = [ln for ln in host.calls.read_text().splitlines() if ln.startswith("journalctl")]
    assert len(jc) == 1
    args = jc[0].split()
    assert "--user" in args
    assert "openclaw-gateway.service" in args
    assert "--since" in args and args[args.index("--since") + 1] == "-3h"


def test_a_single_heartbeat_failure_is_not_repeated(host: Host) -> None:
    host.set(journal=_journal(1))
    r = host.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.alerts() == []


def test_two_failures_is_repeated(host: Host) -> None:
    host.set(journal=_journal(2))
    assert host.run().returncode == 7
    assert host.subjects() == ["OpenClaw agent heartbeat failing"]


_T0 = 1_760_000_000


def test_heartbeat_recovery_alerts_once_after_cooldown(host: Host) -> None:
    host.set(journal=_journal(3), now=_T0)
    host.run()
    host.set(journal=_QUIET, now=_T0 + 3599)
    # Inside the 1 h cool-down: the recovery is held, not dropped.
    r = host.run()
    assert r.returncode == 0
    assert host.subjects() == ["OpenClaw agent heartbeat failing"]
    assert "cool-down" in r.stdout
    host.set(now=_T0 + 3600)  # the boundary itself is outside the cool-down
    host.run_n(3)
    assert host.subjects() == [
        "OpenClaw agent heartbeat failing",
        "OpenClaw agent heartbeat recovered",
    ]
    assert (host.state / "openclaw-healthcheck-heartbeat").read_text() == f"ok {_T0 + 3600}\n"


def test_persistent_failure_does_not_realert_after_the_cooldown(host: Host) -> None:
    host.set(journal=_journal(3), now=_T0)
    host.run()
    for k in range(1, 6):
        host.set(now=_T0 + k * 7200)
        assert host.run().returncode == 7
    assert host.subjects() == ["OpenClaw agent heartbeat failing"]


def test_flapping_inside_the_cooldown_is_held_then_settles(host: Host) -> None:
    host.set(journal=_journal(3), now=_T0)
    host.run()
    host.set(journal=_QUIET, now=_T0 + 600)
    host.run()
    host.set(journal=_journal(3), now=_T0 + 1200)
    host.run()
    host.set(now=_T0 + 9000)
    host.run()
    # Back to the state last alerted: nothing more to say.
    assert host.subjects() == ["OpenClaw agent heartbeat failing"]


@pytest.mark.parametrize(
    "content,expected",
    [
        ("garbage 123\n", []),
        ("failing 1.5\n", ["OpenClaw agent heartbeat recovered"]),
        ("failing\n", ["OpenClaw agent heartbeat recovered"]),
        ("", []),
    ],
    ids=["unknown-state", "fractional-ts", "no-ts", "empty"],
)
def test_a_corrupt_heartbeat_state_file_is_read_safely(
    host: Host, content: str, expected: list[str]
) -> None:
    (host.state / "openclaw-healthcheck-heartbeat").write_text(content)
    host.set(now=_T0)
    r = host.run()
    _no_bash_errors(r)
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.subjects() == expected


def test_heartbeat_alert_ignores_the_shared_suppress_file(host: Host) -> None:
    """A plugin alert within the hour must not swallow the heartbeat state change,
    and the heartbeat alert must not arm the shared suppress file."""
    (host.state / "openclaw-healthcheck-suppressed").touch()
    host.set(journal=_journal(3))
    host.run()
    assert host.subjects() == ["OpenClaw agent heartbeat failing"]


def test_heartbeat_alert_does_not_arm_the_suppress_file(host: Host) -> None:
    host.set(journal=_journal(3), list_out=_plugins_list(1))
    host.run_n(3)
    assert host.subjects() == [
        "OpenClaw agent heartbeat failing",
        "OpenClaw plugins degraded",
    ]


def test_heartbeat_failure_with_degraded_plugins_still_alerts(host: Host) -> None:
    host.set(journal=_journal(3), list_out="not json")
    r = host.run()
    assert r.returncode == 6
    assert host.subjects() == ["OpenClaw agent heartbeat failing"]


def test_first_run_with_a_healthy_heartbeat_says_nothing(host: Host) -> None:
    host.run_n(3)
    assert host.alerts() == []


def test_unreadable_gateway_journal_is_healthcheck_broken(host: Host) -> None:
    host.set(journal_rc=1)
    rs = host.run_n(3)
    for r in rs:
        assert r.returncode == 6, r.stdout + r.stderr
    assert host.subjects() == ["OpenClaw healthcheck broken"]
    assert "journal" in host.alerts()[0]


# ── verify round 1 (2026-10-19): fold ───────────────────────────────────────


def _hb_state(host: Host) -> str | None:
    f = host.state / "openclaw-healthcheck-heartbeat"
    return f.read_text() if f.exists() else None


def test_a_failed_heartbeat_send_is_not_recorded_and_is_retried(host: Host) -> None:
    """F1: notify failing must not record "failing" — the next run retries."""
    host.set(journal=_journal(3), now=_T0, notify_rc="1 1 0")
    r1 = host.run()
    assert r1.returncode == 7
    assert "telegram_notify failed" in r1.stdout
    assert _hb_state(host) is None
    host.set(now=_T0 + 120)
    host.run()
    assert _hb_state(host) is None
    host.set(now=_T0 + 240)
    host.run()
    assert _hb_state(host) == f"failing {_T0 + 240}\n"
    host.set(now=_T0 + 360)
    host.run()
    assert host.subjects() == ["OpenClaw agent heartbeat failing"] * 3


def test_a_failed_recovery_send_keeps_the_failing_state(host: Host) -> None:
    (host.state / "openclaw-healthcheck-heartbeat").write_text(f"failing {_T0}\n")
    host.set(now=_T0 + 7200, notify_rc="1")
    host.run()
    assert _hb_state(host) == f"failing {_T0}\n"


def test_an_unreadable_notifier_does_not_record_the_heartbeat_state(host: Host) -> None:
    host.set(journal=_journal(3), now=_T0)
    host.run({"OPENCLAW_HC_NOTIFY": str(host.tmp / "no-such-notify.sh")})
    assert _hb_state(host) is None


def test_a_failed_plugin_alert_send_still_arms_the_suppress_file(host: Host) -> None:
    """Existing alert() behaviour is unchanged: a failed send still rate-limits."""
    host.set(list_out=_plugins_list(1), notify_rc="1")
    host.run_n(4)
    assert (host.state / "openclaw-healthcheck-suppressed").exists()
    assert host.subjects() == ["OpenClaw plugins degraded"]


def _nvm_openclaw(host: Host, version: str, works: bool) -> Path:
    """An nvm openclaw that, like the real `#!/usr/bin/env node` one, needs ITS
    OWN directory's `node` on PATH (gmk's /usr/bin/node is v20, which it refuses)."""
    nvm_bin = host.home / ".nvm" / "versions" / "node" / version / "bin"
    nvm_bin.mkdir(parents=True)
    _write(nvm_bin / "node", "#!/usr/bin/env bash\nexit 0\n")
    body = (
        f'[ "$(command -v node)" = {_q(str(nvm_bin / "node"))} ] || '
        '{ echo "Node.js >=24.15.0 is required (current: v20.19.2)" >&2; exit 1; }\n'
    )
    if works:
        body += f'exec {_q(str(host.openclaw))} "$@"\n'
    else:
        body += "exit 1\n"
    return _write(nvm_bin / "openclaw", "#!/usr/bin/env bash\n" + body)


def test_nvm_fallback_runs_with_its_own_node_on_path(host: Host) -> None:
    """F2: gmk 10-19, ssh PATH: rc=1 "Node.js ... required (current: v20.19.2)"."""
    host.openclaw_on_path = False
    _nvm_openclaw(host, "v24.15.0", works=True)
    r = host.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.alerts() == []


def test_nvm_fallback_picks_the_highest_version_not_the_last_by_text(host: Host) -> None:
    host.openclaw_on_path = False
    _nvm_openclaw(host, "v24.15.0", works=True)
    _nvm_openclaw(host, "v9.11.2", works=False)
    r = host.run()
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_last_failure_excerpt_is_cut_on_characters_not_bytes(host: Host) -> None:
    """F3: GNU cut -c counts bytes; 300 bytes of "é" split a character (gmk)."""
    line = f"2026-10-19T07:17:16.102-04:00 {_HEARTBEAT_FAIL} x" + "é" * 400
    host.set(journal=f"{line}\n{line}\n")
    host.run()
    raw = host.sent.read_bytes()
    text = raw.decode("utf-8")  # strict: a split character raises
    last = text.split("Last: ", 1)[1].split("\nFAST=")[0]
    assert len(last) == 300
    assert last.endswith("é")


def test_the_last_failure_excerpt_cannot_break_markdown(host: Host) -> None:
    """telegram_notify posts parse_mode=Markdown; an unpaired _ * ` [ is a 400."""
    line = f"2026-10-19T07:17:16Z {_HEARTBEAT_FAIL}: bad_tool *x `y [z"
    host.set(journal=f"{line}\n{line}\n")
    host.run()
    last = host.alerts()[0].split("Last: ", 1)[1].splitlines()[0]
    assert not set(last) & set("_*`[")
    assert "bad tool  x  y  z" in last


@pytest.mark.parametrize(
    "journal",
    ["", "No journal files were opened due to insufficient permissions.\n", "-- No entries --\n"],
    ids=["empty", "no-permission", "no-entries"],
)
def test_a_journal_read_that_saw_no_gateway_lines_is_healthcheck_broken(
    host: Host, journal: str
) -> None:
    """F4: rc 0 with nothing read is not "0 failures"."""
    host.set(journal=journal)
    rs = host.run_n(3)
    for r in rs:
        _no_bash_errors(r)
        assert r.returncode == 6, r.stdout + r.stderr
        assert "ok:" not in r.stdout
    assert host.subjects() == ["OpenClaw healthcheck broken"]
    assert "journal" in host.alerts()[0]


# ── panel round 1 (2026-10-19): fold ───────────────────────────────────────


def test_plugin_error_ids_cannot_break_markdown(host: Host) -> None:
    """An id with _ * ` [ would make the parse_mode=Markdown send a 400, and
    alert() arms the suppress file whether or not the send landed."""
    host.set(doctor_out=_plugins_doctor(["sibyl_mcp", "a*b", "c`d", "[e"]), doctor_rc=1)
    host.run_n(3)
    body = host.alerts()[0]
    assert "errors=4" in body
    assert not set(body.splitlines()[1]) & set("_*`[")
    assert "sibyl mcp" in body


def test_a_journal_read_error_line_cannot_break_markdown(host: Host) -> None:
    host.set(journal="", journal_err="Failed to open [journal_x]: `*`\n", journal_rc=1)
    host.run_n(3)
    body = host.alerts()[0].splitlines()[1]
    assert "Failed to open" in body
    assert not set(body) & set("_*`[")


@pytest.mark.parametrize(
    "err",
    [
        "No journal files were opened due to insufficient permissions.\n",
        "Warning: Journal file /var/log/journal/x/user-1000.journal corrupted, ignoring file.\n",
    ],
    ids=["no-permission-on-stderr", "corrupt-warning-on-stderr"],
)
def test_journal_stderr_is_not_a_gateway_line(host: Host, err: str) -> None:
    """Only stdout carries gateway lines; a diagnostic on stderr with rc 0 and an
    empty stdout is a read that saw nothing (gmk healthy read: 0 stderr lines)."""
    host.set(journal="", journal_err=err)
    rs = host.run_n(3)
    for r in rs:
        assert r.returncode == 6, r.stdout + r.stderr
    assert host.subjects() == ["OpenClaw healthcheck broken"]
    assert err.split()[0] in host.alerts()[0]


def test_journal_stderr_beside_real_lines_is_still_read(host: Host) -> None:
    host.set(journal=_journal(3), journal_err="Warning: something benign\n")
    assert host.run().returncode == 7
    assert host.subjects() == ["OpenClaw agent heartbeat failing"]


def test_the_journal_read_is_time_limited(host: Host) -> None:
    """The unit has TimeoutStartUSec=infinity (gmk 10-19): a hung journalctl would
    hold the oneshot activating and the timer would never fire again."""
    host.run()
    lines = host.calls.read_text().splitlines()
    assert any(ln.startswith("timeout ") and " journalctl " in f" {ln} " for ln in lines), lines


def test_a_state_write_failure_is_not_a_journal_read_failure(host: Host) -> None:
    """A delivered alert whose state cannot be written must not turn into exit 6
    "cannot read the openclaw-gateway journal"."""
    (host.state / "openclaw-healthcheck-heartbeat").mkdir()
    host.set(journal=_journal(3), now=_T0)
    r = host.run()
    assert r.returncode == 7, r.stdout + r.stderr
    assert "cannot write" in r.stdout
    assert host.subjects() == ["OpenClaw agent heartbeat failing"]


@pytest.mark.parametrize(
    "name,value",
    [
        ("OPENCLAW_HEARTBEAT_FAIL_MIN", "2x"),
        ("OPENCLAW_HEARTBEAT_FAIL_MIN", "abc"),
        ("OPENCLAW_HEARTBEAT_FAIL_MIN", "0"),
        ("OPENCLAW_HEARTBEAT_COOLDOWN_SECS", "1h"),
        ("OPENCLAW_MIN_PLUGINS", "three"),
    ],
)
def test_a_bad_numeric_setting_is_healthcheck_broken(host: Host, name: str, value: str) -> None:
    """`(( fails >= 2x ))` is a syntax error that makes the `if` false: failing
    heartbeat reported ok. "abc" under set -u aborts with no alert at all."""
    host.set(journal=_journal(3))
    rs = [host.run({name: value}) for _ in range(3)]
    for r in rs:
        assert r.returncode == 6, r.stdout + r.stderr
        assert "ok:" not in r.stdout
    assert host.subjects() == ["OpenClaw healthcheck broken"]
    # Sent with _ as spaces (Markdown-safe); the journal log keeps the raw name.
    assert name.replace("_", " ") in host.alerts()[0]
    assert f"{name}={value}" in rs[-1].stdout


def test_a_future_heartbeat_timestamp_does_not_hold_the_cooldown(host: Host) -> None:
    """A clock stepped back must not hold a state change until it catches up."""
    (host.state / "openclaw-healthcheck-heartbeat").write_text(f"ok {_T0 + 10**6}\n")
    host.set(journal=_journal(3), now=_T0)
    host.run()
    assert host.subjects() == ["OpenClaw agent heartbeat failing"]


def test_plugin_alerts_wait_for_three_consecutive_failures(host: Host) -> None:
    host.set(list_out=_plugins_list(1))
    host.run_n(2)
    assert host.alerts() == []
    host.run()
    assert host.subjects() == ["OpenClaw plugins degraded"]


def test_an_exit_7_run_still_clears_the_plugin_failcount(host: Host) -> None:
    host.set(list_out=_plugins_list(1))
    host.run_n(2)
    assert (host.state / "openclaw-healthcheck-failcount").exists()
    host.set(list_out=_plugins_list(34), journal=_journal(3))
    assert host.run().returncode == 7
    assert not (host.state / "openclaw-healthcheck-failcount").exists()
    assert not (host.state / "openclaw-healthcheck-suppressed").exists()


def test_no_alert_body_carries_markdown_specials(host: Host) -> None:
    """The not-found body names OPENCLAW_BIN and a */bin glob: one _ and one *,
    both unpaired. Every body is made plain at the send; the log keeps it raw."""
    host.openclaw_on_path = False
    rs = host.run_n(3)
    sent = host.alerts()[0].splitlines()[1]
    assert "openclaw binary not found" in sent
    assert not set(sent) & set("_*`[")
    assert "OPENCLAW_BIN" in rs[-1].stdout
