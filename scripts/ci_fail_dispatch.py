"""CI-fail → patch-proposal dispatcher (SSL #4).

Triggered by ``.github/workflows/ci-fail-dispatch.yml`` on
``workflow_run`` events whose conclusion is ``failure``. The job calls
this script with the upstream workflow run id; it:

1. Pulls the failing job's logs via ``gh run view --log-failed``.
2. Computes a dedup key ``{commit_sha}:{run_id}`` so re-runs of the
   same workflow on the same commit don't spawn duplicate sessions.
3. Builds a structured prompt + saves a manifest to
   ``data/ci_dispatch/<sha>_<run_id>.json``.
4. Spawns the configured fixer (``claude`` CLI by default) with the
   manifest path as input. The fixer runs detached — this script
   returns as soon as dispatch succeeds.

Skipping
--------
Set ``SIBYL_CI_DISPATCH_DISABLED=1`` to make the script no-op (useful
for first-deploy testing without spawning sessions).

Set ``--dry-run`` (or ``SIBYL_CI_DISPATCH_DRY_RUN=1``) to compute the
manifest + show what would be spawned, without actually invoking the
fixer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("sibyl.ci_fail_dispatch")

# How much of the failing log to feed the fixer. Caps the prompt at a
# reasonable size for any LLM context window without losing the tail
# of the traceback (which is where the actionable signal lives).
MAX_LOG_BYTES = 40_000

# Where dispatch manifests live. Each is one (commit_sha, run_id) →
# one JSON file; presence = "we already dispatched, don't re-spawn".
DEFAULT_DISPATCH_DIR = Path("data/ci_dispatch")


# Default fixer: invoke `claude` non-interactively with the manifest
# path as the seed prompt. Shell-tokenized — single string with shell
# quoting is fine.
#
# Pinned binary path: SIBYL_CLAUDE_CLI_BIN env > /home/sibyl/.local/bin/claude
# > PATH lookup. Avoids systemd-context PATH issues that previously caused
# `claude --print` invocations to exit 1 (Phase 1 of stabilization plan).
def _resolve_claude_bin_default() -> str:
    import shutil

    override = os.environ.get("SIBYL_CLAUDE_CLI_BIN")
    if override and Path(override).is_file():
        return override
    pinned = "/home/sibyl/.local/bin/claude"
    if Path(pinned).is_file():
        return pinned
    return shutil.which("claude") or "claude"


DEFAULT_FIXER_CMD = f"{_resolve_claude_bin_default()} --print --dangerously-skip-permissions"


@dataclass
class DispatchManifest:
    """Self-contained record of one CI-fail dispatch event."""

    schema_version: int
    run_id: int
    workflow: str
    commit_sha: str
    head_branch: str
    repo: str
    triggered_at: str
    failed_jobs: list[str]
    log_excerpt: str
    log_bytes_attached: int
    log_bytes_total: int
    dedup_key: str
    prompt: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ─── log fetch ──────────────────────────────────────────────────────────


def _have(binary: str) -> bool:
    return shutil.which(binary) is not None


def fetch_failing_log(run_id: int, *, repo: str | None = None) -> str:
    """Best-effort retrieval of the failing-job log via the gh CLI.

    Returns ``""`` on any failure so dispatch can still proceed with
    just the workflow metadata. Caller decides whether the empty log
    is enough signal to spawn a fixer.
    """
    if not _have("gh"):
        logger.warning("gh CLI not found — log fetch disabled")
        return ""
    args = ["gh", "run", "view", str(run_id), "--log-failed"]
    if repo:
        args.extend(["-R", repo])
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("gh run view %s failed: %s", run_id, exc)
        return ""
    if out.returncode != 0:
        logger.warning("gh run view %s exited %d: %s", run_id, out.returncode, out.stderr.strip())
        return ""
    return out.stdout


def fetch_failed_jobs(run_id: int, *, repo: str | None = None) -> list[str]:
    """List of failing job names — used for the prompt header."""
    if not _have("gh"):
        return []
    args = [
        "gh",
        "run",
        "view",
        str(run_id),
        "--json",
        "jobs",
        "--jq",
        '.jobs[] | select(.conclusion=="failure") | .name',
    ]
    if repo:
        args.extend(["-R", repo])
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if out.returncode != 0:
        return []
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


# ─── pure helpers (unit-tested) ─────────────────────────────────────────


def truncate_log(log: str, *, max_bytes: int = MAX_LOG_BYTES) -> tuple[str, int]:
    """Keep the *tail* of the log — that's where the failure surfaces.

    Returns ``(excerpt, total_bytes_of_input)``.
    """
    raw = log.encode("utf-8", errors="replace")
    total = len(raw)
    if total <= max_bytes:
        return log, total
    keep = raw[-max_bytes:]
    # Don't start mid-multibyte-char.
    excerpt = keep.decode("utf-8", errors="replace")
    # Drop the first (likely truncated) line.
    if "\n" in excerpt:
        excerpt = excerpt.split("\n", 1)[1]
    return f"...[truncated {total - max_bytes} bytes]...\n{excerpt}", total


def dedup_key(commit_sha: str, run_id: int) -> str:
    raw = f"{commit_sha}:{int(run_id)}"
    h = hashlib.sha1(raw.encode()).hexdigest()[:16]  # noqa: S324 — non-crypto dedup
    return f"{commit_sha[:12]}_{run_id}_{h}"


def build_prompt(
    *,
    workflow: str,
    commit_sha: str,
    head_branch: str,
    failed_jobs: list[str],
    log_excerpt: str,
) -> str:
    """The seed prompt fed to the fixer session.

    Goal: make the fixer self-contained — it should not need to discover
    the failing run on its own. We name the workflow, commit, jobs, and
    paste the trimmed log tail. The fixer is expected to:

    1. checkout commit_sha into a fix branch
    2. reproduce the failure locally (run the same job command if obvious)
    3. propose a patch
    4. run the lint/test that failed
    5. push + open a PR if green
    """
    jobs_str = ", ".join(failed_jobs) if failed_jobs else "(unknown — check workflow)"
    return (
        f"# CI failure on {workflow} (commit {commit_sha[:12]}, branch {head_branch})\n"
        f"\n"
        f"Failed job(s): {jobs_str}\n"
        f"\n"
        f"Your task: diagnose the failure from the log tail below, propose a\n"
        f"minimal patch, run the failing job locally to verify it goes green,\n"
        f"then push your branch and open a PR. Branch off this commit\n"
        f"({commit_sha}) — do NOT base the fix on `main` if it has moved.\n"
        f"\n"
        f"Constraints:\n"
        f"- Do not amend or force-push the failing commit; create a new commit.\n"
        f"- Do not change CI config to make the test pass — fix the underlying issue.\n"
        f"- If the failure is a flake (timing, network), confirm it on a 2nd run\n"
        f"  before opening a PR; don't paper over it.\n"
        f"\n"
        f"--- failing log tail ---\n"
        f"{log_excerpt}\n"
        f"--- end log ---\n"
    )


def manifest_path(dispatch_dir: Path, key: str) -> Path:
    return dispatch_dir / f"{key}.json"


def already_dispatched(dispatch_dir: Path, key: str) -> bool:
    return manifest_path(dispatch_dir, key).is_file()


def already_dispatched_for_sha(dispatch_dir: Path, commit_sha: str) -> bool:
    """True iff ANY dispatch manifest already exists for this commit, regardless
    of run_id.

    COR-6: a single broken main commit fails BOTH gating workflows (CI and Test)
    with DIFFERENT run_ids, so the per-(sha, run_id) key lets each fire its own
    fixer. One fixer per commit is the intent (the manifest means "we already
    dispatched, don't re-spawn"), so dedup at the commit level too. The
    concurrency group in ci-fail-dispatch.yml serializes the two runs per
    head_sha, so the first has written its manifest before the second checks."""
    if not dispatch_dir.is_dir():
        return False
    return any(dispatch_dir.glob(f"{commit_sha[:12]}_*.json"))


def write_manifest(dispatch_dir: Path, manifest: DispatchManifest) -> Path:
    dispatch_dir.mkdir(parents=True, exist_ok=True)
    path = manifest_path(dispatch_dir, manifest.dedup_key)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest.to_dict(), indent=2))
    os.replace(tmp, path)
    return path


# ─── orchestration ──────────────────────────────────────────────────────


def build_manifest(
    *,
    run_id: int,
    workflow: str,
    commit_sha: str,
    head_branch: str,
    repo: str,
    log_text: str,
    failed_jobs: list[str],
    triggered_at: str | None = None,
) -> DispatchManifest:
    excerpt, total_bytes = truncate_log(log_text)
    prompt = build_prompt(
        workflow=workflow,
        commit_sha=commit_sha,
        head_branch=head_branch,
        failed_jobs=failed_jobs,
        log_excerpt=excerpt,
    )
    return DispatchManifest(
        schema_version=1,
        run_id=run_id,
        workflow=workflow,
        commit_sha=commit_sha,
        head_branch=head_branch,
        repo=repo,
        triggered_at=triggered_at or datetime.now(UTC).isoformat(),
        failed_jobs=failed_jobs,
        log_excerpt=excerpt,
        log_bytes_attached=len(excerpt.encode("utf-8")),
        log_bytes_total=total_bytes,
        dedup_key=dedup_key(commit_sha, run_id),
        prompt=prompt,
    )


def spawn_fixer(
    manifest: DispatchManifest,
    *,
    fixer_cmd: str,
    log_path: Path | None = None,
) -> subprocess.Popen[bytes] | None:
    """Spawn the fixer detached, feeding the seed prompt on stdin.

    Returns the Popen handle so the caller can verify dispatch happened
    (we do NOT wait for completion — the fixer runs asynchronously).
    """
    cmd = shlex.split(fixer_cmd)
    if not cmd:
        logger.error("fixer command is empty — nothing to spawn")
        return None
    if not _have(cmd[0]):
        logger.error("fixer binary %r not found in PATH", cmd[0])
        return None
    # Bound the detached session (audit 2026-05-29 — ci-fail-dispatch
    # orphan-process risk). Without this, a hung headless `claude` survives
    # the runner job (start_new_session=True) and accumulates on the prod
    # host, competing with the live trader for CPU. `timeout` sends SIGTERM
    # after the duration, then SIGKILL 60s later. Set SIBYL_CI_FIXER_TIMEOUT
    # to 0/off/none to disable.
    fixer_timeout = os.environ.get("SIBYL_CI_FIXER_TIMEOUT", "30m").strip()
    if fixer_timeout and fixer_timeout.lower() not in ("0", "off", "none") and _have("timeout"):
        cmd = ["timeout", "--signal=TERM", "--kill-after=60s", fixer_timeout, *cmd]
    log_fh: Any = None
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # Open the file once; redirect both streams to it so the fixer's
        # output is recoverable for post-mortem.
        log_fh = log_path.open("ab")
    stdout_target = log_fh if log_fh is not None else subprocess.DEVNULL
    stderr_target = log_fh if log_fh is not None else subprocess.DEVNULL
    # Strip ANTHROPIC_API_KEY from subprocess env so claude routes through
    # the operator's Max plan subscription instead of the depleted API tier.
    # Phase 1 of stabilization: same fix as weekly_lessons_synthesis.py.
    sub_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY")
    }
    try:
        proc = subprocess.Popen(  # noqa: S603 — operator-controlled cmd
            cmd,
            stdin=subprocess.PIPE,
            stdout=stdout_target,
            stderr=stderr_target,
            start_new_session=True,
            env=sub_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("failed to spawn fixer: %s", exc)
        return None
    if proc.stdin is not None:
        try:
            proc.stdin.write(manifest.prompt.encode("utf-8"))
            proc.stdin.close()
        except (OSError, BrokenPipeError):
            pass
    return proc


def dispatch(
    *,
    run_id: int,
    workflow: str,
    commit_sha: str,
    head_branch: str,
    repo: str,
    dispatch_dir: Path = DEFAULT_DISPATCH_DIR,
    fixer_cmd: str = DEFAULT_FIXER_CMD,
    dry_run: bool = False,
) -> dict[str, Any]:
    """End-to-end: fetch logs, dedup, build manifest, spawn fixer."""
    if os.environ.get("SIBYL_CI_DISPATCH_DISABLED"):
        return {"dispatched": False, "reason": "SIBYL_CI_DISPATCH_DISABLED"}

    key = dedup_key(commit_sha, run_id)
    if already_dispatched(dispatch_dir, key):
        return {"dispatched": False, "reason": "already_dispatched", "dedup_key": key}
    # COR-6: don't fire a second fixer when the OTHER gating workflow (CI vs
    # Test) already dispatched for this same commit under a different run_id.
    if already_dispatched_for_sha(dispatch_dir, commit_sha):
        return {"dispatched": False, "reason": "already_dispatched_for_sha", "dedup_key": key}

    log_text = fetch_failing_log(run_id, repo=repo)
    failed_jobs = fetch_failed_jobs(run_id, repo=repo)
    manifest = build_manifest(
        run_id=run_id,
        workflow=workflow,
        commit_sha=commit_sha,
        head_branch=head_branch,
        repo=repo,
        log_text=log_text,
        failed_jobs=failed_jobs,
    )

    if dry_run:
        return {
            "dispatched": False,
            "reason": "dry_run",
            "dedup_key": key,
            "manifest": manifest.to_dict(),
        }

    manifest_file = write_manifest(dispatch_dir, manifest)
    log_file = dispatch_dir / f"{key}.fixer.log"
    proc = spawn_fixer(manifest, fixer_cmd=fixer_cmd, log_path=log_file)
    return {
        "dispatched": proc is not None,
        "dedup_key": key,
        "manifest_path": str(manifest_file),
        "fixer_log_path": str(log_file),
        "fixer_pid": proc.pid if proc is not None else None,
    }


# ─── CLI ────────────────────────────────────────────────────────────────


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dispatch a CI-fail patch session.")
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--workflow", required=True, help="Workflow name (e.g. CI, Test).")
    parser.add_argument("--commit-sha", required=True)
    parser.add_argument("--head-branch", required=True)
    parser.add_argument(
        "--repo",
        required=True,
        help="GitHub `owner/name` — passed to gh as -R.",
    )
    parser.add_argument(
        "--dispatch-dir",
        type=Path,
        default=DEFAULT_DISPATCH_DIR,
    )
    parser.add_argument(
        "--fixer-cmd",
        default=os.environ.get("SIBYL_CI_FIXER_CMD", DEFAULT_FIXER_CMD),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=bool(os.environ.get("SIBYL_CI_DISPATCH_DRY_RUN")),
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    result = dispatch(
        run_id=args.run_id,
        workflow=args.workflow,
        commit_sha=args.commit_sha,
        head_branch=args.head_branch,
        repo=args.repo,
        dispatch_dir=args.dispatch_dir,
        fixer_cmd=args.fixer_cmd,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, indent=2))
    return (
        0
        if result.get("dispatched")
        or result.get("reason")
        in {
            "already_dispatched",
            "dry_run",
            "SIBYL_CI_DISPATCH_DISABLED",
        }
        else 2
    )


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_cli())
