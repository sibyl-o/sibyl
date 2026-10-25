"""research_verdicts writer — the archive half of a compounding research loop.

Records what was CONCLUDED, when, under what conditions, and against what bar.
Distinct from the on-read verdict in :mod:`sibyl.autopilot.live_confirmation`,
which answers "what is true now" and is correct to recompute; this answers "what
was true then", which must never be recomputed.

Two invariants:

* **Identity is the fingerprint, not the name.** ``subject_id`` is free text
  minted at several writer sites; re-running a failed hypothesis under a new slug
  would otherwise detach it from its history and the archive would accumulate
  rows without accumulating knowledge.
* **Fail-soft.** This is an observability store. A ledger failure logs and
  returns ``None``; it must never be able to break a research cycle. An invalid
  ``outcome`` is the one exception — that is a programming error at the call
  site, not a runtime condition, and is raised.

Containment: this module is gate-isolated by DATABASE ROLE, not by its import
graph — the promotion-gate and DSR runtime roles hold no ``SELECT`` here. The
import-graph test is a tripwire for accidental coupling, not the boundary. See
``docs/superpowers/specs/2026-08-27-research-verdicts-design.md`` §6.1.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sibyl.research.regime_label import RegimeVerdict

logger = logging.getLogger(__name__)

VALID_OUTCOMES = frozenset({"PASS", "FAIL", "INSUFFICIENT", "ABANDONED"})

#: The one ``subject_kind`` the RSI hunt harness (:mod:`sibyl.research.hunt`) writes. Its
#: verdict rows reach :func:`recent_failures` only as ADR-032 §4's ONE value (outcome FAIL,
#: reason ``HUNT_NON_PASS``) plus its freeze graveyard rows; its ledger rows (charges,
#: seasons, retirements, refusals) are not failures and are excluded (ADR-032 §8).
HUNT_SUBJECT_KIND = "hunt_spec"
#: The hunt stages :func:`recent_failures` may return: the one-bit verdicts and the
#: TRAIN-only freeze graveyard (``UNDECIDABLE_AT_FREEZE``).
HUNT_VISIBLE_STAGES = ("validate", "forward", "freeze")

# ── forward P&L: stored, hidden from the generator (ADR-032 Amendment 2026-10-24) ──
#: The forward look's own accounting, written into a forward verdict row's
#: ``reason_detail`` when the look COMPLETED (PASS, FAIL or a shortfall): exact integer
#: cents (``gross - fee - slippage == net``), the trade / cluster / contract counts, the
#: mean net per contract as an exact ``Fraction`` string, and the v4 extract's sha256.
FORWARD_PNL_FIELDS = (
    "gross_cents", "fee_cents", "slippage_cents", "net_cents", "n_trades", "n_clusters",
    "n_contracts", "mean_net_per_contract", "extract_sha256",
)  # fmt: skip
#: True on a forward row whose look completed its computation, False on a crash (which
#: carries no :data:`FORWARD_PNL_FIELDS`). Hidden with them: it tells a crash from a FAIL.
PNL_COMPUTED = "pnl_computed"
#: The ONLY ``reason_detail`` keys a generator-facing reader may project from a hunt row
#: before its season clock has passed (dro 2026-10-24, "Store it, hide from generator").
#: Each is a property of the SPEC or of an operator record, the same whatever a look did:
#: ``generator_fingerprint`` (the packet's charged-idea list, hunt_charges.sql) and
#: ``window`` / ``holdout`` (the packet's window check, hunt_windows.sql). No P&L field,
#: and not :data:`PNL_COMPUTED`, is ever in it (pinned by test).
GENERATOR_REASON_DETAIL_FIELDS = ("generator_fingerprint", "window", "holdout")


def generator_reason_detail(detail: Mapping[str, Any], *, released: bool) -> dict[str, Any]:
    """``detail`` projected to what a generator-facing reader may pass on: the allowlist
    (:data:`GENERATOR_REASON_DETAIL_FIELDS`), plus the forward P&L fields and
    :data:`PNL_COMPUTED` only when ``released`` (``hunt.pnl_released`` of the row's season).
    Never ``detail`` whole."""
    keys: tuple[str, ...] = GENERATOR_REASON_DETAIL_FIELDS
    if released:
        keys = (*keys, *FORWARD_PNL_FIELDS, PNL_COMPUTED)
    return {k: detail[k] for k in keys if k in detail}


# ``decided_at`` is intentionally ABSENT from this statement: it is the database
# DEFAULT now(). A writer able to supply it could choose which regime cell its
# own verdict lands in, which is the decision-time shopping attack (spec §4.2.1 C).
_INSERT = """
    INSERT INTO research_verdicts (
        subject_kind, subject_id, subject_fingerprint, subject_version, domain,
        trial_id, idempotency_key, outcome, stage, reason_code, reason_detail,
        bar, evidence_start, evidence_end, n_observations,
        regime_label, regime_asof, regime_inputs, regime_inputs_hash,
        regime_taxonomy, build_sha, source, written_by, write_trigger
    )
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    ON CONFLICT (idempotency_key) DO NOTHING
    RETURNING verdict_id
"""


def _normalise(value: Any) -> Any:
    """Recursively canonicalise a definition value for hashing.

    Three properties an earlier revision got wrong, each a real collision or
    crash found in review:

    * **Sequence ORDER IS PRESERVED.** Sorting list elements made
      ``["a","b"]`` and ``["b","a"]`` the same subject. For an ordered
      definition — a feature pipeline, a layer stack — those are different
      hypotheses. Only ``set``/``frozenset`` are sorted, because they are
      genuinely unordered.
    * **Container type is part of the identity**, tagged explicitly, so a
      ``list`` and a ``set`` with the same members no longer collide.
    * **Mapping keys are sorted by their STRING form**, so a dict mixing
      ``int`` and ``str`` keys canonicalises instead of raising ``TypeError``
      on an unorderable comparison.
    """
    if isinstance(value, Mapping):
        return {"~map": [[str(k), _normalise(value[k])] for k in sorted(value, key=str)]}
    if isinstance(value, (set, frozenset)):
        return {"~set": sorted((_normalise(v) for v in value), key=repr)}
    if isinstance(value, (list, tuple)):
        # Order preserved; the tag keeps list and tuple distinguishable from a set.
        return {"~seq": [_normalise(v) for v in value]}
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return {"~t": type(value).__name__, "~v": value}
    if isinstance(value, float):
        # repr() round-trips a float exactly and is stable across platforms;
        # json's own float formatting is not guaranteed to be.
        return {"~t": "float", "~v": repr(value)}
    return {"~t": type(value).__name__, "~v": str(value)}


def subject_fingerprint(*, subject_kind: str, domain: str, definition: Mapping[str, Any]) -> str:
    """Content hash of what a subject IS, deliberately excluding what it is called.

    Stable across dict insertion order and across platforms. NOT order-insensitive
    for sequences — see :func:`_normalise`. A caller that considers a list
    unordered should pass a ``set``.
    """
    payload = json.dumps(
        {
            "kind": subject_kind,
            "domain": domain,
            "definition": _normalise(dict(definition)),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


#: :func:`write_verdict` outcomes. INSERTED: this call appended the row. DUPLICATE: a row
#: with this ``idempotency_key`` already existed, so nothing was written (the FIRST record
#: stands). FAILED: nothing was written, for any other reason (logged at ERROR).
INSERTED = "INSERTED"
DUPLICATE = "DUPLICATE"
FAILED = "FAILED"


@dataclass(frozen=True)
class VerdictWrite:
    """What one :func:`write_verdict` call did: ``status``, and the new row's id when
    ``status`` is INSERTED."""

    status: str
    verdict_id: int | None = None


def write_verdict(
    db: Any,
    *,
    subject_kind: str,
    subject_id: str,
    domain: str,
    definition: Mapping[str, Any],
    outcome: str,
    stage: str,
    reason_code: str,
    idempotency_key: str,
    source: str,
    written_by: str,
    write_trigger: str,
    regime: RegimeVerdict | None = None,
    subject_version: int | None = None,
    trial_id: int | None = None,
    reason_detail: Mapping[str, Any] | None = None,
    bar: Mapping[str, Any] | None = None,
    evidence_start: Any = None,
    evidence_end: Any = None,
    n_observations: int | None = None,
) -> VerdictWrite:
    """Append one terminal verdict, and say which of three things happened.

    INSERTED (with the id), DUPLICATE (``ON CONFLICT (idempotency_key) DO NOTHING``
    returned no row: the first record stands), or FAILED (anything else, logged at
    ERROR). A caller that must act only on the FIRST record per key reads this; it never
    has to read the table back (the promotion-gate and DSR roles may not, spec §6.1).

    The JSON columns are serialised with ``allow_nan=False``: a NaN or Infinity is
    FAILED here, loudly, instead of a row PostgreSQL's JSONB rejects.

    Raises :class:`ValueError` for an invalid ``outcome`` — a call-site
    programming error that must not be swallowed by the fail-soft path.
    """
    if outcome not in VALID_OUTCOMES:
        raise ValueError(f"invalid outcome {outcome!r}; expected one of {sorted(VALID_OUTCOMES)}")

    # EVERYTHING below is inside the try. An earlier revision built the params
    # tuple outside it, so a non-serialisable `reason_detail`, an unhashable
    # `definition`, or a driver returning a dict-shaped row raised straight out
    # of this function — which made the fail-soft guarantee false exactly when
    # it mattered. The only exception that may escape is the ValueError above,
    # which is a call-site programming error, not a runtime condition.
    try:
        params = _verdict_params(
            subject_kind=subject_kind,
            subject_id=subject_id,
            domain=domain,
            definition=definition,
            outcome=outcome,
            stage=stage,
            reason_code=reason_code,
            idempotency_key=idempotency_key,
            source=source,
            written_by=written_by,
            write_trigger=write_trigger,
            regime=regime,
            subject_version=subject_version,
            trial_id=trial_id,
            reason_detail=reason_detail,
            bar=bar,
            evidence_start=evidence_start,
            evidence_end=evidence_end,
            n_observations=n_observations,
        )
        row = db.execute_returning(_INSERT, params)
        if not row:
            return VerdictWrite(DUPLICATE)
        return VerdictWrite(INSERTED, _row_id(row))
    except Exception:  # noqa: BLE001 — fail-soft by design; never break a cycle
        logger.error(
            "research_verdicts: write FAILED for %s/%s (%s), key %s",
            domain,
            subject_id,
            stage,
            idempotency_key,
            exc_info=True,
        )
        return VerdictWrite(FAILED)


def insert_verdict_on(cur: Any, **fields: Any) -> int | None:
    """The same append, on the CALLER's cursor inside the caller's transaction: the new
    row's id, or None when a row with this ``idempotency_key`` already exists (the first
    record stands). Takes :func:`write_verdict`'s keyword fields.

    NOT fail-soft: any error raises (an invalid ``outcome``, a NaN in a JSON column, the
    database), so the caller's transaction rolls back. RSI S3's look-1 store writes its
    decision and this archive copy as one unit: both rows or neither.
    """
    outcome = fields.get("outcome")
    if outcome not in VALID_OUTCOMES:
        raise ValueError(f"invalid outcome {outcome!r}; expected one of {sorted(VALID_OUTCOMES)}")
    cur.execute(_INSERT, _verdict_params(**fields))
    row = cur.fetchone()
    return _row_id(row) if row else None


def _row_id(row: Any) -> int:
    # Drivers differ: a tuple/list row indexes by position, a DictRow by column name.
    # Neither shape may escape into the caller.
    raw = row["verdict_id"] if isinstance(row, Mapping) else row[0]
    return int(raw)


def _verdict_params(
    *,
    subject_kind: str,
    subject_id: str,
    domain: str,
    definition: Mapping[str, Any],
    outcome: str,
    stage: str,
    reason_code: str,
    idempotency_key: str,
    source: str,
    written_by: str,
    write_trigger: str,
    regime: RegimeVerdict | None = None,
    subject_version: int | None = None,
    trial_id: int | None = None,
    reason_detail: Mapping[str, Any] | None = None,
    bar: Mapping[str, Any] | None = None,
    evidence_start: Any = None,
    evidence_end: Any = None,
    n_observations: int | None = None,
) -> tuple[Any, ...]:
    """``_INSERT``'s parameters, in its column order. Raises on anything it cannot
    serialise; each caller decides what a raise means."""
    from sibyl.build import build_sha_pinned

    return (
        subject_kind,
        subject_id,
        subject_fingerprint(subject_kind=subject_kind, domain=domain, definition=definition),
        subject_version,
        domain,
        trial_id,
        idempotency_key,
        outcome,
        stage,
        reason_code,
        _json(reason_detail),
        _json(bar),
        evidence_start,
        evidence_end,
        n_observations,
        regime.label if regime else None,
        regime.asof if regime else None,
        _json(regime.inputs) if regime else None,
        regime.inputs_hash if regime else None,
        # A taxonomy on a NULL-label row would imply a classification that
        # was never actually made. Inline so mypy narrows `regime`.
        regime.taxonomy if (regime is not None and regime.label) else None,
        build_sha_pinned(),
        source,
        written_by,
        write_trigger,
    )


def _json(value: Mapping[str, Any] | None) -> str | None:
    """A JSON column's text, or None for an empty value. ``allow_nan=False``: JSONB has no
    NaN or Infinity, so one is a FAILED write here, never a row the database rejects."""
    return json.dumps(dict(value), default=str, allow_nan=False) if value else None


def record_verdict(
    db: Any,
    *,
    subject_kind: str,
    subject_id: str,
    domain: str,
    definition: Mapping[str, Any],
    outcome: str,
    stage: str,
    reason_code: str,
    idempotency_key: str,
    source: str,
    written_by: str,
    write_trigger: str,
    regime: RegimeVerdict | None = None,
    subject_version: int | None = None,
    trial_id: int | None = None,
    reason_detail: Mapping[str, Any] | None = None,
    bar: Mapping[str, Any] | None = None,
    evidence_start: Any = None,
    evidence_end: Any = None,
    n_observations: int | None = None,
) -> int | None:
    """Append one terminal verdict. Returns the id, or ``None`` on conflict/failure.

    :func:`write_verdict` with its tri-state collapsed: a caller that must tell a
    duplicate from a failure calls that instead. Raises :class:`ValueError` for an
    invalid ``outcome``, as it does.
    """
    return write_verdict(
        db,
        subject_kind=subject_kind,
        subject_id=subject_id,
        domain=domain,
        definition=definition,
        outcome=outcome,
        stage=stage,
        reason_code=reason_code,
        idempotency_key=idempotency_key,
        source=source,
        written_by=written_by,
        write_trigger=write_trigger,
        regime=regime,
        subject_version=subject_version,
        trial_id=trial_id,
        reason_detail=reason_detail,
        bar=bar,
        evidence_start=evidence_start,
        evidence_end=evidence_end,
        n_observations=n_observations,
    ).verdict_id


@dataclass(frozen=True)
class FailureSummary:
    """One idea that was tried and did not clear its bar.

    Keyed on ``subject_fingerprint``: identity is the hypothesis DEFINITION, so a
    failed idea re-proposed under a new name still matches its own history —
    which is the whole reason the fingerprint exists.
    """

    subject_fingerprint: str
    subject_id: str
    domain: str
    outcome: str
    reason_code: str
    stage: str
    regime_label: str | None
    n_seen: int
    last_decided_at: Any
    #: The row's ``reason_detail`` as a generator may see it (:func:`generator_reason_detail`):
    #: empty for every row but a hunt FORWARD verdict, whose P&L appears only once its
    #: season's clock has passed (ADR-032 Amendment 2026-10-24).
    reason_detail: Mapping[str, Any] = field(default_factory=dict)


# DISTINCT ON, not GROUP BY + per-column MAX(). A per-column MAX() assembles a
# row that NEVER EXISTED: `reason_code` from one verdict paired with
# `regime_label` from another, so an idea that failed `dsr_below_floor` in
# risk_on and `streak_below_required` in risk_off could be reported as
# `streak_below_required` in risk_on. Showing the model a verdict that never
# happened is the one thing an evidence archive must not do.
#
# `MAX(outcome)` was separately wrong: it orders LEXICALLY, and 'FAIL' >
# 'ABANDONED', so every abandonment was masked by any failure of the same idea.
#
# DISTINCT ON returns the LATEST REAL ROW per idea, coherent across every
# column; the window COUNT keeps the repeat tally without a second pass.
# The inner query considers EVERY outcome, not only failures, and the failure
# filter is applied AFTERWARDS to the latest row. Filtering to
# FAIL/ABANDONED first would ignore a later PASS on the same fingerprint, so an
# idea that was fixed and subsequently succeeded would keep appearing under
# "ALREADY TRIED AND FAILED" for the whole window — telling the model an idea is
# dead when the archive itself records that it recovered. Recording PASS rows
# (spec §3.1) is pointless if the reader cannot see them.
#
# `n_seen` counts only the failures, so the repeat tally still means "failed
# this many times" rather than "has this many verdicts".
_SELECT_FAILURES = """
    SELECT * FROM (
        SELECT DISTINCT ON (subject_fingerprint)
               subject_fingerprint,
               verdict_id,
               subject_id,
               subject_kind,
               domain,
               outcome,
               reason_code,
               stage,
               regime_label,
               decided_at AS last_decided_at,
               COUNT(*) FILTER (WHERE outcome IN ('FAIL', 'ABANDONED'))
                   OVER (PARTITION BY subject_fingerprint) AS n_seen
        FROM research_verdicts
        WHERE decided_at >= now() - make_interval(days => %s)
          AND (%s::text IS NULL OR domain = %s::text)
          -- ADR-032 §4/§8: a hunt row reaches the reader only as a verdict (its one value)
          -- or a freeze graveyard row; the charge/season/retirement ledger never does.
          AND (subject_kind <> %s OR stage = ANY(%s))
        -- verdict_id breaks the tie. `decided_at` defaults to now(), which is
        -- TRANSACTION-START time, so any batch writing several verdicts for one
        -- fingerprint in a single transaction produces exact ties — and Postgres
        -- does not define which tied row DISTINCT ON keeps. A FAIL and a PASS
        -- committed together could resolve either way, nondeterministically
        -- reintroducing the mislabelling this query was rewritten to fix.
        ORDER BY subject_fingerprint, decided_at DESC, verdict_id DESC
    ) latest
    WHERE outcome IN ('FAIL', 'ABANDONED')
    -- Deterministic final ordering too: equal timestamps around the LIMIT
    -- boundary would otherwise make the returned subset flicker between runs.
    ORDER BY last_decided_at DESC, subject_fingerprint
    LIMIT %s
