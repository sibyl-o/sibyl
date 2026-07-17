#!/usr/bin/env python3
"""Audit paper-book settled-set sidecars for cross-domain contamination (#1268 item 2).

REPORT-ONLY. The per-book ``data/paper_<domain>_state_settled_contracts.json``
sidecar accumulated ids belonging to OTHER domains (e.g. ``KXCPI``/``KXGDP``/
``KXHIGH*`` in the crypto book — 110 as of 2026-07-17) because
``LiveTrader._settled_ids_from_canonical`` seeds each book's settled-set from the
SHARED settlements log. Functionally harmless (a foreign id never matches the
book's universe filter) but it is the cross-domain-contamination class of
``.claude/rules/positions-ledger.md``.

There is NO write/purge mode, by design. The contamination is HARMLESS (a
foreign id is never re-scanned/re-traded by the book), and an actual purge is
not worth the risk on the load-bearing settled set (panel 5/6, 2026-07-17):
- The in-process fail-open guard (``LiveTrader._settled_id_is_confidently_foreign``)
  is INERT on the real single-domain paper daemons — each book's registry only
  handles its OWN domain, so it can't NAME a foreign id's domain to drop it.
- A prefix-based purge here would risk dropping a genuinely-native id (→
  double-book) on a stale prefix list.
So this tool only REPORTS (visibility); the harmless contamination is left as-is.

    python scripts/audit_settled_id_contamination.py            # audit data/
    python scripts/audit_settled_id_contamination.py --data-dir /some/dir
"""

from __future__ import annotations

import argparse
import glob
import json
import sys
from pathlib import Path

# A book's native contract-id family, keyed by the domain token in its checkpoint
# stem. Prefixes are a REPORTING heuristic only (a stale prefix miscounts but
# cannot delete data — the registry guard is the authoritative filter).
_FAMILIES: dict[str, tuple[str, ...]] = {
    "crypto": ("KXBTC", "KXETH"),
    "economics": ("KXCPI", "KXGDP", "KXPAYROLLS", "KXFED", "KXU3", "KXPCE", "KXNFP"),
    "weather": ("KXHIGH", "KXLOW", "KXRAIN", "KXSNOW", "KXTEMP"),
    "mlb": ("KXMLBGAME",),
    "nhl": ("KXNHLGAME",),
    "nfl": ("KXNFLGAME",),
}


def _load(path: Path) -> list[str]:
    """Read the ``{"settled": [...]}`` sidecar → the id list (empty on any problem)."""
    try:
        data = json.loads(path.read_text())
    except Exception as e:  # noqa: BLE001 — an audit tool reports and moves on
        print(f"  ! cannot read {path}: {e}", file=sys.stderr)
        return []
    ids = data.get("settled") if isinstance(data, dict) else data
    return [str(i) for i in ids] if isinstance(ids, list) else []


def _partition(ids: list[str], native_prefixes: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """(native, foreign) split. An id is native iff it starts with a native prefix."""
    native, foreign = [], []
    for i in ids:
        (native if any(i.startswith(p) for p in native_prefixes) else foreign).append(i)
    return native, foreign


def audit_all(data_dir: Path) -> int:
    """Report every book's sidecar; return the total foreign-id count across books."""
    total_foreign = 0
    for f in sorted(glob.glob(str(data_dir / "paper_*_state_settled_contracts.json"))):
        p = Path(f)
        # stem: paper_<domain>_state_settled_contracts  → domain token
        token = p.name.removeprefix("paper_").split("_state", 1)[0]
        prefixes = _FAMILIES.get(token)
        ids = _load(p)
        if prefixes is None:
            print(f"{p.name}: {len(ids)} ids — no known native family for '{token}' (skip)")
            continue
        _, foreign = _partition(ids, prefixes)
        total_foreign += len(foreign)
        flag = "  ⚠ FOREIGN CONTAMINATION (harmless — left as-is; see #1268)" if foreign else ""
        print(f"{p.name}: {len(ids)} ids, {len(foreign)} foreign{flag}")
        if foreign:
            print(f"    sample: {', '.join(sorted(foreign)[:8])}{' …' if len(foreign) > 8 else ''}")
    return total_foreign


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", default="data", help="data dir to audit (default: data)")
    args = ap.parse_args()
    audit_all(Path(args.data_dir))
    return 0  # report-only; a clean exit regardless of contamination found


if __name__ == "__main__":
    raise SystemExit(main())
