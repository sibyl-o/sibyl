"""Behavioral tests for `scripts/runner_disk_check.sh` (CI-DISK-1).

WHY BEHAVIORAL. On 2026-09-11 gmk's `/home` hit 0 bytes free, the Actions
runner crashed writing its own diagnostic log, all 8 runners went offline and
every PR blocked on required checks. The probe had alerted five days earlier
(`journalctl --user -u runner-health.service` → "ALERT: gmk runner disk /home
at 97%", Sep 06 01:00:25) — it named the WRONG offender. Its body advised
cleaning `_work/`, opam and uv (~60-70 GB); the actual consumer was 383.3 GB of
Docker local volumes, 378.9 GB reclaimable, which the probe did not measure.

So the property under test is not "does it alert" — it did. It is "does the
alert body name the consumer that is actually filling the mount, with the
command that reclaims it". A grep-based test cannot see that: the ranking is a
sort over numbers parsed out of two different human-readable size formats. Only
running the script proves it.

Every external measurement (`df`, `docker`, `du`) is a stub on PATH, so the
suite runs identically on a Mac with no Docker and on the Linux CI runner.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "runner_disk_check.sh"

# ── Fixture data, taken verbatim from gmk ────────────────────────────────────
#
# `docker system df --format '{{.Type}}\t{{.Size}}\t{{.Reclaimable}}\t
#  {{.TotalCount}}\t{{.Active}}'` at the moment of the outage. The
# "378.9GB (98%)" shape is the reason Reclaimable cannot be parsed as a plain
# size: go-units appends the percentage inside the same field.
_DOCKER_DF_OUTAGE = (
    "Images\t23.66GB\t17.97GB (75%)\t20\t6\n"
    "Containers\t16.85MB\t0B (0%)\t8\t8\n"
    "Local Volumes\t383.3GB\t378.9GB (98%)\t2788\t5\n"
    "Build Cache\t0B\t0B\t0\t0\n"
)
# Post-prune, measured on gmk 2026-09-11 17:41 EDT.
_DOCKER_DF_HEALTHY = (
    "Images\t23.66GB\t17.97GB (75%)\t20\t6\n"
    "Containers\t16.85MB\t0B (0%)\t8\t8\n"
    "Local Volumes\t4.911GB\t261.9MB (5%)\t9\t7\n"
    "Build Cache\t0B\t0B\t0\t0\n"
)


def _write(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(0o755)
    return path


def _fake_df(
    bin_dir: Path,
    *,
    pct: int,
    home_root: Path,
    size_bytes: int = 750_000_000_000,
    broken: bool = False,
) -> None:
    """A `df` stub covering all three shapes the script issues.

    `df -P <path>`      → mount_of()      (2 lines, mount in col 6)
    `df -h <mounts>`    → the human table printed for the operator
    `df -B1 -P <m...>`  → the byte table the alert arithmetic reads
    """
    used = size_bytes * pct // 100
    avail = size_bytes - used
    if broken:
        # df itself failing — stderr only, non-zero. The script discards
        # df's stderr, so without an explicit guard this is the shape that
        # produces a confident, blind "all monitored filesystems healthy".
        _write(
            bin_dir / "df",
            '#!/usr/bin/env bash\necho "df: cannot read table of mounted file systems" >&2\nexit 1\n',
        )
        return
    _write(
        bin_dir / "df",
        f"""#!/usr/bin/env bash
# Which mount does an arbitrary path resolve to? On gmk docker's
# data-root is /home/docker and the runners live under /home/sibyl, so
# BOTH resolve to the /home filesystem — that shared mount is why a
# Docker leak shows up as runner disk pressure at all.
resolve() {{
  case "$1" in
    /home*|{_sh_quote(str(home_root))}*) echo /home ;;
    /tmp*) echo /tmp ;;
    /spacey*) echo "/mnt/my disk" ;;
    *) echo / ;;
  esac
}}

if [ "$1" = "-P" ]; then
  echo "Filesystem 512-blocks Used Available Capacity Mounted on"
  echo "/dev/fake 1 1 1 {pct}% $(resolve "$2")"
  exit 0
fi
if [ "$1" = "-h" ]; then
  echo "Filesystem Size Used Avail Use% Mounted on"
  shift
  for m in "$@"; do echo "/dev/fake 790G 385G 365G {pct}% $(resolve "$m")"; done
  exit 0
fi
if [ "$1" = "-B1" ]; then
  echo "Filesystem 1-blocks Used Available Capacity Mounted on"
  shift 2
  for m in "$@"; do
    echo "/dev/fake {size_bytes} {used} {avail} {pct}% $(resolve "$m")"
  done
  exit 0
fi
exit 1
""",
    )


def _fake_mktemp(bin_dir: Path, real: str) -> None:
    """Reproduces gmk's sandbox: a template-less `mktemp -d` cannot work.

    Under `ProtectSystem=strict` + `ReadOnlyPaths=/` the whole hierarchy —
    /tmp included — is read-only, and the real host answers verbatim:

        mktemp: failed to create directory via template
                '/tmp/tmp.XXXXXXXXXX': Read-only file system

    An explicit template under a writable directory (which `StateDirectory=`
    provides) still works, so the stub forwards those to the real binary.
    Emulating the failure beats setting $TMPDIR: macOS's BSD mktemp ignores
    $TMPDIR without -t, so the env-var route would silently not test this.
    """
    _write(
        bin_dir / "mktemp",
        f"""#!/usr/bin/env bash
tmpl=""
for a in "$@"; do case "$a" in -*) ;; *) tmpl="$a" ;; esac; done
if [ -z "$tmpl" ]; then
  echo "mktemp: failed to create directory via template '/tmp/tmp.XXXXXXXXXX': Read-only file system" >&2
  exit 1
fi
exec {real} "$@"
""",
    )


def _fake_docker(bin_dir: Path, *, df_out: str, dangling: int = 2783, ok: bool = True) -> None:
    if not ok:
        # Exactly what an unreachable socket looks like: non-zero, stderr only.
        _write(
            bin_dir / "docker",
            "#!/usr/bin/env bash\n"
            'echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock." >&2\n'
            "exit 1\n",
        )
        return
    vols = "\n".join(f"{i:064x}" for i in range(dangling))
    _write(
        bin_dir / "docker",
        f"""#!/usr/bin/env bash
case "$1 $2" in
  "info --format") echo /home/docker ;;
  "system df") printf '%s' {_sh_quote(df_out)} ;;
  "volume ls") printf '%s' {_sh_quote(vols + chr(10) if vols else "")} ;;
  *) exit 1 ;;
esac
""",
    )


def _sh_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def _fake_du(bin_dir: Path, *, work_bytes: int, opam_bytes: int, uv_bytes: int) -> None:
    """`du -sb --total <paths>` keyed off which tree it was pointed at.

    Numbers default to the ~60-70 GB the OLD alert body told the operator to
    clean — the point of the outage is that this is an order of magnitude
    below the real offender, and the ranking has to say so.
    """
    # Keyed off the LAST path argument, never the whole command line: a
    # pytest tmp_path is named after the test, so matching `$*` would make
    # a test called ..._work_... silently answer the `_work` branch.
    #
    # Each OPERAND gets its own size and `--total` is the real sum, so
    # dropping `--total` from the caller changes the answer whenever it
    # passes more than one path (opam does: .opam-* AND opam-tmp-*).
    # A stub that returned one constant either way made that mutation
    # invisible — panel finding, PR #2192.
    _write(
        bin_dir / "du",
        f"""#!/usr/bin/env bash
size_for() {{
  case "$1" in
    */_work)                n={work_bytes} ;;
    */.opam-*)              n={opam_bytes} ;;
    */opam-tmp-*)           n={opam_bytes // 2} ;;
    */uv-*)                 n={uv_bytes} ;;
    *) n=0 ;;
  esac
  echo "$n"
}}
total=0
rows=""
want_total=0
for a in "$@"; do
  case "$a" in
    --total) want_total=1; continue ;;
    -*) continue ;;
  esac
  s=$(size_for "$a")
  total=$((total + s))
  rows="${{rows}}${{s}}	${{a}}
