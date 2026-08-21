"""A7 collection machinery — three streams, block worlds, donor tokens.

The A7 twin of the A6 :mod:`collector` surface (which stays byte-untouched
for its sealed lineage). Amendment §2.6 (IN FORCE, 2026-08-21):

- THREE calibration streams: ``f`` (frozen-arm condition, sentinel token
  field — the bar reference), ``a_own`` (own TRUE tokens — the
  coherent-feedback null), ``a_null`` (own attempt stems with
  DONOR-PERMUTED tokens attached positionally — the incoherent-token
  canary).
- Worlds redraw per BLOCK (20 slots), shared across all three streams at
  the same (round, unit, block) index; the resampling atomic unit stays
  the trajectory.
- The donor machinery permutes the donor's per-attempt OWN-outcome TOKEN
  sequence within block cells (A6's derangement σ(i)=(i+1)%n and
  sequential reveal carried verbatim); overflow beyond donor supply
  renders ``ineligible`` and is counted for the §2.7 band.
"""

from __future__ import annotations

import hashlib

from sibyl.research.rsi_experiment.a7_constants import TOKEN_RENDERINGS
from sibyl.research.rsi_experiment.canary import InstrumentRefusal
from sibyl.research.rsi_experiment.corpus import CORPUS_SCHEMA_VERSION

#: the A7 row schema — supersedes the A6 version for the fresh lineage
A7_CORPUS_SCHEMA_VERSION = CORPUS_SCHEMA_VERSION + 1

#: collection order of the three streams (schedule below interleaves them)
A7_STREAMS = ("f", "a_own", "a_null")

#: rendered code → token key (the donor rows persist RENDERED codes)
_CODE_TO_KEY = {v: k for k, v in TOKEN_RENDERINGS.items()}


def collection_schedule_a7(n_units: int) -> list[tuple[str, int]]:
    """The frozen A7 lagged-alternation order. ``a_own`` needs no donor,
    so each ``a_own_j`` follows its ``f_j`` sibling immediately; ``a_null``
    keeps the A6 2-unit lag (a_null_i needs its donor f_{(i+1)%n}
    complete — satisfied exactly as in A6)."""
    if n_units < 2:
        raise ValueError("schedule needs at least 2 units per stream")
    sched: list[tuple[str, int]] = [
        ("f", 0),
        ("a_own", 0),
        ("f", 1),
        ("a_own", 1),
        ("a_null", 0),
    ]
    for j in range(2, n_units):
        sched.append(("f", j))
        sched.append(("a_own", j))
        sched.append(("a_null", j - 1))
    sched.append(("a_null", n_units - 1))
    return sched


def donor_token_keys(rows: list) -> list[str]:
    """The donor trajectory's per-attempt OWN-outcome token KEYS, slot
    order — recovered from the persisted rendered codes. FAIL CLOSED on
    any row without a recognizable token: a schema-valid corruption must
    never fabricate feedback (A6 `_fed_class` discipline carried)."""
    keys: list[str] = []
    for r in rows:
        code = r.get("fed_token") if isinstance(r, dict) else getattr(r, "fed_token", None)
        status = r.get("status") if isinstance(r, dict) else getattr(r, "status", None)
        if code not in _CODE_TO_KEY:
            raise InstrumentRefusal(
                f"donor row (status={status!r}) carries unrecognized fed_token "
                f"{code!r} — refusing to fabricate feedback"
            )
        keys.append(_CODE_TO_KEY[code])
    return keys


def anull_token_lists(
    donor_keys: list[str],
    permutations: list[list[int]],
    *,
    h_blocks: int,
    slots_per_block: int,
    own_attempt_counts: list[int],
) -> tuple[list[list[str]], int]:
    """Per-slot TOKEN-KEY lists for one a_null trajectory.

    The donor's token keys are permuted WITHIN each block cell and revealed
    sequentially exactly as A6's class reveal (slot t of block b sees the
    fully-revealed permuted prior blocks plus the first t entries of block
    b). The a_null trajectory attaches these tokens POSITIONALLY to its
    OWN attempts: ``own_attempt_counts[slot_no]`` = how many attempt
    records the trajectory has accumulated entering that slot; attempts
    beyond the revealed donor supply render ``ineligible`` (overflow,
    counted for the §2.7 band ≤ 0.10)."""
    if len(donor_keys) < h_blocks * slots_per_block:
        # a short donor sequence is legal input here (the caller may pass a
        # truncated view); reveal what exists, overflow covers the rest
        donor_keys = list(donor_keys) + ["ineligible"] * (
            h_blocks * slots_per_block - len(donor_keys)
        )
    permuted: list[list[str]] = []
    for b in range(h_blocks):
        cell = donor_keys[b * slots_per_block : (b + 1) * slots_per_block]
        perm = permutations[b]
        if sorted(perm) != list(range(slots_per_block)):
            raise ValueError(f"block {b}: not a permutation of the cell")
        permuted.append([cell[j] for j in perm])
    lists: list[list[str]] = []
    overflow = 0
    slot_no = -1
    for b in range(h_blocks):
        prior = [c for pb in permuted[:b] for c in pb]
        for t in range(slots_per_block):
            slot_no += 1
            revealed = prior + permuted[b][:t]
            need = own_attempt_counts[slot_no]
            if need <= len(revealed):
                lists.append(revealed[:need])
            else:
                pad = need - len(revealed)
                overflow += pad
                lists.append(revealed + ["ineligible"] * pad)
    return lists, overflow


def world_seed_a7(master: int, *, rnd: int, cidx: int, block: int) -> int:
    """Per-BLOCK world seed, deliberately STREAM-FREE: all three streams
    at the same (round, unit, block) share one world (§2.6)."""
    digest = hashlib.blake2b(
        f"a7-world:{master}:{rnd}:{cidx}:{block}".encode(), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big")


def world_block_id(*, rnd: int, cidx: int, block: int) -> str:
    return f"r{rnd}-u{cidx}-b{block}"