"""


# The release read (ADR-032 Amendment 2026-10-24): for the hunt FORWARD verdicts the
# failure read returned, their own rows, the charges they bind to (``charge_verdict_id``,
# which names the season) and the domains' season records. Read-only; its
# ``reason_detail`` is projected by :func:`_released_details` before anything leaves it.
_SELECT_HUNT_RELEASE = """
    SELECT verdict_id, domain, stage, reason_detail
    FROM research_verdicts
    WHERE subject_kind = %s
      AND domain = ANY(%s)
      AND (verdict_id = ANY(%s) OR stage = ANY(%s))
"""


def _detail_of(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _released_details(
    db: Any, rows: list[dict[str, Any]], today: date | None
) -> dict[Any, dict[str, Any]]:
    """Each hunt forward verdict's generator view, by verdict id (fail closed: a failed
    read, a missing charge or a season that is not recorded exactly once releases
    nothing). One extra READ: the verdict, its charge (``charge_verdict_id``) and the
    season record the charge names; ``hunt.pnl_released`` decides."""
    fwd = [
        r
        for r in rows
        if r.get("subject_kind") == HUNT_SUBJECT_KIND and r.get("stage") == "forward"
    ]
    if not fwd:
        return {}
    from sibyl.research import hunt  # lazy: hunt imports this module

    day = hunt.hunt_today() if today is None else today
    ids = sorted({int(r["verdict_id"]) for r in fwd if r.get("verdict_id") is not None})
    domains = sorted({str(r.get("domain")) for r in fwd})
    try:
        ledger = db.fetch_all_dicts(
            _SELECT_HUNT_RELEASE,
            (HUNT_SUBJECT_KIND, domains, ids, [hunt.STAGE_FWD_CHARGE, hunt.STAGE_SEASON]),
        )
    except Exception:  # noqa: BLE001 — fail-soft reader, fail-closed release
        logger.warning("research_verdicts: forward release read failed", exc_info=True)
        return {}
    by_id = {r.get("verdict_id"): r for r in ledger or []}
    out: dict[Any, dict[str, Any]] = {}
    for vid in ids:
        verdict = by_id.get(vid)
        if verdict is None or verdict.get("stage") != hunt.STAGE_FORWARD:
            continue
        detail = _detail_of(verdict.get("reason_detail"))
        charge = by_id.get(detail.get("charge_verdict_id"))
        released = False
        if (charge is not None and charge.get("stage") == hunt.STAGE_FWD_CHARGE
                and charge.get("domain") == verdict.get("domain")):  # fmt: skip
            season = _detail_of(charge.get("reason_detail")).get("season")
            records = [
                r
                for r in ledger or []
                if season is not None
                and r.get("stage") == hunt.STAGE_SEASON
                and r.get("domain") == verdict.get("domain")
                and _detail_of(r.get("reason_detail")).get("season") == season
            ]
            released = len(records) == 1 and hunt.pnl_released(records[0], day)
        out[vid] = generator_reason_detail(detail, released=released)
    return out


def recent_failures(
    db: Any, *, domain: str | None = None, days: int = 180, limit: int = 40,
    today: date | None = None,
) -> tuple[list[FailureSummary], dict[str, int]]:  # fmt: skip
    """Ideas already tried and failed, newest first, grouped by DEFINITION.

    Returns ``(summaries, stats)``. ``stats`` carries ``no_regime`` — the count
    of rows with no regime label — because regime is populated only for the
    financial domains, so a reader that quietly dropped them would understate the
    corpus while looking complete. Reporting the gap IS the point; NULL rows are
    returned, not filtered.

    Fail-soft: an unreachable archive yields empty results so the caller proceeds
    exactly as it did before this existed. A reader that could break the weekly
    synthesis would be worse than no reader.

    Generator-facing (ADR-032 Amendment 2026-10-24): the failure read selects named
    columns and no ``reason_detail``; a hunt FORWARD row's detail comes from one extra
    read (:func:`_released_details`) and reaches the summary only through the allowlist,
    its P&L only once its season's clock has passed before ``today`` (ET; default the
    hunt's day), never for a forward-only season.
    """
    try:
        rows = db.fetch_all_dicts(
            _SELECT_FAILURES,
            (days, domain, domain, HUNT_SUBJECT_KIND, list(HUNT_VISIBLE_STAGES), limit),
        )
    except Exception:  # noqa: BLE001 — the reader must never break a research cycle
        logger.warning("research_verdicts: failure read failed", exc_info=True)
        return [], {"rows": 0, "no_regime": 0, "distinct_subjects": 0}

    try:
        details = _released_details(db, list(rows or []), today)
    except Exception:  # noqa: BLE001 — a malformed ledger row releases nothing, never breaks
        logger.warning("research_verdicts: forward release failed", exc_info=True)
        details = {}
    out = [
        FailureSummary(
            subject_fingerprint=str(r.get("subject_fingerprint") or ""),
            subject_id=str(r.get("subject_id") or ""),
            domain=str(r.get("domain") or ""),
            outcome=str(r.get("outcome") or ""),
            reason_code=str(r.get("reason_code") or ""),
            stage=str(r.get("stage") or ""),
            regime_label=r.get("regime_label"),
            n_seen=int(r.get("n_seen") or 0),
            last_decided_at=r.get("last_decided_at"),
            reason_detail=details.get(r.get("verdict_id"), {}),
        )
        for r in (rows or [])
    ]
    stats = {
        "rows": len(out),
        "no_regime": sum(1 for f in out if not f.regime_label),
        "distinct_subjects": len({f.subject_fingerprint for f in out}),
    }
    return out, stats
