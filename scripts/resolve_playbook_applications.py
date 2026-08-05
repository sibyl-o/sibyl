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
  (investigation-only): stays ``pending`` unless the same signature RECURRED
  at least ``MIN_RECURRENCE_GAP_DAYS`` after the application → ``failed``
  (the playbook was consulted and the trip class did not stop).
* packet has ``pr_url`` (stamped by the investigator's writeback):
    - PR merged and ``QUIET_DAYS`` have elapsed with NO same-signature packet
      newer than the merge → ``succeeded``.
    - PR merged but a same-signature packet appeared after the merge →
      ``failed``.
    - PR closed unmerged → ``failed``.
    - PR still open / quiet window not yet over → ``pending``.

Known blind spot (documented, accepted): recurrences swallowed by the
investigator's 24h artifact dedup window leave no packet. QUIET_DAYS (7) is
much larger than that window, so a persistent recurrence re-artifacts inside
the quiet period; only a single recurrence inside 24h post-merge followed by
permanent silence is miscredited — and that trip class did effectively stop.

Runs daily via ``sibyl-playbook-resolver.timer``; writes a summary sidecar
(``data/research/playbook_resolver_last.json``) the improvement-loop release
clock reads. Ends with ``recompute_scores(auto_deprecate=True)`` — which stays
quarantined behind SIBYL_PLAYBOOK_AUTODEPRECATE + its storewide fail-safe.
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
MIN_RECURRENCE_GAP_DAYS = 1


@dataclass(frozen=True)
class Resolution:
    playbook_id: int
    ref: str
    status: str  # succeeded | failed
    reason: str


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def scan_artifacts(artifact_dir: Path) -> dict[int, dict[str, Any]]:
    """trip_id -> {signature, created_at, pr_url, pr_opened_at} from packets.

    Unreadable packets are skipped (their applications simply stay pending —
    the conservative direction). ``created_at`` falls back to file mtime.
    """
    out: dict[int, dict[str, Any]] = {}
    for p in sorted(artifact_dir.glob("*.json")):
        if not p.stem.isdigit():
            continue
        try:
            packet = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        created = _parse_dt(packet.get("created_at"))
        if created is None:
            try:
                created = datetime.fromtimestamp(p.stat().st_mtime, tz=UTC)
            except OSError:
                continue
        out[int(p.stem)] = {
            "signature": str(packet.get("signature") or ""),
            "created_at": created,
            "pr_url": packet.get("pr_url"),
            "pr_opened_at": _parse_dt(packet.get("pr_opened_at")),
        }
    return out


def resolve_applications(
    pending: list[tuple[int, str, str]],
    artifacts: dict[int, dict[str, Any]],
    pr_states: dict[str, dict[str, Any]],
    now: datetime,
    *,
    quiet_days: int = QUIET_DAYS,
) -> list[Resolution]:
    """Pure decision core: which pendings resolve, and to what. Never raises."""
    # signature -> sorted packet timestamps (the recurrence evidence base).
    by_signature: dict[str, list[datetime]] = {}
    for art in artifacts.values():
        sig = art.get("signature") or ""
        if sig:
            by_signature.setdefault(sig, []).append(art["created_at"])
    for stamps in by_signature.values():
        stamps.sort()

    def recurred_after(signature: str, after: datetime) -> bool:
        return any(t > after for t in by_signature.get(signature, []))

    out: list[Resolution] = []
    for pid, ref, _at in pending:
        if not ref.startswith("trip:"):
            continue
        try:
            trip_id = int(ref.split(":", 1)[1])
        except ValueError:
            continue
        art = artifacts.get(trip_id)
        if art is None:
            continue  # nothing knowable — stays pending
        signature = art.get("signature") or ""
        pr_url = art.get("pr_url")
        if not pr_url:
            # Investigation-only: fail ONLY on recurrence with a real gap
            # (same-day echoes are the dedup window's business, not evidence).
            gate = art["created_at"] + timedelta(days=MIN_RECURRENCE_GAP_DAYS)
            if signature and recurred_after(signature, gate):
                out.append(
                    Resolution(pid, ref, "failed", "trip class recurred; no fix PR was produced")
                )
            continue
        pr = pr_states.get(pr_url)
        if pr is None:
            continue  # gh lookup failed — stays pending, never guessed
        state = str(pr.get("state") or "").upper()
        merged_at = _parse_dt(pr.get("merged_at"))
        if state == "MERGED" and merged_at is not None:
            if signature and recurred_after(signature, merged_at):
                out.append(
                    Resolution(pid, ref, "failed", f"recurred after merge of {pr_url}")
                )
            elif now >= merged_at + timedelta(days=quiet_days):
                out.append(
                    Resolution(
                        pid, ref, "succeeded", f"{pr_url} merged; {quiet_days}d quiet"
                    )
                )
            # else: quiet window still running — pending
        elif state == "CLOSED":
            out.append(Resolution(pid, ref, "failed", f"{pr_url} closed unmerged"))
        # OPEN / unknown: pending
    return out


def fetch_pr_states(
    urls: set[str], runner=subprocess.run
) -> dict[str, dict[str, Any]]:
    """gh-backed PR state lookup; a failed lookup omits the URL (stays pending)."""
    out: dict[str, dict[str, Any]] = {}
    for url in sorted(urls):
        try:
            proc = runner(
                ["gh", "pr", "view", url, "--json", "state,mergedAt"],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception:  # noqa: BLE001 — one bad URL must not kill the sweep
            logger.warning("gh pr view failed for %s", url, exc_info=True)
            continue
        if proc.returncode != 0:
            logger.warning("gh pr view %s: rc=%d %s", url, proc.returncode, proc.stderr[:200])
            continue
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            continue
        out[url] = {"state": data.get("state"), "merged_at": data.get("mergedAt")}
    return out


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
    artifacts = scan_artifacts(Path(args.artifact_dir))
    urls = {
        str(artifacts[int(r.split(":", 1)[1])]["pr_url"])
        for _pid, r, _at in pending
        if r.startswith("trip:")
        and r.split(":", 1)[1].isdigit()
        and int(r.split(":", 1)[1]) in artifacts
        and artifacts[int(r.split(":", 1)[1])].get("pr_url")
    }
    pr_states = fetch_pr_states(urls)
    now = datetime.now(UTC)
    resolutions = resolve_applications(pending, artifacts, pr_states, now)

    succeeded = failed = 0
    for r in resolutions:
        if args.dry_run:
            logger.info("DRY-RUN would resolve %s %s -> %s (%s)", r.playbook_id, r.ref, r.status, r.reason)
            continue
        try:
            store.record_application(r.playbook_id, r.ref, r.status)
            succeeded += r.status == "succeeded"
            failed += r.status == "failed"
            logger.info("resolved %s %s -> %s (%s)", r.playbook_id, r.ref, r.status, r.reason)
        except Exception:  # noqa: BLE001 — one row must not kill the sweep
            logger.warning("record_application failed for %s %s", r.playbook_id, r.ref, exc_info=True)
    if not args.dry_run:
        store.recompute_scores(auto_deprecate=True)  # still env-quarantined
    summary = {
        "generated_at": now.isoformat(),
        "pending_seen": len(pending),
        "artifacts_seen": len(artifacts),
        "prs_looked_up": len(pr_states),
        "resolved_succeeded": succeeded,
        "resolved_failed": failed,
        "dry_run": bool(args.dry_run),
    }
    if not args.dry_run:
        write_sidecar(Path(args.sidecar), summary)
    logger.info("playbook resolver: %s", summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