"
done
printf '%s' "$rows"
[ "$want_total" = 1 ] && printf '%s\\ttotal\\n' "$total"
exit 0
""",
    )


@pytest.fixture
def env(tmp_path: Path):
    """Builds a stubbed host and returns a `run(**overrides)` callable."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_dir = tmp_path / "state"
    home_root = tmp_path / "home-sibyl"
    # The globs the script walks must exist or du_bytes() short-circuits.
    for sub in ("gh-runner/_work", ".opam-1", ".cache/uv-1", "opam-tmp-1"):
        (home_root / sub).mkdir(parents=True, exist_ok=True)
    sent = tmp_path / "sent.txt"
    fastlog = tmp_path / "fast.txt"
    # The stub mirrors the real lib's THREE-state exit contract: 0 delivered,
    # 1 a configured channel whose send failed, 3 no channel configured at
    # all. A two-state stub cannot tell the probe's two failure branches
    # apart, which is precisely the distinction under test.
    lib = _write(
        tmp_path / "telegram_stub.sh",
        f"""#!/usr/bin/env bash
telegram_notify() {{
  echo "FAST=${{SIBYL_TELEGRAM_FAST:-unset}}" >>{_sh_quote(str(fastlog))}
  rc="${{STUB_DELIVERY_RC:-0}}"
  if [ "$rc" != "0" ]; then return "$rc"; fi
  {{ echo "SUBJECT: $1"; echo "$2"; echo "---"; }} >>{_sh_quote(str(sent))}
  return 0
}}
""",
    )
    # A regular file, so `mkdir -p "$blocked/sub"` cannot succeed — the
    # honest shape of "the state directory is unusable".
    (tmp_path / "blocked").write_text("not a directory\n")

    def run(
        *,
        pct: int,
        docker_df: str = _DOCKER_DF_OUTAGE,
        docker_ok: bool = True,
        dangling: int = 2783,
        work_bytes: int = 61_000_000_000,
        opam_bytes: int = 6_000_000_000,
        uv_bytes: int = 3_000_000_000,
        mounts: str = "/home",
        delivery_fails: bool = False,
        delivery_rc: int | None = None,
        webhook_lib: str | None = None,
        state: bool = True,
        docker_present: bool = True,
        tmpdir_broken: bool = False,
        df_broken: bool = False,
        docker_script: str | None = None,
        df_script: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        _fake_df(bin_dir, pct=pct, home_root=home_root, broken=df_broken)
        if df_script is not None:
            _write(bin_dir / "df", df_script)
        _fake_docker(bin_dir, df_out=docker_df, dangling=dangling, ok=docker_ok)
        if docker_script is not None:
            _write(bin_dir / "docker", docker_script)
        if tmpdir_broken:
            import shutil

            _fake_mktemp(bin_dir, shutil.which("mktemp") or "/usr/bin/mktemp")
        else:
            (bin_dir / "mktemp").unlink(missing_ok=True)
        _fake_du(bin_dir, work_bytes=work_bytes, opam_bytes=opam_bytes, uv_bytes=uv_bytes)
        if docker_present:
            path = f"{bin_dir}:{os.environ['PATH']}"
        else:
            # A host with NO docker at all. The stub dir is the ONLY PATH
            # entry, so `command -v docker` genuinely finds nothing —
            # prepending a dir cannot hide a real /usr/bin/docker, and on
            # the self-hosted CI runner there is one.
            (bin_dir / "docker").unlink(missing_ok=True)
            _link_core_utils(bin_dir)
            path = str(bin_dir)
        e = dict(os.environ)
        rc = delivery_rc if delivery_rc is not None else (1 if delivery_fails else 0)
        e.update(
            PATH=path,
            RUNNER_DISK_WEBHOOK_LIB=str(lib) if webhook_lib is None else webhook_lib,
            RUNNER_DISK_STATE_DIR=str(state_dir if state else tmp_path / "blocked" / "sub"),
            RUNNER_DISK_HOME_ROOT=str(home_root),
            RUNNER_DISK_MOUNTS=mounts,
            STUB_DELIVERY_RC=str(rc),
        )
        e.update(extra_env or {})
        e.pop("STATE_DIRECTORY", None)
        return subprocess.run(
            ["bash", str(_SCRIPT)], env=e, capture_output=True, text=True, timeout=120
        )

    run.sent = sent  # type: ignore[attr-defined]
    run.state_dir = state_dir  # type: ignore[attr-defined]
    run.fastlog = fastlog  # type: ignore[attr-defined]
    return run


_CORE_UTILS = (
    "awk sed date mktemp timeout sort paste tr cut head tail grep rm mv touch mkdir "
    "cat printf bash sh"
).split()


def _link_core_utils(bin_dir: Path) -> None:
    """Symlink the non-docker tools the probe needs into an isolated PATH."""
    import shutil

    for name in _CORE_UTILS:
        src = shutil.which(name)
        target = bin_dir / name
        if src and not target.exists():
            target.symlink_to(src)


def _messages(env) -> list[str]:
    p: Path = env.sent  # type: ignore[attr-defined]
    return [m for m in p.read_text().split("---\n") if m.strip()] if p.exists() else []


# ── 1. syntax ────────────────────────────────────────────────────────────────


def test_script_is_syntactically_valid() -> None:
    assert subprocess.run(["bash", "-n", str(_SCRIPT)]).returncode == 0


# ── 2. over threshold: alerts AND names the real offender ────────────────────


def test_over_threshold_alerts_and_names_docker_volumes_as_largest(env) -> None:
    """The whole outage in one assertion.

    At 97% with the gmk numbers, the largest consumer of /home is Docker local
    volumes at 383.3 GB — not `_work` (61 GB), not opam (6 GB), not uv (3 GB).
    The pre-fix script named the latter three and never mentioned Docker.
    """
    r = env(pct=97)
    assert r.returncode == 0, r.stderr
    msgs = _messages(env)
    assert len(msgs) == 1, msgs
    body = msgs[0]
    assert "gmk runner disk /home at 97%" in body
    assert "Largest measured consumer: docker volumes" in body
    assert "383.3 GB" in body, body
    assert "378.9 GB reclaimable" in body, body
    # The count the operator needs to believe the number.
    assert "2783 dangling anonymous" in body, body


def test_alert_carries_the_reclaim_command_that_actually_worked(env) -> None:
    """`docker volume prune` appears nowhere in the pre-fix script.

    It is the command that reclaimed 378.9 GB and flipped `sibyl-db-1` from
    unhealthy back to healthy.
    """
    env(pct=97)
    body = _messages(env)[0]
    assert "Reclaim: docker volume ls -q --filter dangling=true" in body, body
    assert "--filter label=com.docker.volume.anonymous" in body, body
    assert "xargs -r docker volume rm" in body, body


def test_reclaim_command_can_never_reach_a_named_volume(env) -> None:
    """The production database is the named compose volume `sibyl_sibyl-pgdata`.

    A bare `docker volume prune` takes unused NAMED volumes on Docker < 23, and
    `--all` takes them on every version — so the moment `sibyl-db-1` is stopped
    for a restart, the naive advice would delete production. Both filters are
    what make that unrepresentable, and neither may be dropped.
    """
    env(pct=97)
    body = _messages(env)[0]
    reclaim = next(ln for ln in body.splitlines() if ln.startswith("Reclaim:"))
    assert "--filter dangling=true" in reclaim
    assert "--filter label=com.docker.volume.anonymous" in reclaim
    assert "--all" not in reclaim and " -a " not in reclaim
    assert "volume prune" not in reclaim


def test_lower_ranked_consumers_are_still_offered_with_their_own_commands(env) -> None:
    env(pct=97)
    body = _messages(env)[0]
    assert "Next:" in body
    assert "runner _work" in body and "systemctl --user start runner-work-cleanup" in body
    assert "docker images" in body and "docker image prune --all --force" in body


def test_ranking_follows_the_numbers_not_a_fixed_order(env) -> None:
    """Mutation guard: make `_work` the biggest and the alert must follow.

    A hard-coded "blame Docker" would pass every test above and be exactly the
    bug that caused the outage, with the blame moved rather than removed.
    """
    env(pct=97, docker_df=_DOCKER_DF_HEALTHY, work_bytes=400_000_000_000)
    body = _messages(env)[0]
    assert "Largest measured consumer: runner _work" in body, body
    assert "Reclaim: systemctl --user start runner-work-cleanup" in body, body


# ── 3. below threshold: silent ───────────────────────────────────────────────


def test_below_threshold_does_not_alert(env) -> None:
    r = env(pct=50)
    assert r.returncode == 0, r.stderr
    assert "RESULT: all monitored filesystems healthy" in r.stdout
    assert _messages(env) == []


def test_threshold_boundary_is_inclusive_and_79_is_quiet(env) -> None:
    """Mutation guard on `-ge` vs `-gt`: 80 alerts, 79 does not."""
    assert _messages(env) == []
    env(pct=79)
    assert _messages(env) == []
    env(pct=80)
    assert len(_messages(env)) == 1


# ── 4. no docker socket: degrade, never cry wolf ─────────────────────────────


def test_unreachable_docker_below_threshold_is_silent_and_clean(env) -> None:
    """A probe that pages because it could not reach a socket gets muted."""
    r = env(pct=50, docker_ok=False)
    assert r.returncode == 0, r.stderr
    assert _messages(env) == []
    assert "docker unreachable" in r.stdout


def test_unreachable_docker_above_threshold_still_alerts_on_what_it_can_see(env) -> None:
    """Losing Docker must not lose the alert — and must not fake the ranking.

    With Docker unmeasured the largest MEASURED consumer is `_work`, and the
    body has to say Docker was excluded rather than imply it was 0.
    """
    r = env(pct=97, docker_ok=False)
    assert r.returncode == 0, r.stderr
    body = _messages(env)[0]
    assert "Largest measured consumer: runner _work" in body, body
    assert "UNMEASURED (excluded from the ranking): docker" in body, body


def test_missing_docker_cli_is_not_an_error(env) -> None:
    """On a host with no Docker binary at all, the probe still runs clean."""
    r = env(pct=50, docker_present=False)
    assert r.returncode == 0, r.stderr
    assert "docker CLI not present" in r.stdout
    assert _messages(env) == []


def test_unparseable_docker_size_is_declared_not_silently_ranked_zero(env) -> None:
    """The 09-11 failure mode in miniature: a consumer excluded without a word.

    If `docker system df` ever changes its size format, the volumes row must
    show up as UNMEASURED rather than vanish from the ranking — vanishing is
    indistinguishable from "Docker is small", which is the wrong conclusion.
    """
    broken = _DOCKER_DF_OUTAGE.replace("383.3GB\t378.9GB (98%)", "lots\tmost (98%)")
    env(pct=97, docker_df=broken)
    body = _messages(env)[0]
    assert "docker Local Volumes (unparseable size 'lots')" in body, body
    assert "Largest measured consumer: runner _work" in body, body


# ── 5. de-duplication (the price of 28x the sampling rate) ───────────────────


def test_second_run_at_the_same_tier_is_suppressed(env) -> None:
    env(pct=97)
    r = env(pct=97)
    assert len(_messages(env)) == 1, "a steady tier must not re-page every 6h"
    assert "SUPPRESSED: /home at 97%" in r.stdout


def test_crossing_into_a_higher_tier_re_alerts_immediately(env) -> None:
    env(pct=91)
    assert len(_messages(env)) == 1
    env(pct=96)  # 95 tier
    assert len(_messages(env)) == 2, "escalation must not wait out the cooldown"
    env(pct=99)  # 98 tier
    assert len(_messages(env)) == 3


def test_cooldown_expiry_re_sends_a_reminder(env) -> None:
    env(pct=97)
    r = env(pct=97, extra_env={"RUNNER_DISK_COOLDOWN_SEC": "0"})
    assert len(_messages(env)) == 2, r.stdout


def test_a_suppressed_mount_is_never_reported_as_healthy(env) -> None:
    """Suppression is "no NEW page", and the headline used to call it health.

    The cooldown branch `continue`s before `alerted` is incremented, so the
    RESULT compositor took its else-branch and printed, verbatim, against a
    mount the previous run had just paged at 97%:

        SUPPRESSED: /home at 97% (tier 95, last notified 0h ago)
        RESULT: all monitored filesystems healthy (1 evaluated)

    COOLDOWN_SEC=86400 against a 6-hourly timer makes that THREE OF EVERY FOUR
    RUNS — the steady state after the first delivered page, on exactly the mount
    that filled to 0 bytes on 2026-09-11. It is the "(webhook fired)" defect in a
    different string: one asserted a delivery nobody had checked, this asserted a
    health nobody had checked.
    """
    env(pct=97)
    r = env(pct=97)
    assert "SUPPRESSED" in r.stdout, r.stdout
    assert "all monitored filesystems healthy" not in r.stdout, r.stdout
    assert "healthy" not in r.stdout, r.stdout
    assert "1 fs(s) over threshold" in r.stdout, r.stdout
    assert "0 alerted, 1 suppressed" in r.stdout, r.stdout
    # Still exit 0 — being over threshold is the alert's job, not the unit's.
    assert r.returncode == 0


def test_the_headline_counts_the_mounts_it_could_not_measure(env) -> None:
    """ "All monitored" is a COVERAGE claim, and nothing checked coverage.

    Only `evaluated -eq 0` was fatal; a df that answered for one mount and failed
    on another still printed "all monitored filesystems healthy (1 evaluated)"
    with two mounts monitored. A probe that cannot see /home must not file a
    clean bill of health for /home.
    """
    df_one_of_two = """#!/usr/bin/env bash
if [ "$1" = "-P" ]; then
  echo "Filesystem 512-blocks Used Available Capacity Mounted on"
  echo "/dev/fake 1 1 1 50% /home"
  exit 0
fi
if [ "$1" = "-h" ]; then echo "Filesystem Size Used Avail Use% Mounted on"; exit 0; fi
if [ "$1" = "-B1" ]; then
  echo "Filesystem 1-blocks Used Available Capacity Mounted on"
  echo "/dev/fake 750000000000 375000000000 375000000000 50% /home"
  echo "df: /data: No such file or directory" >&2
  exit 1
fi
exit 1
"""
    r = env(pct=50, mounts="/home /data", df_script=df_one_of_two)
    assert "all monitored filesystems healthy" not in r.stdout, r.stdout
    assert "only 1 of 2 monitored mount(s) were measured" in r.stdout, r.stdout
    assert "NOT a clean bill of health" in r.stdout, r.stdout
    # A coverage gap degrades the report; it does not blind the probe, so it
    # stays exit 0 rather than pinning the unit red.
    assert r.returncode == 0


def test_a_coverage_gap_survives_finding_something_else(env) -> None:
    """Finding one mount over threshold does not un-establish the gap.

    The over-threshold branch composed its own sentence and dropped the coverage
    test entirely, so `/home` at 97% with `/data` unmeasurable printed

        RESULT: 1 fs(s) over threshold (1 alerted, 0 suppressed; 1 evaluated)

    and never mentioned that half the monitored mounts were never looked at.
    `1` is then a FLOOR — an unmeasured mount can be over threshold too — and it
    is dropped on precisely the run where the operator is about to act on it.
    """
    df_97_one_of_two = """#!/usr/bin/env bash
if [ "$1" = "-P" ]; then
  echo "Filesystem 512-blocks Used Available Capacity Mounted on"
  echo "/dev/fake 1 1 1 97% /home"
  exit 0
fi
if [ "$1" = "-h" ]; then echo "Filesystem Size Used Avail Use% Mounted on"; exit 0; fi
if [ "$1" = "-B1" ]; then
  echo "Filesystem 1-blocks Used Available Capacity Mounted on"
  echo "/dev/fake 750000000000 727500000000 22500000000 97% /home"
  echo "df: /data: No such file or directory" >&2
  exit 1
fi
exit 1
"""
    r = env(pct=97, mounts="/home /data", df_script=df_97_one_of_two)
    assert "1 fs(s) over threshold" in r.stdout, r.stdout
    assert "only 1 of 2 monitored mount(s) were measured" in r.stdout, r.stdout
    assert "FLOOR" in r.stdout, r.stdout
    # ...and the caveat must not over-claim in its turn: the unmeasured mounts
    # might all be fine, in which case the count IS the total. This run
    # established neither, so "not the total" would be a fresh assertion of
    # exactly the kind the branch exists to remove.
    assert "the true total may be higher" in r.stdout, r.stdout
    assert "not the total" not in r.stdout, r.stdout
    # The alert still went out and the unit still stays green: a coverage gap
    # degrades the report, it does not blind the probe.
    assert r.returncode == 0, r.stderr
    assert len(_messages(env)) == 1


def test_full_coverage_over_threshold_makes_no_coverage_claim(env) -> None:
    """...and the honest case must not grow a floor caveat it has not earned."""
    r = env(pct=97)
    assert "1 fs(s) over threshold" in r.stdout, r.stdout
    assert "FLOOR" not in r.stdout, r.stdout
    assert "were measured" not in r.stdout, r.stdout


def test_full_coverage_with_nothing_over_threshold_is_still_allowed_to_say_healthy(env) -> None:
    """The honest case must keep its plain sentence, or the fix is just noise."""
    r = env(pct=50)
    assert "RESULT: all monitored filesystems healthy (1 evaluated)" in r.stdout, r.stdout


def test_an_unwritable_state_dir_fails_open_and_says_so(env) -> None:
    """Suppression must never be the failure mode of a broken state file."""
    r1 = env(pct=97, state=False)
    r2 = env(pct=97, state=False)
    assert len(_messages(env)) == 2, "de-dup failure must alert, not silence"
    assert "de-duplication disabled" in r2.stdout
    assert r1.returncode == 0 and r2.returncode == 0


# ── 6. recovery, with hysteresis ─────────────────────────────────────────────


def test_recovery_is_announced_once(env) -> None:
    env(pct=97)
    env(pct=50)
    msgs = _messages(env)
    assert len(msgs) == 2
    assert "recovered (50%)" in msgs[1]
    env(pct=50)
    assert len(_messages(env)) == 2, "recovery must not repeat"


def test_a_mount_hovering_at_the_threshold_cannot_flap(env) -> None:
    """78% is below the 80% threshold but inside the 5-point hysteresis band.

    Without the band, a mount oscillating 79/81 would emit an alert and a
    recovery every 6 hours — the definition of crying wolf.
    """
    env(pct=97)
    env(pct=78)
    assert len(_messages(env)) == 1, "no recovery inside the hysteresis band"
    env(pct=74)
    assert len(_messages(env)) == 2, "below the band, recovery fires"


# ── 7. an undelivered alert must not look like a healthy run ─────────────────


def test_undelivered_alert_exits_nonzero(env) -> None:
    """`|| true` on the webhook was the pre-fix behaviour: blackholed + green."""
    r = env(pct=97, delivery_fails=True)
    assert r.returncode == 1, r.stdout
    assert "could not be delivered" in r.stderr


def test_a_healthy_run_still_exits_zero(env) -> None:
    assert env(pct=50).returncode == 0


def test_an_over_threshold_but_delivered_run_exits_zero(env) -> None:
    """The unit must stay green on a detection — the alert IS the signal."""
    assert env(pct=97).returncode == 0


# ── 7b. what the journal says about delivery, in all four cases ──────────────
#
# The 2026-09-06 run alerted correctly and printed
#     RESULT: 1 fs(s) over threshold (webhook fired)
# while the send's stdout, stderr AND exit status had all been discarded
# (`telegram_notify … >/dev/null 2>&1 || true`). The parenthesis was not a
# measurement. These four cases pin that every delivery claim is now a count of
# what `deliver()` returned, and that the two ways of reaching nobody stay
# distinguishable — because they want opposite responses: a configured channel
# that failed is red and self-clearing, an unconfigured host is a state no
# rerun can fix and must never become a permanent red.


def test_a_delivered_alert_says_so_and_claims_nothing_more(env) -> None:
    r = env(pct=97, delivery_rc=0)
    assert r.returncode == 0, r.stderr
    assert "DELIVERED: alert for /home was accepted" in r.stdout, r.stdout
    assert "delivered 1, send-failed 0, not-attempted 0" in r.stdout, r.stdout
    assert "webhook fired" not in r.stdout
    assert "NOT DELIVERED" not in r.stdout + r.stderr
    assert len(_messages(env)) == 1


def test_a_configured_channel_that_failed_is_red_and_named_as_a_send_failure(env) -> None:
    r = env(pct=97, delivery_rc=1)
    assert r.returncode == 1, r.stdout
    assert "the notification channel IS configured and the send FAILED" in r.stderr, r.stderr
    assert "delivered 0, send-failed 1, not-attempted 0" in r.stdout, r.stdout
    # The line the operator would have read as proof of a page must not appear
    # when nothing was sent — that is the 09-06 defect in one assertion.
    assert "webhook fired" not in r.stdout
    assert "DELIVERED: alert" not in r.stdout
    assert _messages(env) == []


def test_an_unconfigured_host_is_loud_but_not_a_permanent_red(env) -> None:
    """No channel configured is a legitimate host state, not a fault.

    gmk carries no TELEGRAM_* name in `/etc/sibyl/env` (verified 2026-09-11,
    names only). Exit 1 here would hold the unit red on every alerting run
    forever, and a permanently red probe is a muted probe. So: exit 0, and a
    shout on stderr that cannot be confused with the send-failure case.
    """
    r = env(pct=97, delivery_rc=3)
    assert r.returncode == 0, r.stderr
    assert "NO notification channel is configured on this host" in r.stderr, r.stderr
    assert "WARNING:" in r.stderr
    assert "delivered 0, send-failed 0, not-attempted 1" in r.stdout, r.stdout
    # Distinguishable from the transient case in BOTH directions.
    assert "send FAILED" not in r.stderr
    assert "ERROR:" not in r.stderr
    assert "webhook fired" not in r.stdout
    # The alert body itself is still in the journal — that is the channel
    # that demonstrably works here.
    assert "ALERT: gmk runner disk /home at 97%" in r.stdout
    assert "docker volumes" in r.stdout
    assert _messages(env) == []


def test_a_run_with_nothing_to_say_claims_no_delivery_at_all(env) -> None:
    r = env(pct=50)
    assert r.returncode == 0, r.stderr
    assert "RESULT: all monitored filesystems healthy" in r.stdout
    assert "delivered" not in r.stdout
    assert "NOT DELIVERED" not in r.stdout + r.stderr
    assert _messages(env) == []


def test_a_missing_delivery_library_is_unconfigured_not_a_send_failure(env) -> None:
    """A host without the lib attempted nothing, so it is the exit-3 case.

    Calling it a send failure would put every dev box into permanent red for a
    file it was never expected to have.
    """
    r = env(pct=97, webhook_lib="/nonexistent/telegram_notify.sh")
    assert r.returncode == 0, r.stderr
    assert "send FAILED" not in r.stderr


def test_a_missing_library_is_not_evidence_about_the_hosts_channels(env) -> None:
    """rc 3 has three causes and only one of them is about configuration.

    `deliver()` returns 3 from three places: an unreadable `$WEBHOOK_LIB`, a
    library that defines no `telegram_notify`, and the notifier's own "nothing
    was attempted". The first two say nothing whatsoever about whether this host
    has a channel — a box with `TELEGRAM_BOT_TOKEN` set in the unit environment
    and a mode-stripped checkout hits them — so reporting them as "NO
    notification channel is configured on this host" told an operator with a
    working token to go and set one.
    """
    r = env(pct=97, webhook_lib="/nonexistent/telegram_notify.sh")
    assert "the delivery library /nonexistent/telegram_notify.sh is not readable" in r.stderr
    assert "nothing was attempted" in r.stderr
    # The claim it must NOT make, since it has established nothing of the kind.
    assert "NO notification channel is configured on this host" not in r.stderr, r.stderr


def test_the_headline_tally_names_no_cause_the_run_has_not_established(env) -> None:
    """The same over-claim, on the line an operator actually skims.

    Naming the cause correctly on stderr and still printing `no-channel 1` on
    stdout fixes the sentence nobody reads. Both streams land in the same
    journal, so the RESULT line is what gets quoted into an incident — and here
    the cause is an unreadable library, on a host whose channels this run
    established exactly nothing about.
    """
    r = env(pct=97, webhook_lib="/nonexistent/telegram_notify.sh")
    assert "delivered 0, send-failed 0, not-attempted 1" in r.stdout, r.stdout
    assert "no-channel" not in r.stdout, r.stdout


def test_an_unconfigured_host_re_alerts_every_run_instead_of_going_quiet(env) -> None:
    """Loud has to mean loud *repeatedly*, or the shout decays into silence.

    Nothing is recorded in the de-duplication state unless a channel accepted
    the message, so the second tick shouts again rather than SUPPRESSING.
    """
    r1 = env(pct=97, delivery_rc=3)
    r2 = env(pct=97, delivery_rc=3)
    for r in (r1, r2):
        assert r.returncode == 0
        assert "ALERT: gmk runner disk /home at 97%" in r.stdout
        assert "NO notification channel is configured" in r.stderr
    assert "SUPPRESSED" not in r2.stdout, r2.stdout


def test_the_fast_path_flag_actually_reaches_the_delivery_function(env) -> None:
    """`SIBYL_TELEGRAM_FAST=1 source lib` sets nothing the function can read.

    Bash drops an assignment prefix once the sourced file returns:

        $ FOO=1 source ./lib.sh; echo "after source, FOO=${FOO:-unset}"
        after source, FOO=unset

    so the prefix has to sit on the CALL. With it on `source`, every disk alert
    took the OpenClaw gateway path — a 1.6 GB Node spawn, ~28 s of CPU per send
    — that the flag exists to skip.
    """
    env(pct=97)
    seen = (env.fastlog).read_text().split()  # type: ignore[attr-defined]
    assert seen == ["FAST=1"], seen


# ── 8. per-mount attribution ─────────────────────────────────────────────────


def test_a_full_tmp_is_not_blamed_on_docker(env) -> None:
    """Docker's data-root is /home/docker. /tmp filling is a different problem,
    and pointing the operator at `docker volume rm` would be the same class of
    error as the 09-11 advice."""
    env(pct=97, mounts="/tmp")
    body = _messages(env)[0]
    assert "/tmp at 97%" in body
    assert "docker volumes" not in body, body
    assert "No consumer measured on this mount" in body, body


# ── 9. the units the probe is scheduled by ───────────────────────────────────


def test_timer_is_six_hourly_and_zoned() -> None:
    """systemd evaluates a bare OnCalendar in the HOST zone (gmk is
    America/New_York), which `scripts/check_timer_timezones.py` gates."""
    text = (_REPO / "deploy" / "systemd-user" / "runner-health.timer").read_text()
    cals = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("OnCalendar=")]
    assert cals == ["OnCalendar=*-*-* 00,06,12,18:00:00 UTC"], cals


