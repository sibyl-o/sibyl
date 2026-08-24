"""B-7: the collector tick.

One pass = scan the research tree, extract verdicts, ingest them, persist, then
deliver whatever is still owed. Designed to be driven by a systemd timer rather
than an event watch, because inotify misses everything that happens while the
collector is down and a verdict missed during a restart is precisely the loss
this component exists to prevent.

**Ordering is the correctness argument**, and everything else follows from it::

    append verdict -> fsync -> send -> on success: append ack -> fsync

The verdict is durable before any send is attempted, so a transport outage costs
a retry rather than a verdict. An ack cannot exist without its verdict, so a
"phantom notification" is unreachable.

The transport is injected. That keeps the tick testable without a network, and
makes a transport outage a first-class tested state instead of an incident.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Protocol

from sibyl.monitoring.verdict_ledger import Verdict, extract_verdict, ingest
from sibyl.monitoring.verdict_store import VerdictStore

logger = logging.getLogger(__name__)

#: Where verdict artifacts live, relative to the repo root.
RESEARCH_ROOT = "data/research"

#: Suffixes worth reading. Verdicts are JSON; corpora are not.
_ARTIFACT_SUFFIXES = frozenset({".json"})


class Transport(Protocol):
    """Delivers one verdict. Returns True only on a confirmed send."""

    def send(self, headline: str, body: str) -> bool: ...


def _body(v: Verdict) -> str:
    """The message body — carries the verdict, not just the fact of one.

    A bare "new verdict" ping would recreate the read-latency problem inside the
    new channel: the operator would still have to go and look.
    """
    lines = [
        f"{v.outcome}  ({v.run}/{v.attempt}, {v.kind})",
        v.headline,
        f"source: {v.source}",
    ]
    if v.provenance:
        keep = {
            k: v.provenance[k]
            for k in ("base_seed", "geometry_sha256", "attempt")
            if k in v.provenance
        }
        if keep:
            lines.append(f"provenance: {keep}")
    return "\n".join(lines)


class Collector:
    """Scans for research verdicts and delivers the actionable ones."""

    def __init__(self, *, root: Path, store_dir: Path, transport: Transport) -> None:
        self.root = Path(root)
        self.transport = transport
        self.store = VerdictStore(Path(store_dir) / "verdicts.log", Path(store_dir) / "acks.log")

    # ---- one pass -----------------------------------------------------

    def scan(self) -> list[Verdict]:
        """Extract a verdict from every recognised artifact under the root."""
        base = self.root / RESEARCH_ROOT
        if not base.exists():
            return []
        found: list[Verdict] = []
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in _ARTIFACT_SUFFIXES:
                continue
            try:
                text = path.read_text(errors="ignore")
            except OSError:
                continue
            rel = str(path.relative_to(self.root))
            v = extract_verdict(rel, text)
            if v is not None:
                found.append(v)
        return found

    def tick(self) -> int:
        """Run one pass. Returns the number of verdicts delivered.

        Persist first, deliver second. A verdict already in the ledger with the
        same content is a duplicate and is not re-appended; a changed one under
        the same lineage is a ``conflict`` and IS appended, because a revised
        verdict under identical provenance is research-critical.
        """
        known = self.store.read_verdicts()
        for v in self.scan():
            result = ingest(known, v)
            if result.action == "duplicate":
                continue
            if result.action == "conflict":
                logger.warning("verdict conflict: %s", result.message)
            self.store.append_verdict(v)
            known = result.rows
        return self._deliver()

    def _deliver(self) -> int:
        """Send everything still owed. Ack only on a confirmed send."""
        delivered = 0
        for v in self.store.pending():
            if not v.actionable:
                # Recorded, never paged — but ack it so it stops being "pending"
                # and cannot inflate oldest_pending_age into a false outage.
                self.store.append_ack(v)
                continue
            try:
                ok = self.transport.send(v.headline, _body(v))
            except Exception:  # noqa: BLE001 - a transport must never kill the tick
                logger.exception("verdict transport raised; will retry next tick")
                continue
            if ok:
                self.store.append_ack(v)
                delivered += 1
            else:
                logger.warning("verdict delivery failed, still pending: %s", v.headline)
        return delivered
