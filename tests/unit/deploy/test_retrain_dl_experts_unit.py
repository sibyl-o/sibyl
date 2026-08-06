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

OPS #2504 (re-fired 2026-08-06 off a STALE 2026-07-26 journal): the OOM the
ticket captured was already fixed — the deployed unit carries MemoryMax=24G
(bumped from 12G on 2026-07-29 after mamba peaked at 12G+10.1G swap, incident
#1493) plus OOMPolicy=continue, and the first run since (2026-08-02) finished
``status=0/SUCCESS`` at a 17.3G peak. But the memory-safety *values* that fix
established lived only in the unit's comments: the tests below guarded
``OOMPolicy`` and merely that ``MemoryMax`` was *set*, not its magnitude. So a
future edit could drop the cap back to 12G (→ incident #1493 recurs) or delete
the ``MemorySwapMax`` thrash-bound (→ the "10.1G swap for hours" degradation
returns) with every test still green — the exact silent-regression class that
already bit once as OPS #2408 (a 30G-sized sample cap copied into a 12G unit).
``test_memory_max_meets_incident_floor`` / ``test_swap_is_bounded`` /
``test_oom_score_adjust_prefers_retrain_as_victim`` now lock in those values.

Parse-only: this NEVER starts the unit — it guards the unit-file contract so a
future edit can't silently revert to the default ``OOMPolicy=stop`` or shrink
the cap. Mirrors the ``test_retrain_root_env.py`` parse-only pattern.
"""

from __future__ import annotations

import math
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


# The incident floor: 24G. The 12G cap OOM-killed mamba mid-train (it peaked at
# 12G + 10.1G swap, incident #1493, 2026-07-29); 24G leaves headroom on the 58G
# box (the 2026-08-02 run peaked at 17.3G under it). The guard is a floor, not
# an equality — RAISING the cap is always safe; only shrinking it recurs #1493.
_MEMORY_MAX_FLOOR_BYTES = 24 * 1024**3

_SUFFIXES = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def _parse_mem(value: str) -> float:
    """Parse a systemd memory-directive value to bytes.

    Handles the absolute forms systemd.exec(5) accepts for MemoryMax/
    MemorySwapMax: a bare byte count, a base-1024 suffix (K/M/G/T), or the
    literal ``infinity`` (→ math.inf, i.e. *no* cap). A percentage-of-RAM form
    (e.g. ``50%``) would resolve differently on gmk (58G) than in CI, so the
    floor guard rejects it explicitly rather than parsing it host-dependently.
    """
    v = value.strip()
    if v == "infinity":
        return math.inf
    assert not v.endswith("%"), (
        f"MemoryMax/MemorySwapMax must be an ABSOLUTE size, not a percentage ({value!r}) — "
        "a % resolves against physical RAM, so the incident floor would mean different "
        "byte counts on gmk (58G) vs CI. Use e.g. '24G'."
    )
    mult = _SUFFIXES.get(v[-1:].upper(), 1)
    if mult != 1:
        v = v[:-1]
    return float(v) * mult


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


def test_memory_max_meets_incident_floor() -> None:
    """MemoryMax must stay at/above the 24G floor incident #1493 established.

    ``test_memory_cap_is_set`` only proves the cap is *present*; a future edit
    could shrink it to the old 12G (or 'infinity', i.e. no real cap) with that
    test still green. The 12G cap is exactly what OOM-killed mamba mid-train
    (OPS #2486/#2504). Guard the magnitude, not just the presence — this is the
    OPS #2408 silent-regression class (a memory number changed out of sync with
    what the workload actually needs)."""
    values = _directive(_service(), "MemoryMax")
    assert values, "MemoryMax must remain set"
    effective = _parse_mem(values[-1])  # systemd: last assignment wins
    assert math.isfinite(effective), (
        f"MemoryMax={values[-1]!r} is unbounded — OOMPolicy=continue only protects the "
        "cohort when a FINITE cgroup cap makes a single arch the OOM victim, not the box"
    )
    assert effective >= _MEMORY_MAX_FLOOR_BYTES, (
        f"MemoryMax={values[-1]!r} ({effective / 1024**3:.1f}G) is below the 24G floor "
        "incident #1493 established (mamba peaked at 12G+10.1G swap and was OOM-killed at "
        "the old 12G cap; the 2026-08-02 run peaked at 17.3G under 24G). Do not shrink it."
    )


def test_swap_is_bounded() -> None:
    """MemorySwapMax must stay set, finite, and <= MemoryMax.

    The 12G-cap incident (#1493) swapped 10.1G for hours before dying — the
    unit sets MemorySwapMax so a memory regression fails fast instead of
    degrading PG + the paper traders through sustained thrash (the 2026-05-21
    run reached 42.9G swap). Removing the bound (→ default 'infinity') or
    setting swap larger than RAM re-opens that thrash-forever regime, so guard
    both edges."""
    swap = _directive(_service(), "MemorySwapMax")
    assert swap, (
        "MemorySwapMax must remain set — an unset value defaults to unbounded cgroup "
        "swap, the 'swap 10.1G for hours' degradation incident #1493 fixed"
    )
    swap_bytes = _parse_mem(swap[-1])
    assert math.isfinite(swap_bytes), (
        f"MemorySwapMax={swap[-1]!r} is unbounded — bounds the thrash mode so a "
        "regression fails fast rather than swapping for hours (incident #1493)"
    )
    mem_bytes = _parse_mem(_directive(_service(), "MemoryMax")[-1])
    assert swap_bytes <= mem_bytes, (
        f"MemorySwapMax={swap[-1]!r} exceeds MemoryMax — swap should be a bounded fraction "
        "of the RAM cap, not larger than it (the 2026-05-21 run thrashed 42.9G of swap)"
    )


def test_oom_score_adjust_prefers_retrain_as_victim() -> None:
    """A positive OOMScoreAdjust makes the retrain the preferred victim under a
    GLOBAL (box-wide) OOM, so a memory blowout here is sacrificed before PG /
    the live paper traders. Part of the same 2026-07-29 hardening envelope as
    the cap + swap bound; guard it so it can't be dropped independently."""
    adj = _directive(_service(), "OOMScoreAdjust")
    assert adj, (
        "OOMScoreAdjust must remain set — it makes the retrain (not PG/traders) the "
        "preferred victim if the whole box goes OOM"
    )
    assert int(adj[-1]) > 0, (
        f"OOMScoreAdjust={adj[-1]!r} must be positive so the retrain is deprioritised "
        "vs PG + the paper traders under a global OOM"
    )