def test_service_grants_the_probe_somewhere_to_keep_tier_state() -> None:
    """Without this the script fails open and 6-hourly becomes 4 pages a day.

    ProtectSystem=strict + ReadOnlyPaths=/ leave no other writable path.
    """
    text = (_REPO / "deploy" / "systemd-user" / "runner-health.service").read_text()
    directives = [ln.strip() for ln in text.splitlines() if "=" in ln and not ln.startswith("#")]
    assert "StateDirectory=runner-health" in directives
    assert "ProtectSystem=strict" in directives, "state dir must not have relaxed the sandbox"
    assert "ReadOnlyPaths=/" in directives


# ── 10. the leak fix ─────────────────────────────────────────────────────────


def test_integration_workflow_reaps_its_service_volume_unconditionally() -> None:
    """The runner's own `docker rm --force <id>` omits `-v`; this undoes it.

    `if: always()` is load-bearing — a failed integration run leaks exactly as
    much disk as a passing one, and the outage window was full of failures.
    """
    wf = (_REPO / ".github" / "workflows" / "integration.yml").read_text()
    assert "docker rm --force --volumes" in wf
    assert "job.services.postgres.id" in wf
    idx = wf.index("Reap postgres service container")
    assert "if: always()" in wf[idx : idx + 400], "reap must run on failure too"


