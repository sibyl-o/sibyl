"""Verdict Shepherd — shared types, job/adjudication ledgers, eligibility.

See ``docs/superpowers/specs/2026-08-31-verdict-shepherd-design.md`` (v2, F6)
§3.1/§3.5 for the full design; this module is the keystone later tasks build
on: identity, campaign mapping, the two append-only ledgers the shepherd owns,
and the eligibility predicate.

**`ShepherdStore(store_dir)` deliberately differs in shape from
`VerdictStore(verdicts_path, acks_path)`.** ``VerdictStore`` takes two explicit
file paths because it is handed to callers that may not share the collector's
directory layout. ``ShepherdStore`` instead takes the store *directory* the
collector already writes into — its own two logs (filenames pinned below) live
alongside ``verdicts.log``/``acks.log`` inside it — so a caller only has to
know one path, never the collector's internal filenames, and can never
construct a ``ShepherdStore`` that accidentally points at a different tree
than the collector it is shepherding.

**Store discipline (spec §3.1 MUST, verified by test in
`test_shepherd_store.py`): this module NEVER opens, reads, or writes
`verdicts.log` or `acks.log`.** Those two files are the collector's own
outbox; the shepherd is a second, independent reader of `VerdictStore` output,
never a writer into it. In particular `eligible()` below never consults
`acks.log` — the A7 pilot verdict was, in its true live state, already
acked-and-unadjudicated, and a shepherd gated on `VerdictStore.pending()`
(unacked ∧ actionable) would never have fired on it.

**PILOT_IDENTITIES provenance (read-only ssh, gmk, 2026-08-31, the gmk
checkout's `data/verdict_ledger/verdicts.log`, 162 rows).** The task
brief's assumed sealed layout — ``run="rsi_run4"`` with an "a7"/"a8"-bearing
``attempt`` — does NOT match what is actually on disk, so `campaign_of` below
is written against the REAL observed strings, not the assumption:

* **A7** sealed under ``run="rsi_run4_a7"``, ``attempt="-"`` — TWO TERMINAL
  rows share that lineage (``kind="derivation_report"``, headline
  ``"derivation TERMINAL — terminal_non_powerable"``; and ``kind="outcome"``,
  headline carrying the same seal). ``PILOT_IDENTITIES["a7"]`` pins the
  ``derivation_report`` row — the one whose headline names the finding the
  campaign is keyed on everywhere else (MEMORY.md, the spec's §2 evidence,
  `docs/preregistration`).
* **A8 has NO row in the ledger at all** — zero ``VOID`` outcomes anywhere in
  the 162 rows, zero rows whose ``run``/``attempt`` mentions "a8". This is
  consistent with A8's VOID determination living in
  ``docs/preregistration/2026-08-30-a8-path-forward.md`` (a document, not a
  ``data/research/`` artifact any collector adapter watches) rather than
  having been collected. ``PILOT_IDENTITIES["a8"]`` is therefore the
  brief-sanctioned placeholder — four literal ``"UNVERIFIED"`` strings, never
  a guessed tuple — and this is reported as NEEDS_CONTEXT in the task report:
  a real A8 identity cannot be pinned until an A8 verdict artifact exists for
  the collector to ingest, or the campaign is seeded another way.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from sibyl.monitoring.verdict_ledger import Verdict
from sibyl.monitoring.verdict_scan import ack_key
from sibyl.monitoring.verdict_store import _append_line, _read_records

#: Real `Verdict.outcome` values only — closed, versioned. A new class
#: requires a spec bump (design doc §3.1), not a silent widening here.
ELIGIBLE_OUTCOMES = frozenset({"TERMINAL", "HALT", "VOID"})

#: Quoted verbatim from `verdict_scan.ack_key`: lineage PLUS content. Not
#: `(run, attempt, artifact, provenance_hash)` — those field names do not
#: exist on `Verdict`.
Identity = tuple[str, str, str, str]

#: Splits `run/attempt` into delimiter-bounded tokens for `campaign_of`.
#: Ruling 7 (Task 4 fix round 1): a BARE substring match on "a7"/"a8" also
#: matched `"rsi_run4_beta7"`/`"rsi_run4_delta8"` — neither is the RSI-A7/A8
#: campaign, they just happen to end in the same two characters. Anchoring to
#: a delimiter-bounded token (start/end of string, or `_`/`-`/`/` on both
#: sides) closes that: "a7" must be its OWN token, not a suffix of a longer
#: one.
_CAMPAIGN_TOKEN_SPLIT = re.compile(r"[_\-/]+")


def campaign_of(v: Verdict) -> str | None:
    """Map a verdict's lineage to its RSI campaign — ONE vocabulary.

    Matches case-insensitively against ``run`` and ``attempt`` for an
    "a7"/"a8" DELIMITED TOKEN — split on ``_``/``-``/``/`` boundaries, so
    ``"a7"`` must be its own token, never a bare substring — scoped to the
    ``rsi_run4`` family (``run`` must start with ``"rsi_run4"``). This is
    written against gmk's OBSERVED layout (module docstring above): the
    sealed A7 row carries the suffix on ``run`` itself (``"rsi_run4_a7"``),
    not on ``attempt`` — the brief's assumed layout was checked against the
    real ledger and corrected here, not carried through unverified.

    Two negative classes this guards against, both real risks once more RSI
    sub-experiments accumulate hyphen/underscore-joined codenames:
    ``"rsi_run4_beta7"`` and ``"rsi_run4_delta8"`` must map to ``None`` — a
    bare substring match on "a7"/"a8" would have wrongly classified both as
    RSI-A7/RSI-A8.

    `rsi_run4`'s OWN un-suffixed lineage (e.g. ``attempt="attempt2"``, the A6
    campaign) deliberately maps to ``None`` — A6 is not in the RSI-A7/RSI-A8
    vocabulary this loop's Milestone 1 pilots.
    """
    run_l = v.run.lower()
    if not run_l.startswith("rsi_run4"):
        return None
    haystack = f"{run_l}/{v.attempt.lower()}"
    tokens = set(_CAMPAIGN_TOKEN_SPLIT.split(haystack))
    if "a8" in tokens:
        return "RSI-A8"
    if "a7" in tokens:
        return "RSI-A7"
    return None


#: The two Milestone-1 pilot identities (design doc §5). Filled from the same
#: gmk read `campaign_of` is verified against; see the module docstring for
#: the full provenance, including why "a8" is an explicit placeholder rather
#: than a guessed tuple.
PILOT_IDENTITIES: dict[str, Identity] = {
    "a7": (
        "rsi_run4_a7",
        "-",
        "derivation_report",
        "3963bfcc03f94e51ba68f8c21d452bce1e72041eb12d23a4d06c6afb46a3d89a",
    ),
    "a8": ("UNVERIFIED", "UNVERIFIED", "UNVERIFIED", "UNVERIFIED"),
}


@dataclass(frozen=True)
class ShepherdJob:
    """One shepherd job row. Rows fold by `identity`: a later row for the
    same identity is the CURRENT state, never a delta — including how a job
    is closed (append a fresh row with `status="done"`/`"withdrawn"`, never
    edit or delete the prior one)."""

    identity: Identity
    campaign: str
    outcome: str
    pr_url: str
    created_at: float
    paged_at: float | None
    repaged_at: float | None
    status: str  # "open" | "done" | "withdrawn"


@dataclass(frozen=True)
class Adjudication:
    """One operator decision, written by the merged-PR poll (design §3.5)."""

    identity: Identity
    campaign: str
    decided_at: float
    #: "adopt" | "reject" | "park" | "withdrawn" | "parse_error" |
    #: "conflict_ignored" — the last two are NON-terminal (absent from
    #: `EXCLUDING_DECISIONS`), so neither closes an identity's loop.
    decision: str
    chosen_option: str | None
    pr_url: str
    merge_commit_sha: str
    operator_note: str


#: Decisions that close the loop for an identity — it must never be re-drafted.
#: `parse_error` is deliberately absent: a malformed decision block pages the
#: operator (§3.5) and a corrected memo must be able to re-enter eligibility,
#: so it can never be treated as a terminal decision. `CONFLICT_IGNORED` is
#: absent for the same reason — it records that a SECOND answer was dropped,
#: never a decision of its own.
EXCLUDING_DECISIONS = frozenset({"adopt", "reject", "park", "withdrawn"})

#: The non-terminal row a Ruling-14 conflict skip writes (panel F8, CN-3).
#: Before it existed, a conflict skip wrote NOTHING and deduped repeat polls
#: on `job.status != "open"` — which conflates "already paged for this
#: conflict" with "closed by some OTHER path", so a REAL merged operator
#: decision arriving on a job some other branch had already closed was
#: `continue`d with no row, no page and no trace. This row gives the skip a
#: durable `(identity, merge_commit_sha)` dedup key of its own, so the
#: `_already_recorded` check every other branch uses covers it too — and the
#: event now survives a Telegram send that failed.
CONFLICT_IGNORED = "conflict_ignored"


class PageCapExceeded(RuntimeError):
    """`append_page` refused a third confirmed page, or a duplicate `kind`,
    for one identity. The ≤2-pages-per-identity cap (design §3.1/§3.4) lives
    HERE — in the store — not only in the runner that calls it, so it holds
    even if a future caller forgets to check first."""


def _job_to_row(job: ShepherdJob) -> dict[str, Any]:
    return {
        "identity": list(job.identity),
        "campaign": job.campaign,
        "outcome": job.outcome,
        "pr_url": job.pr_url,
        "created_at": job.created_at,
        "paged_at": job.paged_at,
        "repaged_at": job.repaged_at,
        "status": job.status,
    }


def _row_to_job(row: dict[str, Any]) -> ShepherdJob:
    ident = row["identity"]
    return ShepherdJob(
        identity=(str(ident[0]), str(ident[1]), str(ident[2]), str(ident[3])),
        campaign=str(row["campaign"]),
        outcome=str(row["outcome"]),
        pr_url=str(row["pr_url"]),
        created_at=float(row["created_at"]),
        paged_at=None if row.get("paged_at") is None else float(row["paged_at"]),
        repaged_at=None if row.get("repaged_at") is None else float(row["repaged_at"]),
        status=str(row["status"]),
    )


def _adj_to_row(adj: Adjudication) -> dict[str, Any]:
    return {
        "identity": list(adj.identity),
        "campaign": adj.campaign,
        "decided_at": adj.decided_at,
        "decision": adj.decision,
        "chosen_option": adj.chosen_option,
        "pr_url": adj.pr_url,
        "merge_commit_sha": adj.merge_commit_sha,
        "operator_note": adj.operator_note,
    }


def _row_to_adj(row: dict[str, Any]) -> Adjudication:
    ident = row["identity"]
    return Adjudication(
        identity=(str(ident[0]), str(ident[1]), str(ident[2]), str(ident[3])),
        campaign=str(row["campaign"]),
        decided_at=float(row["decided_at"]),
        decision=str(row["decision"]),
        chosen_option=None if row.get("chosen_option") is None else str(row["chosen_option"]),
        pr_url=str(row["pr_url"]),
        merge_commit_sha=str(row["merge_commit_sha"]),
        operator_note=str(row.get("operator_note", "")),
    )


class ShepherdStore:
    """Append-only job + adjudication ledgers for the verdict shepherd.

    `store_dir` is the SAME directory `VerdictStore` writes
    `verdicts.log`/`acks.log` into — see the module docstring for why the
    constructor shape differs from `VerdictStore`'s two explicit paths, and
    for the store-discipline invariant this class must never violate: it
    never opens either of those two files.

    **Read strictness is the OPPOSITE of the collector's ack log, on
    purpose** (Ruling 8, Task 4 fix round 1): `jobs()`/`adjudications()` read
    with `strict=True`, so a COMMITTED-but-unreadable row raises
    `verdict_store.LedgerCorruption` instead of being silently dropped.
    `VerdictStore.read_acks()`'s drop-tolerance is safe there only because
    losing an ack merely causes a duplicate send — the safe direction. Losing
    a job row here is not safe: a silently dropped `"open"` row would let
    `eligible()` re-fire on an identity that already has a live PR, opening a
    duplicate one. A torn TAIL line (our own crash mid-append) is still
    tolerated either way — see `verdict_store._read_records`.

    **Single-writer by the tick's lock — this class is NOT concurrency
    control** (panel F8, K-9: six review legs read the guards below as a
    concurrency claim). Every write path runs inside
    `verdict_shepherd.tick`, which holds `store_dir/.shepherd.lock` (flock)
    for the WHOLE tick, and the CLI is the only caller. The read-then-append
    guards here — `append_page`'s `PageCapExceeded` and
    `append_adjudication`'s one-terminal-decision refusal — are therefore
    belts against a FORGETFUL CALLER (a future writer that skips the
    pre-check), not against a concurrent one: each is a plain
    read-check-then-append with a real TOCTOU window that only the flock
    closes. A second writer outside that lock would race them.
    """

    def __init__(self, store_dir: Path) -> None:
        self.store_dir = Path(store_dir)
        #: Filenames pinned verbatim by the plan (later tasks read them by
        #: name via `gh`/fixture assertions) — do not rename.
        self.jobs_path = self.store_dir / "shepherd_jobs.log"
        self.adjudications_path = self.store_dir / "adjudications.log"

    # ---- writes ---------------------------------------------------------

    def append_job(self, job: ShepherdJob) -> None:
        """Append one job snapshot. Also how a job is CLOSED: append a fresh
        row for the same identity with `status="done"` or `"withdrawn"` — the
        prior row is never edited or removed."""
        _append_line(self.jobs_path, _job_to_row(job))

    def append_page(
        self, identity: Identity, *, at: float, kind: Literal["initial", "repage"]
    ) -> None:
        """Record a CONFIRMED page for `identity` by appending an updated job
        snapshot with `paged_at`/`repaged_at` set. Refuses (raises
        `PageCapExceeded`) a third confirmed page, or a duplicate `kind`, for
        one identity — see `PageCapExceeded`.
        """
        current: ShepherdJob | None = None
        for j in self.jobs():
            if j.identity == identity:
                current = j
                break
        if current is None:
            raise ValueError(f"no job on record for identity {identity!r}; append_job first")

        sent = int(current.paged_at is not None) + int(current.repaged_at is not None)
        if sent >= 2:
            raise PageCapExceeded(
                f"{identity!r} already received its {sent} allotted pages (cap=2)"
            )
        if kind == "initial" and current.paged_at is not None:
            raise PageCapExceeded(f"{identity!r} already has a confirmed initial page")
        if kind == "repage" and current.repaged_at is not None:
            raise PageCapExceeded(f"{identity!r} already has a confirmed repage")

        self.append_job(
            ShepherdJob(
                identity=current.identity,
                campaign=current.campaign,
                outcome=current.outcome,
                pr_url=current.pr_url,
                created_at=current.created_at,
                paged_at=at if kind == "initial" else current.paged_at,
                repaged_at=at if kind == "repage" else current.repaged_at,
                status=current.status,
            )
        )

    def append_adjudication(self, row: Adjudication) -> None:
        """Append one operator decision. `(identity, merge_commit_sha)` is
        the dedup key — a duplicate poll of an already-recorded merge is a
        no-op, never a second row.

        **One terminal decision per identity (Ruling 14, task-9 fix round
        1).** If `row.decision` is itself terminal (`EXCLUDING_DECISIONS`)
        and this identity already carries a DIFFERENT terminal row (a
        different `merge_commit_sha` — the dedup check above already
        returned on a matching one), this raises `ValueError` rather than
        appending a second, conflicting terminal decision that fold-
        latest-wins would silently let win. `verdict_shepherd.poll_merged_
        adjudications` checks `adjudicated_identities()` itself before ever
        reaching this call, so in practice this path is unreachable from
        the shepherd's own poller — this is the belt for any OTHER writer,
        present or future, that calls `append_adjudication` directly.
        """
        key = (row.identity, row.merge_commit_sha)
        existing_rows = self.adjudications()
        for existing in existing_rows:
            if (existing.identity, existing.merge_commit_sha) == key:
                return
        if row.decision in EXCLUDING_DECISIONS and any(
            e.identity == row.identity and e.decision in EXCLUDING_DECISIONS for e in existing_rows
        ):
            raise ValueError(
                f"{row.identity!r} already has a terminal adjudication on record; "
                f"refusing a second one ({row.decision!r} via "
                f"{row.merge_commit_sha!r}) — one terminal decision per identity"
            )
        _append_line(self.adjudications_path, _adj_to_row(row))

    # ---- reads ------------------------------------------------------------

    def jobs(self) -> list[ShepherdJob]:
        """All current jobs, folded: a later row for an identity overrides
        every earlier one (this is how closure works — see `append_job`).
        Reads `strict=True` — see the class docstring's asymmetry note."""
        folded: dict[Identity, ShepherdJob] = {}
        for row in _read_records(self.jobs_path, strict=True):
            job = _row_to_job(row)
            folded[job.identity] = job
        return list(folded.values())

    def jobs_for_pr(self, pr_url: str) -> list[ShepherdJob]:
        return [j for j in self.jobs() if j.pr_url == pr_url]

    def adjudications(self, campaign: str | None = None) -> list[Adjudication]:
        """Reads `strict=True` — see the class docstring's asymmetry note."""
        rows = [_row_to_adj(r) for r in _read_records(self.adjudications_path, strict=True)]
        if campaign is not None:
            rows = [r for r in rows if r.campaign == campaign]
        return rows

    def adjudicated_identities(self) -> set[Identity]:
        """Identities whose loop is CLOSED — only decisions in
        `EXCLUDING_DECISIONS`. A `parse_error` row never closes an identity."""
        return {a.identity for a in self.adjudications() if a.decision in EXCLUDING_DECISIONS}

    def open_job_for(self, campaign: str, outcome: str) -> ShepherdJob | None:
        """The single OPEN job for a `(campaign, outcome)` pair, if any — the
        per-question coalescing key (design §3.1): a new eligible verdict of
        the same pair updates this job's PR rather than opening a second."""
        for j in self.jobs():
            if j.campaign == campaign and j.outcome == outcome and j.status == "open":
                return j
        return None


