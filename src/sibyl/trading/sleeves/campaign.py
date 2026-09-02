"""The FILED campaign record — what selectors key on, instead of file presence.

Wave 3b's §9 amendment #1 (2026-08-16) authorized the successor campaign's
CONSTRUCTION; amendment #2 (2026-09-02, `docs/preregistration/
2026-09-02-wave3b-registration-amendment-2.md`) REGISTERS it: membership,
control, evaluability floor, first-look rule. This module is the amendment's
code half. Anything that computes for the campaign — the successor control in
``scripts/write_options_sleeve_returns.py``, the weekly accrual health check,
a future look driver — reads THIS record, never "which files exist under the
returns directory": presence-selection was proved forgeable when a dormant
arm's mere series file could have enrolled it (#1871's producer rebuild found
9 of 11 arms scored without ever trading).

The record is FROZEN BY VALUE. ``amendment_sha256`` pins the filed document's
bytes, and ``tests/unit/trading/sleeves/test_campaign_record.py`` recomputes
it — so editing the filed amendment without re-pinning here (or vice versa) is
a red test, exactly like the §2.3 benchmark freeze mechanics. Changing ANY
field is a §9 event: a new dated amendment, then the new value, in one PR.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["CampaignRecord", "WAVE_3B"]


@dataclass(frozen=True)
class CampaignRecord:
    """One registered campaign, frozen by value (cite the amendment per field)."""

    family: str
    #: Declared effective date (amendment #2 §"Not in question"(a): effective on
    #: the implementing PR's merge date, forward-only — this is that date as
    #: declared; the amendment text governs if the merge slips).
    effective_date: str
    #: Arm names (producer/session identity). Membership grows ONLY by a further
    #: §9 entry filed before the new member's first post-registration observation.
    members: tuple[str, ...]
    #: Return-series stems under ``data/research/options_sleeve_returns/`` for
    #: the members, in the same order (the writer's ``sleeve_stem`` output).
    member_series: tuple[str, ...]
    #: The confirmatory comparator (amendment #2 §2.3, frozen by value there).
    benchmark_series: str
    #: The per-date-evaluable internal mean (amendment #1's construction) — a
    #: SECONDARY, comparative series only; it can rank members and can never
    #: measure value over an outside alternative (amendment #2 §2.1).
    internal_control_series: str
    #: §2.4: complete post-cutover paired windows required before ANY p-value.
    k_floor: int
    #: The filed amendment document, repo-relative, and the sha256 of its bytes.
    amendment_doc: str
    amendment_sha256: str


WAVE_3B = CampaignRecord(
    family="wave3b",
    effective_date="2026-09-02",
    members=("spy_put_credit_spread",),
    member_series=("ocaml_spy_put_credit_spread",),
    benchmark_series="benchmark_putwrite_v2",
    internal_control_series="control_1n_w3b",
    k_floor=6,
    amendment_doc="docs/preregistration/2026-09-02-wave3b-registration-amendment-2.md",
    # Pinned to the FILED document's bytes; recomputed by the drift test.
    amendment_sha256="1ef9c342d8c48de4081d94a2dc7305caa295fd86457442e85784167ae982a7eb",
)