def test_the_reap_does_not_cost_the_service_log_on_failure() -> None:
    """Removing the container first would blank the runner's own log dump."""
    wf = (_REPO / ".github" / "workflows" / "integration.yml").read_text()
    log_at = wf.index("Postgres service log")
    reap_at = wf.index("Reap postgres service container")
    assert log_at < reap_at, "the log dump must precede the reap"


# -- 11. panel round 1 (PR #2192) -- defects the first suite could not see -----


def test_scratch_comes_from_the_state_dir_when_tmp_is_read_only(env) -> None:
    """The CRITICAL: `mktemp -d` cannot work under this unit's own sandbox.

    `runner-health.service` runs ProtectSystem=strict + ReadOnlyPaths=/, which
    leaves /tmp read-only. Measured on gmk with a transient unit carrying those
    exact properties:

        mktemp: failed to create directory via template
                '/tmp/tmp.XXXXXXXXXX': Read-only file system

    With WORK empty, CONSUMERS became "/consumers": the ranking would be empty
    and every alert would degrade to "no consumer measured" — the rewrite's
    whole purpose, dead on the only host that runs it, while this suite (which
    runs unsandboxed) stayed green.
    """
    r = env(pct=97, tmpdir_broken=True)
    assert r.returncode == 0, r.stderr
    body = _messages(env)[0]
    assert "Largest measured consumer: docker volumes" in body, body
    assert "No consumer measured" not in body, body


def test_tier_state_persists_when_tmp_is_read_only(env) -> None:
    """The other half of the same CRITICAL.

    `remember_tier` wrote its temp file under $WORK, so on the real host the
    de-duplication would never persist — and the 6-hourly timer would page on
    every run for a steady mount, which is precisely the alert fatigue the
    cadence change promised to avoid.
    """
    env(pct=97, tmpdir_broken=True)
    r = env(pct=97, tmpdir_broken=True)
    assert len(_messages(env)) == 1, "state must survive a read-only /tmp"
    assert "SUPPRESSED: /home at 97%" in r.stdout


def test_no_writable_scratch_anywhere_is_red_not_a_health_report(env) -> None:
    r = env(pct=97, tmpdir_broken=True, state=False)
    assert r.returncode == 1, r.stdout
    assert "no writable scratch directory" in r.stderr
    assert "healthy" not in r.stdout


def test_a_blind_probe_is_red_not_green(env) -> None:
    """`df` failing must never render as "all monitored filesystems healthy".

    The script discards df's stderr, so the failure is otherwise invisible: the
    read loop simply sees no lines and the run ends with a confident,
    measurement-free health report and exit 0.
    """
    r = env(pct=97, df_broken=True)
    assert r.returncode == 1, r.stdout
    assert "no filesystem evaluated" in r.stderr
    assert "all monitored filesystems healthy" not in r.stdout
    assert _messages(env) == []


def test_an_undelivered_alert_does_not_spend_the_dedup_budget(env) -> None:
    """Recording the tier for a message nobody received buys 24h of silence.

    Telegram being down is CORRELATED with the box being in trouble. Before the
    fix: run 1 fails delivery and exits 1 (red, one incident); run 2 sees
    `tier <= prev` inside the cooldown, suppresses, and exits 0 — green for a
    day, with the disk still filling and no human ever told.
    """
    r1 = env(pct=97, delivery_fails=True)
    assert r1.returncode == 1
    assert _messages(env) == []
    r2 = env(pct=97)  # delivery works this time
    assert r2.returncode == 0, r2.stdout
    assert len(_messages(env)) == 1, "the retry must not be suppressed"
    assert "SUPPRESSED" not in r2.stdout