def eligible(
    verdicts: list[Verdict],
    *,
    store: ShepherdStore,
    allowlist: set[Identity] | None,
) -> list[Verdict]:
    """Verdicts the shepherd may act on (design §3.1, stated once here):

        actionable
        ∧ outcome ∈ ELIGIBLE_OUTCOMES
        ∧ campaign_of(v) is not None
        ∧ ack_key(v) ∉ adjudicated identities
        ∧ ack_key(v) ∉ open shepherd-job identities
        ∧ (ack_key(v) ∈ allowlist, if allowlist is given)

    NEVER consults `acks.log` — see the module docstring's store-discipline
    note. A `"done"`/`"withdrawn"` job does not block re-entry; only an
    `"open"` one does, because it already has a live PR for the same
    question.

    **At most ONE candidate per identity (panel F8, CN-16).** `verdicts.log`
    is append-only and CAN repeat a row — the collector's own `conflict` path
    re-appends one (see `verdict_shepherd._verdicts_with_stamps`). Two rows
    folding to one `ack_key` used to yield two candidates, and the tick
    processes candidates in order: the first drafts and appends the job, the
    second then FINDS that job via `open_job_for` and `refresh_pr`s it,
    posting "another verdict landed for this open question" about the very
    identity that just opened it, and inflating `eligible`/`refreshed`.
    First-wins, matching the ledger's first-wins posture everywhere else.
    """
    adjudicated = store.adjudicated_identities()
    open_identities = {j.identity for j in store.jobs() if j.status == "open"}

    seen: set[Identity] = set()
    out: list[Verdict] = []
    for v in verdicts:
        if not v.actionable:
            continue
        if v.outcome not in ELIGIBLE_OUTCOMES:
            continue
        if campaign_of(v) is None:
            continue
        ident = ack_key(v)
        if ident in adjudicated:
            continue
        if ident in open_identities:
            continue
        if allowlist is not None and ident not in allowlist:
            continue
        if ident in seen:
            continue
        seen.add(ident)
        out.append(v)
    return out
