"""OPS #2486: the weekly crypto DL-cohort retrain reported result=oom-kill.

Root cause (gmk journal, 2026-07-26): ``tft`` trained fine, then ``mamba``'s
training child exceeded the unit's ``MemoryMax`` cgroup cap and was OOM-killed.
``scripts/retrain_dl_experts_weekly.sh`` trains each arch in its OWN child
process precisely so ONE arch's failure is caught and the remaining arches
still train (OPS #2289). But systemd's DEFAULT ``OOMPolicy=stop`` defeats that:
when the kernel cgroup OOM-killer kills one arch's child, systemd terminates
the whole unit's MAIN process — the bash driver — with SIGTERM ("Main process
exited, ... status=15/TERM"), so every arch after the OOM never runs and the
unit reports ``failed``/``oom-kill``.

The fix is ``OOMPolicy=continue``: systemd logs the child OOM but keeps the unit
running, so the shell loop's per-arch fail-soft (skip the arch, flip RC=1, fire
the Slack alert) actually takes effect — a single arch pressing the cap now
costs that one arch, not the whole cohort. ``memory.oom.group`` stays 0 (only
``OOMPolicy=kill`` sets it to 1), so the kernel kills just the offending child,
never the bash parent that drives the loop.

Parse-only: this NEVER starts the unit — it guards the unit-file contract so a
future edit can't silently revert to the default ``OOMPolicy=stop``. Mirrors the
``test_retrain_root_env.py`` parse-only pattern.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT = REPO_ROOT / "deploy" / "systemd" / "sibyl-retrain-dl-experts.service"
SCRIPT = REPO_ROOT / "scripts" / "retrain_dl_experts_weekly.sh"


def _service_lines(content: str) -> list[str]:
    """Lines inside the ``[Service]`` section (raw, not via configparser)."""
    lines: list[str] = []
    in_service = False
    for raw in content.splitlines():
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_service = stripped == "[Service]"
            continue
        if in_service:
            lines.append(raw)
    return lines


def _directive(lines: list[str], key: str) -> list[str]:
    """Every value assigned to a systemd directive, in file order."""
    prefix = f"{key}="
    return [s[len(prefix) :] for line in lines if (s := line.strip()).startswith(prefix)]


def _service() -> list[str]:
    assert UNIT.is_file(), f"{UNIT} missing"
    return _service_lines(UNIT.read_text())


def test_oom_policy_is_continue() -> None:
    """The fix: OOMPolicy=continue lets one arch's OOM-kill NOT abort the unit."""
    assert _directive(_service(), "OOMPolicy") == ["continue"], (
        "sibyl-retrain-dl-experts.service must set OOMPolicy=continue — the default "
        "`stop` terminates the whole unit (SIGTERM to the bash driver) when one arch's "
        "child is OOM-killed, defeating the per-arch fail-soft loop (OPS #2486/#2289)"
    )


def test_oom_policy_not_stop_or_kill() -> None:
    """`stop` (the default) nukes the unit on a per-arch OOM; `kill` sets
    memory.oom.group=1 and takes the bash parent down too. Neither is allowed."""
    policy = _directive(_service(), "OOMPolicy")
    assert "stop" not in policy and "kill" not in policy, (
        f"OOMPolicy must not be stop/kill (defeats per-arch isolation): {policy}"
    )


def test_memory_cap_is_set() -> None:
    """The cgroup cap is the precondition the fix guards: it is what makes a
    per-arch OOM-kill possible in the first place. If it is ever removed, the
    OOMPolicy=continue rationale (and this test's premise) no longer holds."""
    assert _directive(_service(), "MemoryMax"), (
        "MemoryMax must remain set — OOMPolicy=continue only matters because the "
        "cgroup cap can OOM-kill a single arch's child"
    )


def test_script_still_isolates_and_continues_per_arch() -> None:
    """OOMPolicy=continue is only meaningful because the driver loops arch-by-arch
    and keeps going on a single-arch failure. Guard that coupling cross-file so a
    rewrite to a single-process trainer can't leave a now-misleading directive."""
    src = SCRIPT.read_text()
    assert 'for arch in "${ARCHES[@]}"' in src, (
        "retrain_dl_experts_weekly.sh must loop per-arch for OOMPolicy=continue to matter"
    )
    assert "(continuing)" in src, (
        "the per-arch loop must continue past a failed arch (fail-soft) — "
        "OOMPolicy=continue is what makes that hold under an OOM-kill too"
    )