def test_state_file_round_trips_a_mount_name_containing_a_space(env) -> None:
    """A space-delimited state key can never match a mount like `/mnt/my disk`.

    The failure is silent and one-directional: `$1 == m` misses, so de-dup is
    permanently off for that mount and the file fills with unparseable rows.
    """
    # The df stub reports operand `/spacey` as mount point `/mnt/my disk`,
    # which is the layer under test: RUNNER_DISK_MOUNTS is itself a
    # space-separated list, so the mount NAME has to come from df.
    env(pct=97, mounts="/spacey")
    assert len(_messages(env)) == 1
    assert "/mnt/my disk at 97%" in _messages(env)[0]
    r = env(pct=97, mounts="/spacey")
    assert len(_messages(env)) == 1, "de-dup must work for a mount with a space"
    assert "SUPPRESSED: /mnt/my disk at 97%" in r.stdout


def test_docker_system_df_format_pins_its_field_order() -> None:
    """The stub answers `system df` regardless of argv, so a swap of
    `{{.Size}}` and `{{.Reclaimable}}` inside the template is invisible to
    every behavioral test — the alert would report reclaimable-larger-than-size
    forever. Pin the template itself.
    """
    body = _SCRIPT.read_text()
    fields = re.findall(r"\{\{\.(\w+)\}\}", body)
    assert fields[:6] == [
        "DockerRootDir",
        "Type",
        "Size",
        "Reclaimable",
        "TotalCount",
        "Active",
    ], fields


def test_opam_size_sums_every_operand(env) -> None:
    """Pins `du --total`: opam is measured across TWO globs (.opam-* and
    opam-tmp-*), so dropping `--total` would silently report only the last."""
    env(pct=97)
    body = _messages(env)[0]
    # 6.0 GB (.opam-1) + 3.0 GB (opam-tmp-1) = 9.0 GB.
    assert "opam switches 9.0 GB" in body, body


def test_a_failed_dangling_count_reports_unknown_not_zero(env) -> None:
    """ "0 dangling anonymous" beside "378.9 GB reclaimable" is a contradiction,
    and 0 is the reading that argues against the correct action."""
    r = env(
        pct=97,
        docker_script=f"""#!/usr/bin/env bash
case "$1 $2" in
  "info --format") echo /home/docker ;;
  "system df") printf '%s' {_sh_quote(_DOCKER_DF_OUTAGE)} ;;
  *) exit 1 ;;
esac
""",
    )
    assert r.returncode == 0, r.stderr
    assert "dangling anonymous volumes: ?" in r.stdout, r.stdout
    body = _messages(env)[0]
    assert "? dangling anonymous" in body, body


def test_docker_root_that_cannot_be_determined_is_unmeasured_not_guessed(env) -> None:
    """Guessing /var/lib/docker would attribute 383 GB to the WRONG mount.

    gmk's data-root is /home/docker. A default of /var/lib/docker either
    exonerates /home or blames /var — both worse than saying "unmeasured".
    """
    r = env(
        pct=97,
        docker_script=f"""#!/usr/bin/env bash
case "$1 $2" in
  "info --format") exit 1 ;;
  "system df") printf '%s' {_sh_quote(_DOCKER_DF_OUTAGE)} ;;
  "volume ls") echo deadbeef ;;
  *) exit 1 ;;
esac
""",
    )
    assert "docker unreachable" in r.stdout, r.stdout
    body = _messages(env)[0]
    assert "Largest measured consumer: runner _work" in body, body
    assert "UNMEASURED (excluded from the ranking): docker" in body, body


def test_the_headline_says_measured_not_actual(env) -> None:
    """models/, data/lob and the _diag logs are on /home and are NOT measured.

    An alert that claimed the largest ACTUAL consumer would be false the day one
    of those blows up — the same over-claim this whole change exists to stop.
    """
    env(pct=97)
    assert "Largest measured consumer:" in _messages(env)[0]


def test_unit_bounds_its_own_runtime() -> None:
    """Each du pass may burn 60 s; the old 120 s ceiling would kill the probe
    mid-run and render as a failed unit rather than a disk alert."""
    text = (_REPO / "deploy" / "systemd-user" / "runner-health.service").read_text()
    directives = [ln.strip() for ln in text.splitlines() if "=" in ln and not ln.startswith("#")]
    assert "TimeoutStartSec=420" in directives, directives


def test_alert_cadence_defaults_are_pinned() -> None:
    """No behavioral test can see these: the suite never advances wall clock,
    so the cooldown default could become a week and every timing test would
    still pass."""
    body = _SCRIPT.read_text()
    assert 'COOLDOWN_SEC="${RUNNER_DISK_COOLDOWN_SEC:-86400}"' in body
    assert 'ESCALATION_TIERS="${RUNNER_DISK_TIERS:-90 95 98}"' in body
    assert 'THRESHOLD_PCT="${THRESHOLD_PCT:-80}"' in body
    assert 'RECOVERY_MARGIN_PCT="${RUNNER_DISK_RECOVERY_MARGIN_PCT:-5}"' in body


def test_workflow_reap_is_last_and_bounded() -> None:
    """postgres dies at the reap, so any step after it that touches the
    database would break; and `|| true` absorbs a failure but not a HANG."""
    wf = (_REPO / ".github" / "workflows" / "integration.yml").read_text()
    assert "timeout 60 docker rm --force --volumes" in wf
    after = wf[wf.index("timeout 60 docker rm --force --volumes") :]
    assert "- name:" not in after, "the reap must be the last step in the job"


def test_service_log_survives_cancellation_and_green_runs() -> None:
    """`if: failure()` is false for a CANCELLED job, but the reap's `always()`
    still fires — so the log would be lost on exactly the runs whose container
    was SIGKILLed. It is also the only copy on green runs, once the container
    is gone before the runner's own post-job dump."""
    wf = (_REPO / ".github" / "workflows" / "integration.yml").read_text()
    log_at = wf.index("Postgres service log")
    reap_at = wf.index("Reap postgres service container")
    assert log_at < reap_at
    assert "if: always()" in wf[log_at:reap_at], wf[log_at:reap_at]
    assert "if: failure()" not in wf[log_at:reap_at]


# -- 12. the destructive path, driven end to end ------------------------------
#
# `scripts/reap_anon_docker_volumes.sh` is a separate file so these tests can
# run it for real against a stubbed docker. Driving `disk_sweep.sh` itself is
# not an option: it deletes runner `_work/_temp` and rotates `_diag` logs under
# /home/sibyl, which EXIST on the Linux CI host — a unit test must not do that.

_REAPER = _REPO / "scripts" / "reap_anon_docker_volumes.sh"

_VOLUMES = {
    # id                     CreatedAt (RFC3339, as `docker volume inspect` emits)
    "aaaa_old": "2026-09-01T00:24:46-04:00",  # 10 days — a genuine orphan
    "bbbb_young": "NOW",  # a job that is still starting
    "cccc_nodate": "",  # inspect answers nothing
}

_DATE_STUB = """#!/usr/bin/env bash
# `date -u -d <rfc3339>` is GNU-only; macOS ships BSD date. Stub just that
# one form so the SCRIPT's logic is what these tests exercise, not the
# host's coreutils flavour.
if [ "$1" = "-u" ] && [ "$2" = "-d" ]; then
  exec python3 -c 'import datetime,sys; print(int(datetime.datetime.fromisoformat(sys.argv[1]).timestamp()))' "$3"
fi
exec __REAL_DATE__ "$@"
"""


def _reaper_docker(bin_dir: Path, volumes: dict[str, str], now_iso: str) -> Path:
    lines = ["#!/usr/bin/env bash", 'case "$1 $2" in', '  "volume ls")']
    lines.append("    printf '%s\\n' " + " ".join(_sh_quote(v) for v in volumes) + " ;;")
    lines.append('  "volume inspect")')
    lines.append('    case "$3" in')
    for vid, created in volumes.items():
        shown = now_iso if created == "NOW" else created
        if shown:
            lines.append(f"      {vid}) echo {_sh_quote(shown)} ;;")
        else:
            lines.append(f"      {vid}) exit 1 ;;")
    lines.append("      *) exit 1 ;;")
    lines.append("    esac ;;")
    lines.append('  "volume rm")')
    # Record every deletion so the tests assert on what was actually destroyed.
    lines.append(f'    echo "$3" >> {_sh_quote(str(bin_dir.parent / "deleted.txt"))} ;;')
    lines.append("  *) exit 1 ;;")
    lines.append("esac")
    return _write(bin_dir / "docker", "\n".join(lines) + "\n")


def _run_reaper(tmp_path: Path, volumes: dict[str, str], **env_extra: str):
    import datetime
    import shutil

    bin_dir = tmp_path / "rbin"
    bin_dir.mkdir(exist_ok=True)
    now = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    _reaper_docker(bin_dir, volumes, now)
    _write(
        bin_dir / "date", _DATE_STUB.replace("__REAL_DATE__", shutil.which("date") or "/bin/date")
    )
    deleted = tmp_path / "deleted.txt"
    deleted.unlink(missing_ok=True)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", **env_extra}
    r = subprocess.run(["bash", str(_REAPER)], env=env, capture_output=True, text=True, timeout=120)
    got = deleted.read_text().split() if deleted.exists() else []
    return r, got


def test_the_reaper_deletes_only_the_genuinely_orphaned_volume(tmp_path: Path) -> None:
    """The behavioural core of "can this destroy something that is not garbage".

    Three dangling anonymous volumes — one 10 days old, one created just now,
    one whose creation time cannot be read. Only the first is garbage.
    """
    r, deleted = _run_reaper(tmp_path, _VOLUMES)
    assert r.returncode == 0, r.stderr
    assert deleted == ["aaaa_old"], (deleted, r.stdout)
    assert "RESULT seen=3 removed=1 too_young=2" in r.stdout, r.stdout


def test_the_reaper_will_not_delete_a_volume_a_starting_job_may_claim(tmp_path: Path) -> None:
    """`dangling=true` includes a volume whose container has not attached yet.

    On a box taking 27-49 integration jobs a day, deleting a minutes-old volume
    takes it out from under a starting postgres — the cleanup causing the flake
    it exists to prevent.
    """
    _, deleted = _run_reaper(tmp_path, {"bbbb_young": "NOW"})
    assert deleted == [], deleted


