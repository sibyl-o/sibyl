#!/usr/bin/env python3
"""Resolve pending playbook applications against real outcomes.

The missing half of the procedural-memory loop (2026-08-05): the kill-switch
investigator records an application (``ref="trip:<id>"``, status=pending) for
every playbook it injects into a prompt, and nothing ever resolved them — so
``times_succeeded`` stayed 0 storewide and every ``success_score`` was a frozen
0.0 (playbook_store.py's own module docstring documents the disease; the
auto-deprecation fail-safe exists precisely because this resolver was missing).

Resolution rules (conservative — success is never credited without evidence):

* application's trip packet artifact missing, or present without ``pr_url``
  (investigation-only): stays ``pending`` unless the same (signature, domain)
  RECURRED at least ``MIN_RECURRENCE_GAP_DAYS`` after the packet → ``failed``
  (the playbook was consulted and the trip class did not stop).
* packet has ``pr_url`` (stamped by the investigator's writeback):
    - PR merged, packet has a NON-EMPTY signature, ``QUIET_DAYS`` elapsed with
      NO same-(signature, domain) packet newer than the merge → ``succeeded``.
      An EMPTY/missing signature can never succeed — non-recurrence would be
      unverifiable, and this resolver is the sole source of times_succeeded
      (panel review 2026-08-05).
    - PR merged but a same-(signature, domain) packet appeared after the
      merge → ``failed``.
    - PR closed unmerged → ``failed``.
    - PR still open / quiet window not yet over → ``pending``.
* if ANY packet in the artifact dir was unreadable this run, every
  ``succeeded`` resolution is SUPPRESSED for the run (a skipped packet may be
  the recurrence evidence that would have refuted it — an unknown recurrence
  must not convert into evidence of quiet; panel review 2026-08-05).

Known blind spots (documented, accepted):
* recurrences swallowed by the investigator's 24h artifact dedup window leave
  no packet. QUIET_DAYS (7) is much larger than that window, so a persistent
  recurrence re-artifacts inside the quiet period.
* success crediting depends on SIGNATURE STABILITY: if a recurrence artifacts
  under a different signature (signature-input drift, error-wording changes),
  merged+quiet credits success silently. The sidecar's resolved counts are
  surfaced in the improvement-loop release clock so an anomalous success rate
  is at least visible to a human.
* recurrence is keyed globally per (signature, domain), not per application —
  intentional (any recurrence of the class refutes every open application for
  it); do not "fix" this to per-trip.

Runs daily via ``sibyl-playbook-resolver.timer``; writes a summary sidecar
(``data/research/playbook_resolver_last.json``) whose ``status`` field the
improvement-loop release clock validates (a resolver that runs but cannot see
GitHub or write the store must not render a healthy clock). Ends with
``recompute_scores(auto_deprecate=True)`` — which stays quarantined behind
SIBYL_PLAYBOOK_AUTODEPRECATE + its storewide fail-safe.
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("playbook_resolver")

# Mirrors kill_switch_investigator._ARTIFACT_DIR (the packet writer).
DEFAULT_ARTIFACT_DIR = "data/kill_switch_investigations"
DEFAULT_SIDECAR = "data/research/playbook_resolver_last.json"
QUIET_DAYS = 7
# 1 day: same-day echoes are the investigator's 24h dedup window's business —
# they are re-notifications of one episode, not evidence the class recurred.
MIN_RECURRENCE_GAP_DAYS = 1
# Bounded gh fan-out per run: ~10 slow lookups could exhaust the unit's
# TimeoutStartSec before the sidecar write; unresolved URLs stay pending and
# get retried tomorrow (oldest-first via sorted()).
MAX_PR_LOOKUPS = 50


@dataclass(frozen=True)
class Resolution:
    playbook_id: int
    ref: str
    status: str  # succeeded | failed
    reason: str


@dataclass(frozen=True)
class ScanResult:
    artifacts: dict[int, dict[str, Any]]
    unreadable: int  # packets that exist but could not be parsed/statted


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def scan_artifacts(artifact_dir: Path) -> ScanResult:
    """(trip_id -> {signature, domain, created_at, pr_url}, unreadable count).

    Timestamp precedence: ``trip_created_at`` (what KSI actually writes) →
    ``created_at`` → ``generated_at`` → file mtime. The mtime fallback is
    last because ``_record_pr_url`` REWRITES the packet at PR-open time
    (panel review 2026-08-05). Unreadable packets are counted, not silently
    dropped — a skipped packet may be recurrence evidence, so the caller
    suppresses success crediting when any exist.
    """
    out: dict[int, dict[str, Any]] = {}
    unreadable = 0
    for p in sorted(artifact_dir.glob("*.json")):
        if not p.stem.isdigit():
            continue
        try:
            packet = json.loads(p.read_text())
        except (OSError, ValueError):
            logger.warning("unreadable packet %s — success crediting suppressed this run", p.name)
            unreadable += 1
            continue
        created = (
            _parse_dt(packet.get("trip_created_at"))
            or _parse_dt(packet.get("created_at"))
            or _parse_dt(packet.get("generated_at"))
        )
        if created is None:
            try:
                created = datetime.fromtimestamp(p.stat().st_mtime, tz=UTC)
            except OSError:
                unreadable += 1
                continue
        out[int(p.stem)] = {
            "signature": str(packet.get("signature") or ""),
            "domain": str(packet.get("domain") or ""),
            "created_at": created,
            "pr_url": packet.get("pr_url"),
        }
    return ScanResult(artifacts=out, unreadable=unreadable)


def resolve_applications(
    pending: list[tuple[int, str, str]],
    artifacts: dict[int, dict[str, Any]],
    pr_states: dict[str, dict[str, Any]],
    now: datetime,
    *,
    quiet_days: int = QUIET_DAYS,
) -> list[Resolution]:
    """Pure decision core: which pendings resolve, and to what. Never raises."""
    # (signature, domain) -> sorted packet timestamps (the recurrence base).
    # Domain is part of the key: a crypto drawdown must not fail an MLB
    # application that shares the normalized reason text (panel 2026-08-05).
    by_key: dict[tuple[str, str], list[datetime]] = {}
    for art in artifacts.values():
        sig = art.get("signature") or ""
        if sig:
            by_key.setdefault((sig, art.get("domain") or ""), []).append(art["created_at"])
    for stamps in by_key.values():
        stamps.sort()

    def recurred_after(signature: str, domain: str, after: datetime) -> bool:
        return any(t > after for t in by_key.get((signature, domain), []))

    skipped_refs = 0
    out: list[Resolution] = []
    for pid, ref, _at in pending:
        if not ref.startswith("trip:"):
            skipped_refs += 1
            continue
        try:
            trip_id = int(ref.split(":", 1)[1])
        except ValueError:
            skipped_refs += 1
            continue
        art = artifacts.get(trip_id)
        if art is None:
            continue  # nothing knowable — stays pending
        signature = art.get("signature") or ""
        domain = art.get("domain") or ""
        pr_url = art.get("pr_url")
        if not pr_url:
            # Investigation-only: fail ONLY on recurrence with a real gap
            # (same-day echoes are the dedup window's business, not evidence).
            gate = art["created_at"] + timedelta(days=MIN_RECURRENCE_GAP_DAYS)
            if signature and recurred_after(signature, domain, gate):
                out.append(
                    Resolution(pid, ref, "failed", "trip class recurred; no fix PR was produced")
                )
            continue
        pr = pr_states.get(pr_url)
        if pr is None:
            continue  # gh lookup failed/omitted — stays pending, never guessed
        state = str(pr.get("state") or "").upper()
        merged_at = _parse_dt(pr.get("merged_at"))
        if state == "MERGED" and merged_at is None:
            # gh reported merged but gave no timestamp: quiet window is
            # unmeasurable — stay pending, but say so (panel 2026-08-05:
            # perpetual silent pending is how the last disease started).
            logger.warning("PR %s reported MERGED but has no mergedAt; staying pending", pr_url)
            continue
        if state == "MERGED" and merged_at is not None:
            if signature and recurred_after(signature, domain, merged_at):
                out.append(Resolution(pid, ref, "failed", f"recurred after merge of {pr_url}"))
            elif not signature:
                # Success requires verifiable non-recurrence; an empty
                # signature can never provide it. Stays pending forever —
                # the conservative direction (never over-credits).
                logger.warning(
                    "trip %s has no signature; %s merged but success is unverifiable — pending",
                    trip_id,
                    pr_url,
                )
            elif now >= merged_at + timedelta(days=quiet_days):
                out.append(
                    Resolution(pid, ref, "succeeded", f"{pr_url} merged; {quiet_days}d quiet")
                )
            # else: quiet window still running — pending
        elif state == "CLOSED":
            out.append(Resolution(pid, ref, "failed", f"{pr_url} closed unmerged"))
        # OPEN / unknown: pending
    if skipped_refs:
        logger.warning(
            "%d pending application ref(s) are not trip:<id> — never resolvable by this "
            "resolver; inspect the playbooks table",
            skipped_refs,
        )
    return out


def fetch_pr_states(urls: set[str], runner=subprocess.run) -> tuple[dict[str, dict[str, Any]], int]:
    """(url -> state map, lookup_failures). A failed lookup omits the URL
    (its applications stay pending) AND counts toward run degradation — a
    total GitHub outage must not look like a successful resolver run."""
    out: dict[str, dict[str, Any]] = {}
    failures = 0
    todo = sorted(urls)
    if len(todo) > MAX_PR_LOOKUPS:
        logger.warning(
            "capping gh lookups at %d of %d (rest retried next run)", MAX_PR_LOOKUPS, len(todo)
        )
        todo = todo[:MAX_PR_LOOKUPS]
    for url in todo:
        if not url.startswith("https://github.com/"):
            # A corrupt artifact must not feed arbitrary argv to gh.
            logger.warning("skipping non-GitHub pr_url %r", url[:120])
            failures += 1
            continue
        try:
            proc = runner(
                ["gh", "pr", "view", url, "--json", "state,mergedAt"],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception:  # noqa: BLE001 — one bad URL must not kill the sweep
            logger.warning("gh pr view failed for %s", url, exc_info=True)
            failures += 1
            continue
        if proc.returncode != 0:
            logger.warning("gh pr view %s: rc=%d %s", url, proc.returncode, proc.stderr[:200])
            failures += 1
            continue
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            failures += 1
            continue
        out[url] = {"state": data.get("state"), "merged_at": data.get("mergedAt")}
    return out, failures


def write_sidecar(path: Path, summary: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(summary, indent=2, default=str))
    tmp.replace(path)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--artifact-dir", default=DEFAULT_ARTIFACT_DIR)
    ap.add_argument("--sidecar", default=DEFAULT_SIDECAR)
    ap.add_argument("--dry-run", action="store_true", help="decide but write nothing")
    args = ap.parse_args()

    from sibyl.learning.playbook_store import PlaybookStore

    store = PlaybookStore()
    pending = store.pending_applications()
    scan = scan_artifacts(Path(args.artifact_dir))
    artifacts = scan.artifacts
    urls = set()
    for _pid, ref, _at in pending:
        if not ref.startswith("trip:"):
            continue
        tail = ref.split(":", 1)[1]
        if not tail.isdigit():
            continue
        art = artifacts.get(int(tail))
        if art and art.get("pr_url"):
            urls.add(str(art["pr_url"]))
    pr_states, gh_failures = fetch_pr_states(urls)
    now = datetime.now(UTC)
    resolutions = resolve_applications(pending, artifacts, pr_states, now)

    suppressed = 0
    if scan.unreadable:
        # A skipped packet may be the recurrence evidence that refutes a
        # success — suppress every succeeded this run (failed still records:
        # its evidence is the PR state / an OBSERVED recurrence, not silence).
        kept = []
        for r in resolutions:
            if r.status == "succeeded":
                suppressed += 1
                logger.warning(
                    "suppressing succeeded for %s (%d unreadable packet(s) this run)",
                    r.ref,
                    scan.unreadable,
                )
            else:
                kept.append(r)
        resolutions = kept

    succeeded = failed = record_failures = 0
    for r in resolutions:
        if args.dry_run:
            logger.info(
                "DRY-RUN would resolve %s %s -> %s (%s)", r.playbook_id, r.ref, r.status, r.reason
            )
            continue
        try:
            store.record_application(r.playbook_id, r.ref, r.status)
            succeeded += r.status == "succeeded"
            failed += r.status == "failed"
            logger.info("resolved %s %s -> %s (%s)", r.playbook_id, r.ref, r.status, r.reason)
        except Exception:  # noqa: BLE001 — one row must not kill the sweep
            record_failures += 1
            logger.warning(
                "record_application failed for %s %s", r.playbook_id, r.ref, exc_info=True
            )
    recompute_error: str | None = None
    if not args.dry_run:
        try:
            store.recompute_scores(auto_deprecate=True)  # still env-quarantined
        except Exception as exc:  # noqa: BLE001 — sidecar must still be written
            recompute_error = str(exc)
            logger.warning("recompute_scores failed", exc_info=True)
    degraded = bool(gh_failures or record_failures or scan.unreadable or recompute_error)
    summary = {
        "generated_at": now.isoformat(),
        "status": "degraded" if degraded else "ok",
        "pending_seen": len(pending),
        "artifacts_seen": len(artifacts),
        "artifacts_unreadable": scan.unreadable,
        "prs_looked_up": len(pr_states),
        "gh_failures": gh_failures,
        "record_failures": record_failures,
        "resolved_succeeded": succeeded,
        "resolved_failed": failed,
        "suppressed_succeeded": suppressed,
        "recompute_error": recompute_error,
        "dry_run": bool(args.dry_run),
    }
    if not args.dry_run:
        write_sidecar(Path(args.sidecar), summary)
    logger.info("playbook resolver: %s", summary)
    # Degraded runs exit nonzero: the sidecar says so too, but systemd must
    # not log "Finished" on a run that could not see GitHub or write the
    # store (the silent-zero class this whole PR exists to end).
    return 1 if degraded else 0


if __name__ == "__main__":
    sys.exit(main())
