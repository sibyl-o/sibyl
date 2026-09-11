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
import subprocess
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
    bin_dir: Path, *, pct: int, home_root: Path, size_bytes: int = 750_000_000_000
) -> None:
    """A `df` stub covering all three shapes the script issues.

    `df -P <path>`      → mount_of()      (2 lines, mount in col 6)
    `df -h <mounts>`    → the human table printed for the operator
    `df -B1 -P <m...>`  → the byte table the alert arithmetic reads
    """
    used = size_bytes * pct // 100
    avail = size_bytes - used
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
  for m in "$@"; do echo "/dev/fake 790G 385G 365G {pct}% $m"; done
  exit 0
fi
if [ "$1" = "-B1" ]; then
  echo "Filesystem 1-blocks Used Available Capacity Mounted on"
  shift 2
  for m in "$@"; do echo "/dev/fake {size_bytes} {used} {avail} {pct}% $m"; done
  exit 0
fi
exit 1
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
    _write(
        bin_dir / "du",
        f"""#!/usr/bin/env bash
last=""
for a in "$@"; do last="$a"; done
case "$last" in
  */_work)              n={work_bytes} ;;
  */.opam-*|*/opam-tmp-*) n={opam_bytes} ;;
  */uv-*)               n={uv_bytes} ;;
  *) n=0 ;;
esac
case "$*" in
  *--total*) printf '%s\\t%s\\n%s\\ttotal\\n' "$n" "$last" "$n" ;;
  *) printf '%s\\t%s\\n' "$n" "$last" ;;
esac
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
    lib = _write(
        tmp_path / "telegram_stub.sh",
        f"""#!/usr/bin/env bash
telegram_notify() {{
  if [ "${{STUB_DELIVERY_FAILS:-0}}" = "1" ]; then return 1; fi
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
        state: bool = True,
        docker_present: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        _fake_df(bin_dir, pct=pct, home_root=home_root)
        _fake_docker(bin_dir, df_out=docker_df, dangling=dangling, ok=docker_ok)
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
        e.update(
            PATH=path,
            RUNNER_DISK_WEBHOOK_LIB=str(lib),
            RUNNER_DISK_STATE_DIR=str(state_dir if state else tmp_path / "blocked" / "sub"),
            RUNNER_DISK_HOME_ROOT=str(home_root),
            RUNNER_DISK_MOUNTS=mounts,
            STUB_DELIVERY_FAILS="1" if delivery_fails else "0",
        )
        e.pop("STATE_DIRECTORY", None)
        e.update(extra_env or {})
        return subprocess.run(
            ["bash", str(_SCRIPT)], env=e, capture_output=True, text=True, timeout=120
        )

    run.sent = sent  # type: ignore[attr-defined]
    run.state_dir = state_dir  # type: ignore[attr-defined]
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
    assert "Largest consumer: docker volumes" in body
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
    assert "Largest consumer: runner _work" in body, body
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
    assert "Largest consumer: runner _work" in body, body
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
    assert "Largest consumer: runner _work" in body, body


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


def test_disk_sweep_backstop_filters_to_anonymous_dangling_only() -> None:
    """The backstop runs daily as `sibyl`, which can reach the docker socket.

    An unfiltered prune there would delete `sibyl_sibyl-pgdata` — the
    production database — during any window in which `sibyl-db-1` is stopped.
    """
    text = (_REPO / "scripts" / "disk_sweep.sh").read_text()
    # Parse CODE, not raw text: the file's own comment block explains why a
    # bare `docker volume prune` is unsafe, and a substring check would read
    # that warning as the thing it warns against. (Caught by this test on its
    # first run — the same failure mode `test_alert_script_exit_codes.py`
    # documents for `SuccessExitStatus`.)
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "--filter dangling=true" in code
    assert "--filter label=com.docker.volume.anonymous" in code
    assert "docker volume prune" not in code, "prune is never safe here; rm per-id is"
    assert "docker image prune" not in code, "images are shared with production containers"
    assert "docker volume rm" in code