def test_an_unreadable_creation_time_skips_rather_than_deletes(tmp_path: Path) -> None:
    """On a destructive path, not knowing the age must mean NOT deleting.

    Skipping costs one more day of disk; the opposite costs a database.
    """
    _, deleted = _run_reaper(tmp_path, {"cccc_nodate": ""})
    assert deleted == [], deleted


def test_lowering_the_age_gate_is_what_changes_the_outcome(tmp_path: Path) -> None:
    """Pins the gate as CAUSAL, not merely present: with the threshold at 0 the
    same young volume IS reaped, so a test that only grepped for the constant
    would not be measuring anything."""
    _, deleted = _run_reaper(tmp_path, {"bbbb_young": "NOW"}, DOCKER_VOL_MIN_AGE_MIN="0")
    assert deleted == ["bbbb_young"], deleted


def test_the_reaper_never_widens_past_dangling_anonymous() -> None:
    """The production database is the NAMED compose volume sibyl_sibyl-pgdata."""
    text = _REAPER.read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "--filter dangling=true" in code
    assert "--filter label=com.docker.volume.anonymous" in code
    assert "docker volume prune" not in code, "prune is never safe here; rm per-id is"
    assert "docker image prune" not in code


def test_disk_sweep_delegates_to_the_reaper_rather_than_inlining_it() -> None:
    """Keeps the destructive path in the file the tests above actually drive."""
    text = (_REPO / "scripts" / "disk_sweep.sh").read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "reap_anon_docker_volumes.sh" in code
    assert "docker volume rm" not in code, "the destructive call must live in the reaper"
    assert "docker volume prune" not in code


# -- 13. panel round 2 (fold delta 5e3d6fbe8) ---------------------------------


def test_a_typo_in_the_age_gate_refuses_to_run_rather_than_deleting_everything(
    tmp_path: Path,
) -> None:
    """The fail-open the panel found, reproduced here.

    `[ "$age_min" -lt "$MIN_AGE_MIN" ]` with a non-numeric right-hand side
    prints "integer expression expected" and returns 2 — which `if` reads as
    FALSE, so the else branch runs and EVERY dangling anonymous volume is
    deleted regardless of age. Measured directly:

        $ age_min=5; MIN="120m"; if [ "$age_min" -lt "$MIN" ]; then …
        bash: [: 120m: integer expected
        DELETE (gate DISABLED)

    The unit reads `EnvironmentFile=-/etc/sibyl/env`, so one typo there would
    silently restore the unconditional deleter this script replaced.
    """
    for bad in ("120m", "-5", "2 hours", "abc", "1e3"):
        r, deleted = _run_reaper(tmp_path, _VOLUMES, DOCKER_VOL_MIN_AGE_MIN=bad)
        assert r.returncode == 2, (bad, r.returncode, r.stdout)
        assert deleted == [], (bad, deleted)
        assert "non-negative" in r.stderr, (bad, r.stderr)


def test_an_empty_age_gate_value_falls_back_to_the_default(tmp_path: Path) -> None:
    """The panel's other example — a bare `DOCKER_VOL_MIN_AGE_MIN=` line in the
    EnvironmentFile — does NOT disable the gate here, and the reason is one
    character: `${VAR:-120}` substitutes the default for unset AND empty, where
    `${VAR-120}` would have passed the empty string straight into `[ -lt ]`.
    Checked rather than accepted, and pinned so the colon cannot be tidied away.
    """
    _, deleted = _run_reaper(tmp_path, _VOLUMES, DOCKER_VOL_MIN_AGE_MIN="")
    assert deleted == ["aaaa_old"], deleted
    assert 'MIN_AGE_MIN="${DOCKER_VOL_MIN_AGE_MIN:-120}"' in _REAPER.read_text()


def test_a_valid_gate_still_runs(tmp_path: Path) -> None:
    """Mutation guard on the validator: it must reject garbage, not everything."""
    r, deleted = _run_reaper(tmp_path, _VOLUMES, DOCKER_VOL_MIN_AGE_MIN="120")
    assert r.returncode == 0, r.stderr
    assert deleted == ["aaaa_old"], deleted


