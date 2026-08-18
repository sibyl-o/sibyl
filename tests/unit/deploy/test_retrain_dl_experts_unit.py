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
The value tests below pin the exact canonical strings (24G / 8G / 500).
Mechanics, stated precisely (panel round): the FINITE MemoryMax is what
contains an OOM to this unit's cgroup (memcg-local victim selection);
OOMPolicy=continue only keeps the unit running after such an in-cgroup kill;
OOMScoreAdjust handles the separate box-wide-OOM case by making the retrain
the preferred victim over PG/paper traders.

Parse-only: this NEVER starts the unit — it guards the unit-file contract so a
future edit can't silently revert to the default ``OOMPolicy=stop`` or shrink
the cap. Mirrors the ``test_retrain_root_env.py`` parse-only pattern.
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


def test_memory_max_is_pinned_to_the_incident_value() -> None:
    """MemoryMax must be EXACTLY the incident-established 24G (#1493).

    Panel round on the original draft (6 legs, 2026-08-06): a floor
    (``>= 24G``) still passes mutations the house rule exists to catch — 48G
    would silently erode host headroom for PG + the paper traders on the 58G
    box. Pinning the CANONICAL STRING also deletes the custom systemd-size
    parser the draft carried (suffix-grammar fidelity, ``float`` fuzz, and
    ``-O``-stripped asserts all stop being possible failure modes when the
    contract is one string equality). Changing the unit's value now requires
    changing this constant in the same commit — that is the contract working,
    not friction. Scope note (panel): this is a SOURCE-contract test on the
    repo unit file; runtime drop-ins / ``systemctl edit`` drift on gmk are the
    deploy-oracle layer's job (doctor units probe follow-up), not this file's.
    """
    values = _directive(_service(), "MemoryMax")
    assert values, "MemoryMax must remain set"
    # systemd: last assignment wins within the file.
    assert values[-1] == "24G", (
        f"MemoryMax={values[-1]!r} != the pinned '24G' — 12G OOM-killed mamba mid-train "
        "(incident #1493; the 2026-08-02 run peaked at 17.3G under 24G). Shrinking recurs "
        "the incident; raising erodes PG/paper-trader headroom on the 58G box. Either way: "
        "change this pin DELIBERATELY, in the same commit, with the incident math redone."
    )


def test_swap_is_pinned_to_the_incident_value() -> None:
    """MemorySwapMax must be EXACTLY 8G — the thrash bound, pinned.

    cgroup v2 semantics (panel round settled a leg dispute here):
    ``MemorySwapMax`` sets ``memory.swap.max`` — a limit on SWAP ALONE, not
    memory+swap (that was cgroup v1's ``memsw``). Empirical confirmation on
    our own box: the 2026-08-02 run peaked at 17.3G RSS under
    ``MemorySwapMax=8G`` — impossible under a memory+swap reading. The bound
    exists because the pre-fix unit swapped 10.1G for hours (#1493) and the
    2026-05-21 run thrashed 42.9G; RAISING it re-opens that regime, so an
    inequality in either direction is the wrong shape — pin it.
    """
    swap = _directive(_service(), "MemorySwapMax")
    assert swap, (
        "MemorySwapMax must remain set — unset defaults to unbounded cgroup swap, "
        "the 'swap 10.1G for hours' degradation incident #1493 fixed"
    )
    assert swap[-1] == "8G", (
        f"MemorySwapMax={swap[-1]!r} != the pinned '8G' thrash bound — larger re-opens "
        "the swap-for-hours regime (42.9G on 2026-05-21); smaller starves legitimate "
        "spill. Change deliberately, in the same commit as the incident math."
    )


def test_oom_score_adjust_is_pinned() -> None:
    """OOMScoreAdjust must be EXACTLY 500 — the retrain is the PREFERRED
    victim under a box-wide OOM (positive = MORE likely to be killed), so a
    blowout here is sacrificed before PG / the live paper traders. (The
    original draft said "deprioritised", which inverts the semantics — a
    reader "fixing" that to negative would break the strategy; panel catch.)
    A near-zero positive value would make the preference cosmetic, so the
    value is pinned, not floored."""
    adj = _directive(_service(), "OOMScoreAdjust")
    assert adj, (
        "OOMScoreAdjust must remain set — it makes the retrain (not PG/traders) the "
        "preferred OOM victim if the whole box goes OOM"
    )
    assert adj[-1] == "500", (
        f"OOMScoreAdjust={adj[-1]!r} != the pinned '500' — positive means PREFERRED "
        "victim (killed first, protecting PG + paper traders); 500 is the deliberate "
        "strength of that preference. Change it deliberately or not at all."
    )


def test_timeout_is_pinned_with_headroom_over_per_phase_caps() -> None:
    """TimeoutStartSec must be EXACTLY 36000 (10h).

    OPS #2894 (2026-08-16): TimeoutStartSec=21600 (6h) equalled the documented
    upper bound ('~5-6h'), leaving zero margin as crypto data accumulates weekly.
    The shell driver now adds per-phase timeout guards; worst-case per-phase
    budget is ~8.7h (1h sample-gen + 5 arches × (90 min + 2 min -k grace)).
    TimeoutStartSec=36000 sits 1.3h above that: a true backstop that only fires
    when a phase timeout failed to kill a wedged process or the bash loop hangs.

    Pinned (not floored) because raising it is not free — a wedged unit blocks
    the timer's next fire and delays the weekly gate count indefinitely.
    """
    timeout = _directive(_service(), "TimeoutStartSec")
    assert timeout, "TimeoutStartSec must be set"
    assert timeout[-1] == "36000", (
        f"TimeoutStartSec={timeout[-1]!r} != the pinned '36000' — OPS #2894: "
        "21600 (6h) = the documented upper bound, zero margin, timed out 2026-08-16. "
        "The per-phase budget can reach 8.7h; 36000 (10h) is the deliberate backstop. "
        "Change this in the same commit as the per-phase timeout seams in the shell driver."
    )


def test_script_uses_per_phase_timeout_seams() -> None:
    """The shell driver must use SIBYL_DL_COHORT_{SAMPLEGEN,ARCH}_TIMEOUT seams.

    OPS #2894: without inner timeout guards, a single hanging arch consumed the
    full 6h systemd budget, SIGTERM'd the whole unit, and left later arches
    untrained. The seams let ops override the caps in offline tests and document
    the per-phase sizing formula alongside the env vars.
    """
    src = SCRIPT.read_text()
    assert "SIBYL_DL_COHORT_SAMPLEGEN_TIMEOUT" in src, (
        "retrain_dl_experts_weekly.sh must use SIBYL_DL_COHORT_SAMPLEGEN_TIMEOUT "
        "for the sample-gen phase timeout (OPS #2894)"
    )
    assert "SIBYL_DL_COHORT_ARCH_TIMEOUT" in src, (
        "retrain_dl_experts_weekly.sh must use SIBYL_DL_COHORT_ARCH_TIMEOUT "
        "for the per-arch training phase timeout (OPS #2894)"
    )
