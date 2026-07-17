#!/usr/bin/env python3
"""One-off: purge foreign contract ids from a paper book's settled-set sidecar.

Issue #1268 item 2. The per-book ``data/paper_<domain>_state_settled_contracts.json``
sidecar accumulated ids belonging to OTHER domains (e.g. ``KXCPI``/``KXGDP``/
``KXHIGH*`` in the crypto book — 110 as of 2026-07-17) because
``LiveTrader._settled_ids_from_canonical`` seeds from the SHARED settlements log.
Functionally harmless (a foreign id never matches the book's universe filter) but
it is the cross-domain-contamination class of ``.claude/rules/positions-ledger.md``.

The in-process fix (``_settled_id_is_confidently_foreign`` guard) stops NEW
contamination; this cleans the EXISTING file. Prefix-based and explicit (no
registry import) so a one-off prod-data edit is transparent and auditable.

Dry-run by default (reports what WOULD change); ``--apply`` writes.

    # crypto (native = KXBTC / KXETH):
    python scripts/purge_foreign_settled_ids.py \
        --sidecar data/paper_crypto_state_settled_contracts.json \
        --native-prefix KXBTC --native-prefix KXETH            # dry-run
    #   ...then re-run with --apply

    # audit every book's sidecar for the mirror-image leak (report only):
    python scripts/purge_foreign_settled_ids.py --audit-all
"""

from __future__ import annotations

import argparse
import glob
import json
import sys
from pathlib import Path


def _load(path: Path) -> list[str]:
    """Read the ``{"settled": [...]}`` sidecar → the id list (empty on any problem)."""
    try:
        data = json.loads(path.read_text())
    except Exception as e:  # noqa: BLE001 — a one-off tool reports and moves on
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


def _purge_one(path: Path, native_prefixes: tuple[str, ...], apply: bool) -> int:
    ids = _load(path)
    if not ids:
        print(f"{path}: empty / unreadable — nothing to do")
        return 0
    native, foreign = _partition(ids, native_prefixes)
    print(
        f"{path}: {len(ids)} ids → keep {len(native)} native ({', '.join(native_prefixes)}), "
        f"drop {len(foreign)} foreign"
    )
    if foreign:
        sample = ", ".join(sorted(foreign)[:8])
        print(f"  foreign sample: {sample}{' …' if len(foreign) > 8 else ''}")
    if apply and foreign:
        # Preserve sorted order to match _save_settled_ids' write shape.
        path.write_text(json.dumps({"settled": sorted(native)}))
        print(f"  ✓ wrote {len(native)} native ids back to {path}")
    elif foreign:
        print("  (dry-run — re-run with --apply to write)")
    return len(foreign)


def _audit_all(data_dir: Path) -> None:
    """Report every book's sidecar: infer native prefix from the filename's domain
    token and count ids that don't match ANY known family prefix (best-effort)."""
    # A book's native family, keyed by the domain token in its checkpoint stem.
    families = {
        "crypto": ("KXBTC", "KXETH"),
        "economics": ("KXCPI", "KXGDP", "KXPAYROLLS", "KXFED", "KXU3", "KXPCE", "KXNFP"),
        "weather": ("KXHIGH", "KXLOW", "KXRAIN", "KXSNOW", "KXTEMP"),
        "mlb": ("KXMLBGAME",),
        "nhl": ("KXNHLGAME",),
        "nfl": ("KXNFLGAME",),
    }
    for f in sorted(glob.glob(str(data_dir / "paper_*_state_settled_contracts.json"))):
        p = Path(f)
        # stem: paper_<domain>_state_settled_contracts  → domain token
        token = p.name.removeprefix("paper_").split("_state", 1)[0]
        prefixes = families.get(token)
        ids = _load(p)
        if prefixes is None:
            print(f"{p.name}: {len(ids)} ids — no known native family for '{token}' (skip audit)")
            continue
        _, foreign = _partition(ids, prefixes)
        flag = "  ⚠ FOREIGN CONTAMINATION" if foreign else ""
        print(f"{p.name}: {len(ids)} ids, {len(foreign)} foreign{flag}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sidecar", help="path to a *_settled_contracts.json sidecar")
    ap.add_argument(
        "--native-prefix",
        action="append",
        default=[],
        help="a native contract-id prefix for this book (repeatable, e.g. KXBTC)",
    )
    ap.add_argument("--apply", action="store_true", help="write the purge (default: dry-run)")
    ap.add_argument(
        "--audit-all",
        action="store_true",
        help="report foreign contamination across all data/paper_*_settled_contracts.json",
    )
    ap.add_argument("--data-dir", default="data", help="data dir for --audit-all (default: data)")
    args = ap.parse_args()

    if args.audit_all:
        _audit_all(Path(args.data_dir))
        return 0
    if not args.sidecar or not args.native_prefix:
        ap.error("--sidecar and at least one --native-prefix are required (or use --audit-all)")
    n_foreign = _purge_one(Path(args.sidecar), tuple(args.native_prefix), args.apply)
    return 0 if (args.apply or n_foreign == 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