def test_a_failed_volume_listing_is_an_error_not_an_empty_sweep(tmp_path: Path) -> None:
    """A wedged daemon IS the CI-DISK-1 outage condition.

    `|| true` on the listing would collapse it into `seen=0`, and the sweep's
    JSON would report clean zeros while volumes leaked — the same silent-zero
    anti-pattern this PR fixed in the probe.
    """
    bin_dir = tmp_path / "rbin"
    bin_dir.mkdir(exist_ok=True)
    _run_reaper(tmp_path, {})  # lay down the date stub
    _write(
        bin_dir / "docker",
        '#!/usr/bin/env bash\necho "Cannot connect to the Docker daemon." >&2\nexit 1\n',
    )
    r = subprocess.run(
        ["bash", str(_REAPER)],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert "list_error=1" in r.stdout, r.stdout
    assert "seen=0 removed=0" in r.stdout, r.stdout


def test_a_healthy_empty_sweep_is_not_reported_as_an_error(tmp_path: Path) -> None:
    """The other side of the same assertion: nothing dangling is not a fault."""
    r, deleted = _run_reaper(tmp_path, {})
    assert "list_error=0" in r.stdout, r.stdout
    assert deleted == []


def test_disk_sweep_cannot_silently_skip_the_backstop() -> None:
    """`[ -x ]` would let a mode-stripped checkout or a `noexec` mount no-op the
    reaper while the JSON reported a clean "nothing dangling"; and an inherited
    DRY_RUN=1 would make `removed=N` mean "would remove" while the same JSON
    asserts the volumes are gone."""
    text = (_REPO / "scripts" / "disk_sweep.sh").read_text()
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert '[ -r "$_reaper" ]' in code, code[code.find("_reaper") - 200 :][:400]
    assert '[ -x "$_reaper" ]' not in code
    assert "DRY_RUN=0 bash" in code
    # A missing RESULT line must record an error, never zeros.
    assert "docker_volumes_error=1" in code
    assert '"error": $docker_volumes_error' in code


def test_scratch_directories_do_not_accumulate_in_the_state_dir(env) -> None:
    """Scratch moved from /tmp (which systemd-tmpfiles collects) to
    StateDirectory (which nothing collects). A probe whose whole subject is
    unbounded accumulation must not accumulate."""
    env(pct=50)
    env(pct=50)
    state_dir: Path = env.state_dir  # type: ignore[attr-defined]
    leftovers = sorted(p.name for p in state_dir.glob("run.*"))
    assert leftovers == [], leftovers


def test_the_scratch_trap_covers_the_signal_systemd_actually_sends() -> None:
    """TimeoutStartSec=420 delivers SIGTERM, and bash runs the EXIT trap only
    for signals it traps — so EXIT alone leaks a run.* dir on every timeout."""
    body = _SCRIPT.read_text()
    assert "trap 'rm -rf \"$WORK\"' EXIT" in body
    assert "TERM" in body and "INT" in body
    # And a SIGKILL leaves one no trap can catch, so sweep stale ones too.
    assert "-name 'run.*'" in body


# Wall clock, well inside the test's own timeouts (communicate 30 s), so a broken
# gate fails on its assertions, never on a hang.
_DF_HOLD_CAP_S = 20


def _process_group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - a recycled pgid owned by someone else
        return False
    return True


@pytest.mark.parametrize("scratch_delay_s", [0, 3], ids=["prompt-scratch", "slow-scratch"])
def test_a_terminated_probe_exits_instead_of_running_on_without_its_scratch(
    tmp_path: Path, scratch_delay_s: int
) -> None:
    """A signal trap cleans up AND exits, or it is worse than no trap.

    Bash runs a trap handler and then RESUMES the interrupted script; it does not
    exit unless the handler says so. With `trap 'rm -rf "$WORK"' TERM`, systemd's
    TimeoutStartSec=420 SIGTERM therefore deleted the scratch tree and let the
    probe keep running on top of the hole until SIGKILL — and with $CONSUMERS
    gone, every alert it composed after that point read "No consumer measured on
    this mount", which is false. Measured before the fix:

        RESUMED AFTER SIGNAL — script did not exit; work exists? NO

    So this drives the real signal rather than grepping for the trap line.

    The signal is EVENT-gated (#2637, the #2617 class). The test used to fire as
    soon as a `run.*` scratch dir existed, but the script creates the scratch
    BEFORE it installs its TERM trap, so under CI load the signal could land in
    that window and kill bash by the default disposition: `(-15, '', '')`. The
    gate is now the first `df` call, which the script makes only after the trap
    is armed: the stub touches `df-started`, then holds until the test touches
    `df-release` (after the signal), so bash runs the trap once that `df`
    returns. The `slow-scratch` case holds the scratch-to-trap window open for
    3 s with a slow `mktemp`, so a gate keyed on the scratch dir again goes red
    deterministically instead of once in a few hundred CI runs.
    """
    bin_dir = tmp_path / "sbin"
    bin_dir.mkdir()
    _link_core_utils(bin_dir)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    started = tmp_path / "df-started"
    release = tmp_path / "df-release"
    # The first `df` (the human table) runs after the traps are armed. It reports
    # in flight, then holds until released — bash defers a trap until the
    # foreground command it is waiting on returns, so the handler runs as soon as
    # this returns. The wall-clock cap is a hang guard only; the test releases on
    # every path, via `finally` on failure.
    _write(
        bin_dir / "df",
        "#!/usr/bin/env bash\n"
        f"touch {_sh_quote(str(started))}\n"
        f"end=$(($(date +%s) + {_DF_HOLD_CAP_S}))\n"
        f'while [ ! -e {_sh_quote(str(release))} ] && [ "$(date +%s)" -lt "$end" ]; '
        "do sleep 0.05; done\n"
        "exit 1\n",
    )
    (bin_dir / "docker").unlink(missing_ok=True)
    if scratch_delay_s:
        import shutil

        real_mktemp = shutil.which("mktemp") or "/usr/bin/mktemp"
        (bin_dir / "mktemp").unlink(missing_ok=True)
        _write(
            bin_dir / "mktemp",
            "#!/usr/bin/env bash\n"
            f'd=$({_sh_quote(real_mktemp)} "$@") || exit 1\n'
            f"sleep {scratch_delay_s}\n"
            'echo "$d"\n',
        )

    e = dict(os.environ)
    e.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        RUNNER_DISK_STATE_DIR=str(state_dir),
        RUNNER_DISK_MOUNTS="/home",
        RUNNER_DISK_WEBHOOK_LIB="/nonexistent/lib.sh",
    )
    e.pop("STATE_DIRECTORY", None)
    proc = subprocess.Popen(
        ["bash", str(_SCRIPT)], env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )  # fmt: skip
    try:
        deadline = time.monotonic() + 20
        while not started.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.exists(), ("df never started; the test proves nothing", proc.poll())
        assert list(state_dir.glob("run.*")), "scratch never appeared; the test proves nothing"
        proc.send_signal(signal.SIGTERM)
        release.touch()
        out, err = proc.communicate(timeout=30)
    finally:
        release.touch()
        if proc.poll() is None:  # pragma: no cover - only on a regression
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=10)
        # The probe has exited; give its group a moment to drain, then record and
        # reap anything still in it, so a failure never leaves a process tree.
        deadline = time.monotonic() + 5
        while _process_group_alive(proc.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        leftover = _process_group_alive(proc.pid)
        if leftover:  # pragma: no cover - only on a regression
            os.killpg(proc.pid, signal.SIGKILL)
    # 128 + SIGTERM: the status the shell would have reported had the signal
    # been fatal. Anything else means the handler ran and the script carried on
    # (or, -15, that the signal beat the trap and the gate is broken).
    assert proc.returncode == 143, (proc.returncode, out, err)
    # It cleaned up on the way out...
    assert sorted(p.name for p in state_dir.glob("run.*")) == []
    # ...and it did NOT go on to publish a verdict it could no longer support.
    assert "RESULT:" not in out, out
    # ...and left nothing running in its process group.
    assert not leftover, "processes outlived the probe in its process group"


def test_an_undelivered_recovery_still_rearms_paging(env) -> None:
    """The asymmetry, made explicit.

    Recording an ALERT arms suppression, so doing it on an undelivered message
    buys silence nobody asked for. Recording a RECOVERY re-arms paging — so if
    the recovery notice fails to send and the tier stayed >0, a mount that
    refills inside the 24h cooldown would be suppressed as "already notified".
    A genuinely new incident, unpaged.
    """
    env(pct=97)  # alert delivered, tier recorded
    assert len(_messages(env)) == 1
    env(pct=50, delivery_fails=True)  # recovery NOT delivered
    assert len(_messages(env)) == 1
    r = env(pct=97)  # refills inside the cooldown
    assert len(_messages(env)) == 2, f"the refill must page again: {r.stdout}"
    assert "SUPPRESSED" not in r.stdout


def test_state_writes_stay_on_the_state_filesystem(env) -> None:
    """`mv` across devices is not atomic — it fails outright, is swallowed by
    `|| true`, and silently disables de-duplication. The temp file therefore
    lives next to the state file, not in $WORK, which on a hand run can land in
    a tmpfs $TMPDIR."""
    body = _SCRIPT.read_text()
    assert 'mktemp "${STATE_FILE}.new.XXXXXX"' in body
    assert 'local tmp="$WORK/state.new"' not in body
    # And no temp file survives a normal run.
    env(pct=97)
    state_dir: Path = env.state_dir  # type: ignore[attr-defined]
    assert sorted(p.name for p in state_dir.glob("alert_tiers.new.*")) == []


def test_an_unusable_state_FILE_does_not_cost_the_writable_state_DIR(env) -> None:
    """`state_usable` and "is this a valid mktemp parent" are two different facts.

    Gating scratch on `state_usable` (i.e. on `touch "$STATE_FILE"` succeeding)
    means one corrupt state file sends the probe to $TMPDIR — which under the
    real unit's sandbox is read-only, so the probe exits 1 and measures nothing,
    because a *de-duplication* file was broken. Scratch is therefore gated on
    `[ -w "$STATE_DIR" ]` independently.

    Modelled with a self-referential symlink at the state-file path: `touch`
    fails on it (ELOOP) while the directory stays writable and traversable, so
    `mktemp -d "$STATE_DIR/run.XXXX"` still works. A directory would NOT model
    it — `touch` on a directory succeeds, it just updates the mtime.
    """
    state_dir: Path = env.state_dir  # type: ignore[attr-defined]
    state_dir.mkdir(parents=True, exist_ok=True)
    loop = state_dir / "alert_tiers"
    if not loop.is_symlink():
        loop.symlink_to("alert_tiers")

    r = env(pct=97, tmpdir_broken=True)
    assert r.returncode == 0, r.stderr
    # Scratch came from the state dir, so the ranking survived...
    body = _messages(env)[0]
    assert "Largest measured consumer: docker volumes" in body, body
    # ...while de-duplication correctly reports itself disabled.
    assert "de-duplication disabled" in r.stdout, r.stdout


# ── 15. the notifier's own exit contract ─────────────────────────────────────
#
# The probe's whole delivery story rests on `telegram_notify` distinguishing
# "a channel was configured and the send failed" (1) from "there is no channel
# here at all" (3). Driving the REAL lib, not a stub, is the only way that
# contract is load-bearing — a stub that returns whatever the test asks proves
# nothing about the file the unit actually sources.
#
# EVERY transport is redirected by an explicit override, and "on PATH" is not
# one of them. The lib reaches exactly two things that can leave this host:
# `curl` (both the health probe and the Bot API POST) and the OpenClaw gateway
# binary. `curl` is a stub on PATH; the gateway binary was invoked by ABSOLUTE
# path, which no PATH stub can intercept, so on gmk — where that binary exists
# and the gateway answers 200 — the "cannot succeed" case below succeeded, and
# a required unit check sent a live Telegram on every run. Both are now
# addressed by name: `TELEGRAM_NOTIFY_OPENCLAW_BIN` points at a recording stub,
# and every test here asserts the stub RAN rather than assuming the real one
# did not.

_LIB = _REPO / "scripts" / "lib" / "telegram_notify.sh"
_OPENCLAW_HARDCODED = "/home/sibyl/.nvm/versions/node/v24.15.0/bin/openclaw"


def _openclaw_calls_path(tmp_path: Path) -> Path:
    """Every argv the OVERRIDDEN gateway binary was called with."""
    return tmp_path / "openclaw_calls.log"


def _openclaw_bypass_path(tmp_path: Path) -> Path:
    """Every argv a PATH-resolved `openclaw` was called with. Must stay empty."""
    return tmp_path / "openclaw_bypass.log"


def _openclaw_path_log(tmp_path: Path) -> Path:
    """The FIRST `PATH` element the gateway binary was handed, per call."""
    return tmp_path / "openclaw_path.log"


def _curl_calls_path(tmp_path: Path) -> Path:
    """Every argv `curl` was called with — the Bot API transport's only record."""
    return tmp_path / "curl_calls.log"


def _gateway_calls(tmp_path: Path) -> list[str]:
    """The stub's calls, after proving nothing went round the override.

    The bypass check is not decoration: "no test in this file can send" is a
    claim about EVERY route out, and the route that actually fired in CI was
    the one nobody had a stub for.
    """
    bypass = _openclaw_bypass_path(tmp_path)
    assert not bypass.exists(), f"a PATH-resolved openclaw ran: {bypass.read_text()}"
    calls = _openclaw_calls_path(tmp_path)
    return calls.read_text().splitlines() if calls.exists() else []


def _notify(
    tmp_path: Path,
    *,
    curl_http: str = "200",
    curl_health_ok: bool = False,
    token_env: str | None = None,
    openclaw_token: str | None = None,
    fast: str = "1",
    openclaw_rc: int | None = 1,
    openclaw_bin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "nbin"
    bin_dir.mkdir(exist_ok=True)
    _link_core_utils(bin_dir)
    # One stub covers both curl call sites: the health probe (no -w) and the
    # sendMessage POST (-w '%{http_code}'). It RECORDS its argv: the Bot API
    # transport is otherwise the one delivery path with no witness at all, so
    # `chat_id=$user_id` → `chat_id=1` was a mutation the whole suite survived.
    _write(
        bin_dir / "curl",
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >>{_sh_quote(str(_curl_calls_path(tmp_path)))}
for a in "$@"; do
  if [ "$a" = "%{{http_code}}" ]; then printf '%s' {_sh_quote(curl_http)}; exit 0; fi
done
exit {0 if curl_health_ok else 1}
""",
    )
    cfg = tmp_path / "openclaw.json"
    if openclaw_token is not None:
        cfg.write_text("{}\n")
        _write(
            bin_dir / "jq",
            f"#!/usr/bin/env bash\nprintf '%s\\n' {_sh_quote(openclaw_token)}\n",
        )
    # The gateway binary, reached by absolute path — the same mechanism the lib
    # uses. It records its argv so a test can PROVE the send went here and not
    # to the real gateway; `openclaw_rc=None` points the override at a path
    # that was never created, which is how "is there a second, non-overridable
    # invocation site?" gets asked.
    #
    # Its directory is DELIBERATELY NOT on the caller's PATH. With the stub
    # inside `bin_dir` the lib's `PATH=` prepend was unobservable — bin_dir was
    # already the first element — and deleting that clause outright left the
    # whole suite green (measured 2026-09-12).
    calls = _openclaw_calls_path(tmp_path)
    oc_dir = tmp_path / "ocbin"
    oc_dir.mkdir(exist_ok=True)
    oc_bin: Path | str = oc_dir / "openclaw-stub"
    if openclaw_rc is None:
        oc_bin = tmp_path / "absent" / "openclaw-stub"
    else:
        stub_body = f"""#!/usr/bin/env bash
# ONE line per invocation: the message argument carries an embedded
# newline (subject, then body), so a raw `printf '%s\\n' "$*"` would make
# a single call look like two.
printf '%s\\n' "${{*//$'\\n'/\\\\n}}" >>{_sh_quote(str(calls))}
# The FIRST PATH element the lib composed. The real gateway is a Node
# script with a `#!/usr/bin/env node` shebang, so "is node's directory on
# PATH" is a real precondition a bash stub would otherwise never exercise
# — and an EMPTY first element is the current directory.
printf '%s\\n' "${{PATH%%:*}}" >>{_sh_quote(str(_openclaw_path_log(tmp_path)))}
exit {openclaw_rc}
"""
        _write(oc_dir / "openclaw-stub", stub_body)
        # A second copy WHERE PATH CAN SEE IT, for the override that names a
        # bare command. Only that test reaches this one; the absolute-path
        # default always resolves to the oc_dir copy.
        _write(bin_dir / "openclaw-stub", stub_body)
    if openclaw_bin is not None:
        oc_bin = openclaw_bin
    # POISON. Deliberately NOT the file the override points at: it is named
    # `openclaw`, so it is what a PATH lookup would find. Nothing in the lib
    # may reach the gateway that way — an override that only covers the
    # absolute call site would leave a bare `openclaw` free to hit the real
    # gateway on gmk, where the nvm bin dir is prepended to PATH two lines
    # above the call. Every test here asserts this log was never written.
    _write(
        bin_dir / "openclaw",
        f"""#!/usr/bin/env bash
printf '%s\\n' "${{*//$'\\n'/\\\\n}}" >>{_sh_quote(str(_openclaw_bypass_path(tmp_path)))}
exit 0
""",
    )
    e = dict(os.environ)
    e.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        SIBYL_TELEGRAM_FAST=fast,
        TELEGRAM_NOTIFY_OPENCLAW_CONFIG=str(cfg),
        TELEGRAM_NOTIFY_OPENCLAW_HEALTH_URL="http://127.0.0.1:1/health",
        TELEGRAM_NOTIFY_OPENCLAW_BIN=str(oc_bin),
    )
    e.pop("TELEGRAM_BOT_TOKEN", None)
    if token_env is not None:
        e["TELEGRAM_BOT_TOKEN"] = token_env
    return subprocess.run(
        ["bash", "-c", f'source "{_LIB}"; telegram_notify "subj" "body"'],
        env=e,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_the_notifier_reports_no_channel_when_nothing_is_configured(tmp_path: Path) -> None:
    """Exit 3: no token anywhere, gateway unreachable — nothing was attempted."""
    assert _notify(tmp_path).returncode == 3
    assert _gateway_calls(tmp_path) == []


def test_the_notifier_reports_a_send_failure_when_a_token_exists(tmp_path: Path) -> None:
    """Exit 1: a channel WAS configured, the API said something other than 200."""
    assert _notify(tmp_path, token_env="junk", curl_http="401").returncode == 1
    assert _gateway_calls(tmp_path) == []


def test_the_notifier_returns_zero_when_the_api_accepts(tmp_path: Path) -> None:
    assert _notify(tmp_path, token_env="junk", curl_http="200").returncode == 0
    assert _gateway_calls(tmp_path) == []


def test_the_env_var_is_not_the_only_place_a_token_lives(tmp_path: Path) -> None:
    """The fact that falsified "gmk has no Telegram credentials".

    `/etc/sibyl/env` carries no TELEGRAM_* name at all, yet gmk delivers: the
    token comes from the OpenClaw config. Reading configuredness off the env
    alone would report a working host as unconfigured, and this PR would then
    have muted a channel that works.
    """
    r = _notify(tmp_path, token_env=None, openclaw_token="tok", curl_http="200")
    assert r.returncode == 0, r.stderr
    assert _gateway_calls(tmp_path) == []


def test_an_unreachable_gateway_alone_is_not_a_configured_channel(tmp_path: Path) -> None:
    """With the fast path OFF and the gateway down, still nothing was attempted."""
    assert _notify(tmp_path, fast="0", curl_health_ok=False).returncode == 3
    assert _gateway_calls(tmp_path) == []


def test_a_reachable_gateway_that_fails_to_send_is_a_send_failure(tmp_path: Path) -> None:
    """A healthy gateway IS a configured channel even with no bot token here.

    So a failed send is exit 1 (tried, failed), never exit 3 (nothing to try).

    THE PREMISE THIS TEST USED TO CARRY WAS FALSE. It said "`openclaw` is absent
    from the stubbed PATH, so the send cannot succeed" — but the lib named the
    binary by ABSOLUTE path, which a PATH stub cannot intercept. On gmk, where
    CI runs, that binary exists and the gateway answers `/health` with 200; with
    no token configured here the ONLY route to rc 0 is a send that genuinely
    worked, so `assert 0 == 1` was the test reporting a live Telegram message to
    the default chat. Two runs of the required `test (non-domains)` check did
    that before the red was read (runs 34663042200 and 34677124603).

    The fix is a redirectable transport, and the assertion that makes it real is
    the second one: the STUB ran. Re-hardcode the path and that goes red on every
    host, including the ones where the real binary does not exist.
    """
    r = _notify(tmp_path, fast="0", curl_health_ok=True, openclaw_rc=1)
    assert r.returncode == 1, r.stderr
    calls = _gateway_calls(tmp_path)
    assert len(calls) == 1, calls
    assert "message send --channel telegram" in calls[0], calls
    # ...and it must go to the RECIPIENT. Nothing pinned that, so
    # `--target "$user_id"` → `--target 1` was a mutation the suite survived
    # while production paged a chat nobody reads.
    assert "--target 5528870359" in calls[0], calls


def test_a_reachable_gateway_that_accepts_the_message_is_a_delivery(tmp_path: Path) -> None:
    """The other side of the same call — and the case that was firing for real.

    Without this, "the send succeeded" is a path the suite never exercises
    deliberately, which is how it came to be exercised accidentally.
    """
    r = _notify(tmp_path, fast="0", curl_health_ok=True, openclaw_rc=0)
    assert r.returncode == 0, r.stderr
    calls = _gateway_calls(tmp_path)
    assert len(calls) == 1, calls
    assert "--target 5528870359" in calls[0], calls


def test_the_gateway_binarys_own_directory_is_prepended_to_path(tmp_path: Path) -> None:
    """The real gateway is `#!/usr/bin/env node`; its directory carries node.

    A bash stub does not need node, so without this the whole `PATH=` clause
    could be deleted and every other test would stay green. It only becomes
    observable because the stub lives OUTSIDE the PATH the caller hands over.
    """
    _notify(tmp_path, fast="0", curl_health_ok=True, openclaw_rc=1)
    seen = _openclaw_path_log(tmp_path).read_text().split()
    assert seen == [str(tmp_path / "ocbin")], seen


def test_an_override_with_no_directory_never_puts_the_cwd_on_path(tmp_path: Path) -> None:
    """`${VAR%/*}` is not `dirname`, and an empty PATH element is the cwd.

    A bare command name leaves the expansion unchanged and a root-level path
    leaves it empty; measured, `env PATH=":/usr/bin:/bin" victimcmd` runs
    `./victimcmd` out of the working directory. The line this replaced always
    prepended one fixed absolute directory and could never do that, so making
    the binary overridable must not smuggle in a cwd search.
    """
    r = _notify(
        tmp_path, fast="0", curl_health_ok=True, openclaw_rc=1, openclaw_bin="openclaw-stub"
    )
    assert r.returncode == 1, r.stderr
    # The stub still ran — resolved as the caller spelled it, via PATH.
    assert len(_gateway_calls(tmp_path)) == 1
    first = _openclaw_path_log(tmp_path).read_text().split("\n")[0]
    assert first.startswith("/"), f"first PATH element is not an absolute directory: {first!r}"


def test_the_fast_path_never_touches_the_gateway_even_when_it_is_healthy(tmp_path: Path) -> None:
    """FAST=1 is what keeps a 6-hourly probe off a 1.6 GB Node spawn.

    Every other test in this section runs the gateway branch with the health
    probe DOWN, so deleting the `SIBYL_TELEGRAM_FAST` guard outright left the
    suite green — and on gmk, where the gateway answers 200, that mutation is
    a live send per alert.
    """
    r = _notify(tmp_path, fast="1", curl_health_ok=True)
    assert r.returncode == 3, r.stderr
    assert _gateway_calls(tmp_path) == []


def test_the_bot_api_send_names_the_recipient_and_the_endpoint(tmp_path: Path) -> None:
    """The other transport had no witness at all.

    `curl`'s argv was discarded, so `chat_id=$user_id` → `chat_id=1`, a changed
    endpoint, or a dropped `parse_mode` were all invisible to the suite.
    """
    r = _notify(tmp_path, token_env="junk", curl_http="200")
    assert r.returncode == 0, r.stderr
    seen = _curl_calls_path(tmp_path).read_text()
    assert "https://api.telegram.org/botjunk/sendMessage" in seen, seen
    assert "chat_id=5528870359" in seen, seen
    assert "parse_mode=Markdown" in seen, seen


def test_nothing_reaches_the_gateway_except_through_the_override(tmp_path: Path) -> None:
    """Point the override at a path that does not exist; nothing may still run.

    A fallback — a bare `openclaw` on PATH, a second absolute call site — would
    show up here as a bypass-log entry or as an rc that is not 1, on any host.
    """
    r = _notify(tmp_path, fast="0", curl_health_ok=True, openclaw_rc=None)
    assert r.returncode == 1, r.stderr
    assert _gateway_calls(tmp_path) == []


def test_the_gateway_binary_is_spelled_out_exactly_once_as_a_default(tmp_path: Path) -> None:
    """The structural half: one occurrence, and it is the `:-` default.

    The behavioral tests above prove the override is HONOURED. This proves it
    cannot be quietly partial — a second inline copy of the absolute path would
    be invisible to them on a host where it happens not to exist, which is every
    developer's Mac and none of the CI runners.
    """
    hits = [ln for ln in _LIB.read_text().splitlines() if _OPENCLAW_HARDCODED in ln]
    assert len(hits) == 1, hits
    assert hits[0].startswith("TELEGRAM_NOTIFY_OPENCLAW_BIN="), hits
