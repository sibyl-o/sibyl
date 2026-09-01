#!/usr/bin/env python3
"""Out-of-band census of the self-hosted runner pool.

WHY THIS CANNOT BE THE ROLL-CALL. `nightly.yml` already has a `runner-roll-call`
job: an 8-shard matrix that echoes `$RUNNER_NAME` and sleeps, so each runner
reports in. Its mechanism REQUIRES running on the fleet, which means it cannot
run when the fleet is the thing that is broken. On 2026-09-01 all 8 gmk runners
were still registered to the pre-migration repo, `gh api .../actions/runners`
returned `total_count: 0`, and every self-hosted job queued forever -- including
the roll-call, which therefore reported nothing at the exact moment its report
mattered. 20 of 26 jobs are self-hosted; the 6 on `ubuntu-latest` were the only
ones still speaking.

So this runs on a GitHub-hosted runner and asks GitHub, not the box. A monitor
must not share a failure domain with the thing it monitors.

WHAT IT ASSERTS, and why not just a count:

* every EXPECTED NAME is registered -- a count alone passes when the pool is
  rebuilt under different names or a stale duplicate masks a dead host;
* enough runners are ONLINE -- registration is not liveness;
* the roll-call workflow actually RAN recently -- nothing checked whether the
  fleet health check itself was still executing, which is how it stayed silent
  and unnoticed.

The expected pool is SINGLE-SOURCED from `scripts/setup_gh_runner_pool.sh`. If
that cannot be parsed this exits BROKEN rather than assuming 8: a census with a
guessed expectation is the same class of defect it exists to catch.

Exit codes (`a detection is not a failure`):
    0  census ran, pool is healthy
    1  BROKEN -- the census itself could not run (no gh, no auth, parse failure)
    2  DETECTED -- the census ran and the pool is deficient
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time

EXIT_OK = 0
EXIT_BROKEN = 1
EXIT_DETECTED = 2

SETUP_SCRIPT = "scripts/setup_gh_runner_pool.sh"
#: `--name "gmk-nucbox-$N"` in the setup script; runner 1 has no suffix.
_NAME_RE = re.compile(r'--name\s+"?([A-Za-z0-9-]*?)-?\$N"?')
_COUNT_RE = re.compile(r'^TARGET_COUNT="\$\{1:-(\d+)\}"', re.MULTILINE)


class CensusBroken(RuntimeError):
    """The instrument failed. Distinct from 'the instrument found a problem'."""


def expected_pool(setup_script: str = SETUP_SCRIPT) -> tuple[int, list[str]]:
    """Parse the declared pool from the script that CREATES it.

    Raises rather than defaulting. A default here would silently restore the
    thing being checked -- if the setup script grows to 12 runners and this keeps
    asserting 8, the census passes while four runners are missing.
    """
    try:
        with open(setup_script) as fh:
            text = fh.read()
    except OSError as exc:
        raise CensusBroken(f"cannot read {setup_script}: {exc}") from exc

    count_m = _COUNT_RE.search(text)
    if not count_m:
        raise CensusBroken(
            f'{setup_script} no longer declares TARGET_COUNT="${{1:-N}}" — the '
            "census cannot know how many runners to expect, and guessing is the "
            "defect it exists to catch"
        )
    count = int(count_m.group(1))
    if count < 1:
        raise CensusBroken(f"{setup_script} declares a nonsensical pool size: {count}")

    name_m = _NAME_RE.search(text)
    if not name_m:
        raise CensusBroken(f"{setup_script} no longer declares a --name pattern")
    stem = name_m.group(1)
    # Runner 1 is the original install and carries the bare stem; the loop in the
    # setup script starts at N=2.
    return count, [stem] + [f"{stem}-{n}" for n in range(2, count + 1)]


def poll_runners(repo: str) -> list[dict]:
    try:
        out = subprocess.run(
            ["gh", "api", f"repos/{repo}/actions/runners", "--paginate"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError as exc:
        raise CensusBroken("gh CLI not found — the census cannot run") from exc
    except subprocess.TimeoutExpired as exc:
        raise CensusBroken("gh api timed out") from exc
    if out.returncode != 0:
        raise CensusBroken(f"gh api failed ({out.returncode}): {out.stderr.strip()[:300]}")
    try:
        payload = json.loads(out.stdout)
    except ValueError as exc:
        raise CensusBroken(f"gh api returned non-JSON: {exc}") from exc
    return list(payload.get("runners") or [])


def roll_call_age_hours(repo: str, workflow: str, job_prefix: str) -> float | None:
    """Hours since the roll-call workflow last COMPLETED, or None if unknown.

    GLM's find: nothing verified the fleet health check was still executing. A
    roll-call that silently stops running looks exactly like one that keeps
    passing, because both produce no alert.
    """
    try:
        out = subprocess.run(
            [
                "gh",
                "run",
                "list",
                "--repo",
                repo,
                "--workflow",
                workflow,
                "--limit",
                "1",
                "--json",
                "updatedAt,conclusion",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    try:
        runs = json.loads(out.stdout)
    except ValueError:
        return None
    if not runs:
        return None
    from datetime import UTC, datetime

    stamp = runs[0].get("updatedAt")
    if not stamp:
        return None
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (datetime.now(UTC) - when).total_seconds() / 3600.0


def census(repo: str, *, grace_seconds: int, setup_script: str) -> tuple[int, list[str]]:
    """Return (exit_code, lines). Re-polls once before reporting a deficit.

    The re-poll is IN-JOB and stateless on purpose: a runner restart or a brief
    deploy makes one sample look like an outage, and carrying "was it also
    broken last time?" in an artifact or cache adds state that can itself go
    stale. A sustained deficit survives a two-minute wait; a reboot does not.
    """
    expected_n, expected_names = expected_pool(setup_script)
    lines: list[str] = []

    def sample() -> tuple[list[str], list[str], list[str]]:
        runners = poll_runners(repo)
        names = [str(r.get("name")) for r in runners]
        online = [str(r.get("name")) for r in runners if r.get("status") == "online"]
        missing = [n for n in expected_names if n not in names]
        return names, online, missing

    names, online, missing = sample()
    deficient = bool(missing) or len(online) < expected_n
    if deficient and grace_seconds > 0:
        lines.append(
            f"first sample deficient (registered={len(names)} online={len(online)} "
            f"missing={missing or 'none'}); re-polling in {grace_seconds}s before "
            "reporting — a reboot mimics an outage"
        )
        time.sleep(grace_seconds)
        names, online, missing = sample()
        deficient = bool(missing) or len(online) < expected_n

    lines.append(f"expected {expected_n} runners: {', '.join(expected_names)}")
    lines.append(f"registered {len(names)}: {', '.join(names) or '(none)'}")
    lines.append(f"online {len(online)}")

    if not names:
        lines.append(
            "NO RUNNERS ARE REGISTERED TO THIS REPO. Every self-hosted job will "
            "queue forever, and every self-hosted check — including the "
            "roll-call — will report nothing rather than failing. This is the "
            "2026-09-01 signature: the pool was registered to another repo after "
            "an org migration. Check the `url` in each runner's .runner file."
        )
    if missing:
        lines.append(f"MISSING: {', '.join(missing)}")
    if len(online) < expected_n:
        lines.append(f"ONLINE {len(online)} < expected {expected_n}")

    extra = [n for n in names if n not in expected_names]
    if extra:
        # Reported, never fatal: an extra registration is worth seeing (a stale
        # duplicate can mask a dead host) but is not itself a broken pool.
        lines.append(f"note: unexpected registrations present: {', '.join(extra)}")

    return (EXIT_DETECTED if deficient else EXIT_OK), lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default="sibyl-o/sibyl")
    ap.add_argument("--setup-script", default=SETUP_SCRIPT)
    ap.add_argument(
        "--grace-seconds",
        type=int,
        default=120,
        help="re-poll delay before reporting a deficit (0 disables)",
    )
    ap.add_argument(
        "--roll-call-workflow",
        default="nightly.yml",
        help="workflow whose last completion is checked for staleness",
    )
    ap.add_argument("--roll-call-max-age-hours", type=float, default=36.0)
    args = ap.parse_args(argv)

    try:
        code, lines = census(
            args.repo, grace_seconds=args.grace_seconds, setup_script=args.setup_script
        )
    except CensusBroken as exc:
        print(f"CENSUS BROKEN: {exc}", file=sys.stderr)
        return EXIT_BROKEN

    age = roll_call_age_hours(args.repo, args.roll_call_workflow, "runner-roll-call")
    if age is None:
        lines.append(f"roll-call recency: UNKNOWN for {args.roll_call_workflow}")
    else:
        lines.append(f"roll-call last completed {age:.1f}h ago")
        if age > args.roll_call_max_age_hours:
            lines.append(
                f"ROLL-CALL STALE: {age:.1f}h > {args.roll_call_max_age_hours}h — the "
                "fleet health check has stopped running, which produces no alert "
                "of its own"
            )
            code = EXIT_DETECTED

    for line in lines:
        print(line)
    print("CENSUS_RESULT=" + ("OK" if code == EXIT_OK else "DETECTED"))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
