#!/usr/bin/env python3
"""HYPOTHESIS → TOURNAMENT_RUN materializer.

Closes the synth→tournament feedback bridge: drains queued HYPOTHESIS
tickets (produced by ``weekly_lessons_synthesis.py``), turns each one
into an ``EquityTournament.ChallengerSpec`` + a parallel
``TOURNAMENT_RUN`` ticket, and marks the HYPOTHESIS completed with
the materialization linkage.

Stage 3a is **equities-only**. Per ADR-002 equities is the production
thrust and the only domain with a Tournament class. Tickets for other
domains stay queued (skip-and-log) until Stage 3b lands per-domain
Tournament classes (CryptoTournament/NFLTournament/...).

Origin filter: ``weekly_synthesis`` HYPOTHESIS tickets carry a structured
``{title, rationale, feature_additions, feature_subset}`` payload. The
anomaly router (``anomaly_router.py``) also emits HYPOTHESIS tickets with
thinner payloads — ``feature_drift`` (drift_route) and ``alpha_decay``
(alpha_decay_route), both carrying ``domain`` but no title/feature list
(``settlement_loss`` is kind=EXPLAIN, a different path, and is NOT here).
For equities, ``_derive_equities_anomaly_proposal`` turns the thin anomaly
payload into a COMPUTABLE proposal (``feature_drift`` → ablate the drifting
feature; ``alpha_decay`` → add the next under-used feature) so the anomaly arm
produces *winnable* challengers, not parent-clones — closing the anomaly arm of
the ADR-005 flywheel (D1). A drift on a non-v7 feature has nothing to ablate and
is completed as a no-op.

Idempotency: HYPOTHESIS tickets are claim-based. We use ``claim_next``
to atomically transition queued→claimed, and only call ``complete`` on
the same ticket_id we claimed. Concurrent runs never double-process.

Designed for daily systemd-timer execution (see
``deploy/systemd/sibyl-hypothesis-to-tournament.{service,timer}``).

Usage::

    python scripts/hypothesis_to_tournament.py
    python scripts/hypothesis_to_tournament.py --max-spawn 3
    python scripts/hypothesis_to_tournament.py --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
from dataclasses import dataclass
from typing import Any

from sibyl.domains.equities.feature_catalog import (
    equities_formula_vocabulary,
    parent_features,
    under_used_features,
)
from sibyl.domains.equities.formula_features import (
    derived_formulas_enabled,
    validate_pointwise_formula,
)

logger = logging.getLogger("hypothesis_to_tournament")

DEFAULT_MAX_SPAWN = 5
DEFAULT_TOURNAMENT_ROUNDS = 8
# Approach C-A: cap pointwise formulas a single challenger may carry (bounds the
# per-challenger train cost; per-pass challenger count is bounded by --max-spawn).
MAX_FORMULA_FEATURES_PER_CHALLENGER = 5


# Origins that produce a TOURNAMENT_RUN-compatible HYPOTHESIS payload.
# weekly_synthesis = structured payload; feature_drift / alpha_decay come
# from the anomaly router (anomaly_router.py: drift_route / alpha_decay_route,
# both kind=HYPOTHESIS) with thinner payloads that _spec_kwargs_from_payload
# defaults gracefully. settlement_loss is kind=EXPLAIN (different path) and
# is intentionally NOT here. Widening this set closes the anomaly arm of the
# ADR-005 flywheel (D1).
SUPPORTED_ORIGINS = frozenset({"weekly_synthesis", "feature_drift", "alpha_decay"})

# Another consumer's tickets, never this converter's (2026-08-05): the arxiv
# paper-intake producer (deploy/claude-routines/10-research-producer.sh) stamps
# origin=paper_intake for the Tue/Thu reader routine. The materializer must
# hold-and-release these — terminal-failing them (the old path) destroyed the
# reader's backlog daily; releasing them mid-drain would drain-spin (oldest-first
# claim_next hands the released ticket straight back).
PAPER_INTAKE_ORIGIN = "paper_intake"
READER_TICKET_SKIP = "reader_ticket"
#: The skip reason of a ticket whose domain's tournament hit max_active earlier in this
#: drain: held claimed, released at the end (never failed), and no registration tried.
DOMAIN_AT_CAPACITY_SKIP = "domain_at_capacity"

# Origins whose HYPOTHESIS tickets PROPOSE features (a structured
# feature_additions/feature_subset). These get emission-time catalog validation
# + the no-op skip: a non-catalog or empty proposal means a parent-clone that
# can never win. The anomaly-router origins (feature_drift/alpha_decay) carry no
# explicit proposal, so `_derive_equities_anomaly_proposal` derives a COMPUTABLE
# one for equities (drift → ablate the drifting feature; alpha_decay → add the
# next under-used feature) before validation; a ticket with nothing computable
# (e.g. a drifting feature not in v7) then falls through to the no-op skip.
_FEATURE_PROPOSING_ORIGINS = frozenset({"weekly_synthesis", "feature_drift", "alpha_decay"})

# Domains with a registered Tournament class. Resolved at runtime via
# the tournament_registry to avoid duplicate domain lists drifting.
# The registry currently knows about equities + crypto (Stage 3b);
# more domains land in stage 3c+.


@dataclass(frozen=True)
class MaterializeOutcome:
    """Outcome of one HYPOTHESIS→TOURNAMENT_RUN attempt."""

    ticket_id: int
    challenger_name: str | None
    tournament_run_ticket_id: int | None
    skipped: bool
    skip_reason: str | None
    # True when the ticket was a duplicate of an already-registered
    # challenger (same normalized title) and was completed as a no-op rather
    # than materialized into a new challenger. Not a skip (the ticket left the
    # queue cleanly) and not a new materialization.
    deduped: bool = False
    # True when an equities feature-proposing ticket had no computable features
    # after catalog validation and was completed as a no-op (not registered as a
    # parent-clone). Like ``deduped``: the ticket left the queue cleanly, so it is
    # NOT a skip — run() must not also fail/retry it.
    no_op: bool = False


# ── Helpers ──────────────────────────────────────────────────────────


_SLUG_INVALID = re.compile(r"[^a-z0-9-]+")
_SLUG_DASHES = re.compile(r"-+")


def _title_body_slug(title: str) -> str:
    """The dedup/display body of a title slug.

    A length-capped prefix of the normalized title PLUS a short hash of the
    FULL normalized title. The hash disambiguates two titles that share the
    first 50 chars but differ in a trailing suffix — a quarter/date/sector,
    exactly the synthesizer's verbose-with-suffix shape — so they get DISTINCT
    slugs and are not falsely deduped (re-audit 2026-06-10: the bare 50-char
    truncation collapsed "…technology stocks Q1 2026" and "…Q2 2026" to one
    slug, silently dropping the second hypothesis). The cap keeps the challenger
    name readable. Identical titles always produce the same body. Empty → "".
    """
    s = (title or "").strip().lower()
    s = _SLUG_INVALID.sub("-", s)
    s = _SLUG_DASHES.sub("-", s).strip("-")
    if not s:
        return ""
    digest = hashlib.sha256(s.encode("utf-8")).hexdigest()[:8]
    prefix = s[:50].rstrip("-")
    return f"{prefix}-{digest}" if prefix else digest


def slugify_challenger_name(title: str, *, ticket_id: int) -> str:
    """Convert a free-form title into a ChallengerSpec.name-safe slug.

    ChallengerSpec validates that every character is alphanumeric, '-',
    or '_'. Empty title falls back to ``f"hyp-{ticket_id}"`` so a
    HYPOTHESIS with a missing title still produces a unique challenger.
    The ``hyp-{ticket_id}`` prefix on every slug guarantees uniqueness
    even if two synthesis passes propose the same title. The body is shared
    with ``title_slug`` (the dedup key) so the two can never drift.
    """
    body = _title_body_slug(title)
    return f"hyp-{ticket_id}-{body}" if body else f"hyp-{ticket_id}"


_HYP_PREFIX_RE = re.compile(r"^hyp-\d+-")


def title_slug(title: str) -> str:
    """Normalized title slug WITHOUT the per-ticket ``hyp-<id>-`` prefix.

    Two HYPOTHESIS tickets proposing the same idea get distinct challenger
    names (the prefix guarantees uniqueness), so without title-level dedup the
    same hypothesis registers twice as two identically-scored challengers
    (e.g. tickets 1477 + 1480 both "short-interest-squeeze-pressure", flywheel
    audit 2026-06-09 #2). This collapses a title to its stable slug so callers
    can detect that an active challenger already covers it. Shares
    ``_title_body_slug`` with ``slugify_challenger_name`` (the name builder), so
    ``_existing_title_slug(name) == title_slug(title)`` holds for the same title
    and the full-title hash keeps distinct long titles from colliding.
    """
    return _title_body_slug(title)


def _legacy_title_slug(title: str) -> str:
    """The PRE-hash slug form: length-capped prefix, NO content hash.

    Kept only to dedup against challenger names that were registered before the
    hash suffix existed (their stored name embeds just the truncated prefix), so
    a redeploy doesn't re-register duplicates of legacy challengers. New
    challengers always carry the hashed form from ``_title_body_slug``; this
    legacy match naturally stops mattering once the old names age out.
    """
    s = (title or "").strip().lower()
    s = _SLUG_INVALID.sub("-", s)
    s = _SLUG_DASHES.sub("-", s).strip("-")
    return s[:50].rstrip("-")


def _existing_title_slug(challenger_name: str) -> str:
    """Recover the title slug from a stored ``hyp-<id>-<slug>`` challenger name."""
    return _HYP_PREFIX_RE.sub("", challenger_name)


# Per-domain parent_model_id defaults. ChallengerSpec hard-defaults to
# "equities_v7" for backward compat; per-domain overrides come from the
# CLAUDE.md "Trained models" section. Stage 3c+ will look these up
# dynamically from the model registry via
# ModelRegistry.get_production(domain) — until then this static map
# matches what the registry already holds.
_DEFAULT_PARENT_MODEL_BY_DOMAIN: dict[str, str] = {
    "equities": "equities_v7",
    "crypto": "crypto_v16b",
    "nfl": "nfl_v3",
    "mlb": "mlb_v1",
    "nhl": "nhl_v1",
    "weather": "weather_v2",
    "economics": "economics_v3",
}


def _spec_kwargs_from_payload(
    payload: dict[str, Any],
    *,
    challenger_name: str,
    source_ticket_id: int,
    domain: str = "equities",
    materialize_formulas: bool = True,
    validate_catalog: bool = False,
) -> dict[str, Any]:
    """Build kwargs for :class:`ChallengerSpec` from a HYPOTHESIS payload.

    ``feature_additions`` accepts EITHER bare-name strings (legacy) OR
    DSL-formula dicts ``{"name", "formula"}`` (Wedge 3C). Formula items
    are validated + registered as FeatureStore candidates by
    :func:`materialize`; the resulting bare names flow into the
    ChallengerSpec exactly like legacy items. Disable via
    ``materialize_formulas=False`` for unit tests that don't want to
    touch the FeatureStore.
    """
    feature_additions = payload.get("feature_additions") or []
    if not isinstance(feature_additions, list):
        feature_additions = []
    feature_subset = payload.get("feature_subset")
    if feature_subset is not None and not isinstance(feature_subset, list):
        feature_subset = None
    rationale = (payload.get("rationale") or "").strip()
    parent_model_id = _DEFAULT_PARENT_MODEL_BY_DOMAIN.get(domain, "equities_v7")

    # Approach C-A: extract validated pointwise {name, formula} dicts into
    # formula_features (flag-gated, equities, proposing path). They are computed in
    # the shared builder at train AND score (train==score), NOT registered in
    # FeatureStore — so they bypass the materialize() path below. Bare-name
    # additions continue unchanged. When the flag is off, formula dicts fall
    # through to materialize() (which drops them) — the status-quo behavior.
    formula_features: list[dict[str, str]] = []
    if validate_catalog and domain == "equities" and derived_formulas_enabled():
        vocab: set[str] | None = None
        kept: list[Any] = []
        for item in feature_additions:
            if isinstance(item, dict) and item.get("name") and item.get("formula"):
                if vocab is None:
                    try:
                        vocab = equities_formula_vocabulary(f"models/{parent_model_id}")
                    except Exception as exc:  # noqa: BLE001 — fail-soft → reject all formulas
                        # Surface the root cause: otherwise every formula is
                        # rejected as "identifier not in vocabulary" — a misdiagnosis.
                        logger.warning(
                            "hyp→tour: formula vocabulary unavailable (%s) — rejecting all "
                            "formula features this pass",
                            exc,
                        )
                        vocab = set()
                ok, reason = validate_pointwise_formula(str(item["formula"]), vocabulary=vocab)
                if ok:
                    formula_features.append(
                        {"name": str(item["name"]), "formula": str(item["formula"])}
                    )
                else:
                    logger.info(
                        "hyp→tour: dropped non-pointwise/invalid formula %s (%s)",
                        item.get("name"),
                        reason,
                    )
            else:
                kept.append(item)
        feature_additions = kept
        # Cap formula features per challenger (bounds per-challenger train cost +
        # the formula explosion; per-PASS challenger count is bounded by --max-spawn,
        # and each challenger pays the multiple-comparison tax via cumulative_trials).
        if len(formula_features) > MAX_FORMULA_FEATURES_PER_CHALLENGER:
            logger.info(
                "hyp→tour: capping %d formula features to %d",
                len(formula_features),
                MAX_FORMULA_FEATURES_PER_CHALLENGER,
            )
            formula_features = formula_features[:MAX_FORMULA_FEATURES_PER_CHALLENGER]

    # Materialize any formula-form entries into FeatureStore candidates;
    # bare names pass through. Failures are dropped silently from the
    # ChallengerSpec — the materializer logs reasons. This matches the
    # rest of the file's "soft-fail and log" contract.
    if materialize_formulas and feature_additions:
        try:
            from sibyl.autopilot.hypothesis_materializer import materialize

            result = materialize(
                feature_additions,
                domain=domain,
            )
            feature_additions = result.names
            for name, reason in result.skipped:
                logger.info("hyp→tour: dropped feature_addition %s (%s)", name, reason)
        except Exception as exc:  # noqa: BLE001 — materializer must not crash flow
            logger.warning("hyp→tour: materializer error, using raw list: %s", exc)
            # Fall through to legacy behavior (raw list, bare strings only).

    # Emission-time catalog validation (equities only). An additions challenger
    # can only beat v7 if its features are actually computable, so filter both
    # fields to the real catalog: feature_additions must be in the UNDER-USED set
    # (extractor columns v7 didn't train on — drops hallucinated names AND no-op
    # re-adds of features v7 already has), feature_subset must be in v7's trained
    # features (you can only ablate features the model has). Cheaper than the
    # slice-3 score-time fallback and keeps the leaderboard free of parent-clones.
    # Other domains have no equities catalog and pass through unchanged. Gated on
    # validate_catalog so the helper's default (and non-proposing callers, incl.
    # the anomaly arm + direct unit tests) keep the legacy passthrough behavior.
    if validate_catalog and domain == "equities":
        try:
            model_dir = f"models/{parent_model_id}"
            allowed_add = set(under_used_features(model_dir))
            # isinstance(str) guard: a leftover formula dict (flag off, or
            # materialize disabled) is non-hashable — coerce it to a drop, not a
            # `dict in set` TypeError.
            for f in feature_additions:
                if not (isinstance(f, str) and f in allowed_add):
                    logger.info("hyp→tour: dropped non-catalog feature_addition %s", f)
            feature_additions = [
                f for f in feature_additions if isinstance(f, str) and f in allowed_add
            ]
            if feature_subset is not None:
                allowed_sub = set(parent_features(model_dir))
                for f in feature_subset:
                    if f not in allowed_sub:
                        logger.info("hyp→tour: dropped non-v7 feature_subset %s", f)
                feature_subset = [f for f in feature_subset if f in allowed_sub]
                # Normalize an emptied subset back to None (the file's
                # None-means-no-subset convention), so it can never be read as
                # "ablate to zero features" downstream.
                if not feature_subset:
                    feature_subset = None
        except Exception as exc:  # noqa: BLE001 — validation must not crash the flow
            logger.warning("hyp→tour: catalog validation error, using unvalidated list: %s", exc)

    return {
        "name": challenger_name,
        "parent_model_id": parent_model_id,
        "feature_additions": list(feature_additions),
        "feature_subset": feature_subset,
        "formula_features": formula_features,
        "source_ticket_id": source_ticket_id,
        "notes": rationale,
    }


def _already_proposed_features(tournament: Any) -> set[str]:
    """Every feature already carried by an existing challenger's feature_additions."""
    proposed: set[str] = set()
    try:
        for spec in tournament.state.challengers.values():
            for f in spec.get("feature_additions") or []:
                proposed.add(str(f))
    except Exception:  # noqa: BLE001 — best-effort; missing state → nothing proposed
        pass
    return proposed


def _derive_equities_anomaly_proposal(
    payload: dict[str, Any], *, tournament: Any
) -> dict[str, Any]:
    """Derive a COMPUTABLE feature proposal for an equities anomaly HYPOTHESIS.

    feature_drift / alpha_decay tickets carry no explicit feature_additions/subset,
    so without this they materialize a parent-clone that can never win. For
    equities: feature_drift → ablate the drifting feature (feature_subset = v7 −
    {feature}); alpha_decay → add the next under-used feature (feature_additions).
    Returns an updated payload, or the original unchanged when nothing computable
    applies (non-equities, an explicit proposal already present, or a drifting
    feature not in v7) — the no-op skip then drops it. Fail-soft.
    """
    if str(payload.get("domain") or "") != "equities":
        return payload
    if payload.get("feature_additions") or payload.get("feature_subset"):
        return payload  # explicit proposal already present — respect it
    origin = str(payload.get("origin") or "")
    model_dir = f"models/{_DEFAULT_PARENT_MODEL_BY_DOMAIN.get('equities', 'equities_v7')}"
    try:
        if origin == "feature_drift":
            feat = str(payload.get("feature") or "")
            v7 = parent_features(model_dir)
            if feat and feat in set(v7):
                # Ablate the drifting feature — "does dropping it help?"
                return {**payload, "feature_subset": [f for f in v7 if f != feat]}
        elif origin == "alpha_decay":
            # IC decayed → re-add signal: the next under-used feature not already proposed.
            already = _already_proposed_features(tournament)
            nxt = next((f for f in under_used_features(model_dir) if f not in already), None)
            if nxt:
                return {**payload, "feature_additions": [nxt]}
    except Exception:  # noqa: BLE001 — derivation must never crash the flow
        logger.warning(
            "anomaly-proposal derivation failed for origin=%s; leaving unproposed",
            origin,
            exc_info=True,
        )
    return payload


# ── Core materialization ──────────────────────────────────────────────


def materialize_one(
    ticket: Any,
    *,
    tournament: Any | None = None,
    queue: Any,
    rounds: int,
    dry_run: bool,
) -> MaterializeOutcome:
    """Process a single claimed HYPOTHESIS ticket. Never raises — surfaces
    skip reasons via :class:`MaterializeOutcome`.

    ``tournament`` is optional: when None, the per-domain Tournament is
    looked up via the registry. Tests typically pass a fake; production
    CLI omits it to dispatch by ticket.payload['domain'].
    """
    ticket_id = int(ticket.ticket_id)
    payload = ticket.payload or {}
    origin = str(payload.get("origin") or "")
    domain = str(payload.get("domain") or "")

    if origin == PAPER_INTAKE_ORIGIN:
        # NOT this converter's ticket (2026-08-05): paper-intake HYPOTHESIS
        # tickets belong to the Tue/Thu 03:00 arxiv reader routine. The old
        # unsupported_origin path terminal-failed them at every 04:30 drain —
        # destroying whatever the reader hadn't consumed yet (it reads ~one per
        # run, the producer enqueues up to five weekly). run() holds these
        # claimed for the drain and releases them at the end — never fails.
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=None,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"{READER_TICKET_SKIP}:{origin}",
        )

    if origin not in SUPPORTED_ORIGINS:
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=None,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"unsupported_origin:{origin or 'missing'}",
        )

    from sibyl.research.tournament_registry import get_tournament_or_none, is_supported

    if not is_supported(domain):
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=None,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"unsupported_domain:{domain or 'missing'}",
        )

    if tournament is None:
        tournament = get_tournament_or_none(domain)
        if tournament is None:  # defensive — is_supported said yes
            return MaterializeOutcome(
                ticket_id=ticket_id,
                challenger_name=None,
                tournament_run_ticket_id=None,
                skipped=True,
                skip_reason=f"registry_lookup_failed:{domain}",
            )

    challenger_name = slugify_challenger_name(str(payload.get("title") or ""), ticket_id=ticket_id)

    # Title-level dedup: if an existing challenger (active or deactivated)
    # already covers this title, this ticket is a duplicate proposal — complete
    # it as a no-op instead of registering a second identical challenger or
    # spinning on a register_failed. Empty titles (slug == "") never dedup.
    _title = str(payload.get("title") or "")
    tslug = title_slug(_title)
    if tslug:
        # Match the new (hashed) slug AND the legacy (pre-hash) prefix so a
        # challenger registered before the hash suffix existed still dedups —
        # otherwise a redeploy would re-register duplicates of every legacy
        # challenger (re-audit 2026-06-10). New names match exactly on the hash;
        # only legacy names fall back to the ambiguous prefix.
        accepted = {tslug, _legacy_title_slug(_title)}
        existing_match = next(
            (
                name
                for name in tournament.state.challengers
                if _existing_title_slug(name) in accepted
            ),
            None,
        )
        if existing_match is not None:
            if dry_run:
                print(
                    f"[hyp→tour] (dry-run) ticket={ticket_id} duplicate of "
                    f"existing challenger {existing_match!r} — would dedup"
                )
                return MaterializeOutcome(
                    ticket_id=ticket_id,
                    challenger_name=existing_match,
                    tournament_run_ticket_id=None,
                    skipped=False,
                    skip_reason=None,
                    deduped=True,
                )
            try:
                queue.complete(ticket_id, outcome={"deduped_against": existing_match})
            except Exception as exc:  # noqa: BLE001 — best-effort; leave claimed on failure
                logger.warning("dedup complete() failed for ticket %d: %s", ticket_id, exc)
            return MaterializeOutcome(
                ticket_id=ticket_id,
                challenger_name=existing_match,
                tournament_run_ticket_id=None,
                skipped=False,
                skip_reason=None,
                deduped=True,
            )

    # Anomaly origins (feature_drift/alpha_decay) carry no explicit proposal —
    # derive a computable one for equities so they produce a winnable challenger
    # instead of a parent-clone (the catalog validation + no-op skip below then
    # apply to the derived proposal).
    if origin in ("feature_drift", "alpha_decay"):
        payload = _derive_equities_anomaly_proposal(payload, tournament=tournament)

    proposing = origin in _FEATURE_PROPOSING_ORIGINS
    spec_kwargs = _spec_kwargs_from_payload(
        payload,
        challenger_name=challenger_name,
        source_ticket_id=ticket_id,
        domain=domain,
        validate_catalog=proposing,
    )

    # Emission-time no-op guard (equities, feature-proposing origins only). After
    # catalog validation, a challenger with no computable feature_additions and no
    # valid feature_subset can only score the byte-identical parent — registering
    # it wastes a train-on-demand and pollutes the leaderboard. Complete it as a
    # permanent no-op (not a retriable failure) instead of registering a clone.
    if (
        proposing
        and domain == "equities"
        and not spec_kwargs["feature_additions"]
        and not spec_kwargs["feature_subset"]
        and not spec_kwargs.get("formula_features")
    ):
        logger.info(
            "hyp→tour: ticket %d (%s) has no computable features — completing as no-op",
            ticket_id,
            challenger_name,
        )
        if not dry_run:
            try:
                queue.complete(ticket_id, outcome={"no_op": "no_computable_features"})
            except Exception as exc:  # noqa: BLE001 — best-effort
                logger.warning("no-op complete() failed for ticket %d: %s", ticket_id, exc)
        # skipped=False (like the dedup path): the ticket was completed here, so
        # run() must NOT also fail/retry it — no_computable_features is not in the
        # permanent-skip set, so a skipped=True return would get fail(retry=True)'d
        # and churn the retry budget until dead-lettered, despite being completed.
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=None,
            skipped=False,
            skip_reason=None,
            no_op=True,
        )

    if dry_run:
        print(
            f"[hyp→tour] (dry-run) would register challenger={challenger_name!r} "
            f"feature_additions={spec_kwargs['feature_additions']} "
            f"+ TOURNAMENT_RUN ticket"
        )
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=None,
            skipped=False,
            skip_reason=None,
        )

    # Build + register the spec. ChallengerSpec's __post_init__ validates
    # the name. EquityTournament.register_challenger raises on duplicate
    # name OR exceeded capacity (max_active=10). Treat both as skip.
    from sibyl.research.tournament import ChallengerSpec

    try:
        spec = ChallengerSpec(**spec_kwargs)
    except Exception as exc:  # noqa: BLE001 — surface as skip
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"invalid_spec:{exc}",
        )

    try:
        tournament.register_challenger(spec)
    except ValueError as exc:
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"register_failed:{exc}",
        )

    # Enqueue the TOURNAMENT_RUN ticket. The tournament round runner
    # (Stage 3b's tournament_round.py, or today the existing
    # tournament_rank cron) will claim and score it.
    try:
        run_ticket_id = int(
            queue.enqueue(
                "TOURNAMENT_RUN",
                {
                    "challenger_name": challenger_name,
                    "domain": domain,
                    "rounds": rounds,
                    "source_hypothesis_ticket_id": ticket_id,
                },
            )
        )
    except Exception as exc:  # noqa: BLE001
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=None,
            skipped=True,
            skip_reason=f"enqueue_failed:{exc}",
        )

    # Mark the HYPOTHESIS completed with linkage. Do this last so a
    # mid-pipeline failure leaves the HYPOTHESIS claimed-not-completed
    # and a follow-up run can retry (the queue's claim_next won't pick
    # it up again, but operators can manually requeue).
    try:
        queue.complete(
            ticket_id,
            outcome={
                "materialized_as_challenger": challenger_name,
                "tournament_run_ticket_id": run_ticket_id,
            },
        )
    except Exception as exc:  # noqa: BLE001
        # Soft-fail: the challenger + TOURNAMENT_RUN are already created;
        # the HYPOTHESIS just stays claimed. Operator can mark complete
        # manually. Don't unwind the registration — that would risk
        # double-registering on retry.
        logger.warning("complete() failed for HYPOTHESIS ticket %d: %s", ticket_id, exc)
        return MaterializeOutcome(
            ticket_id=ticket_id,
            challenger_name=challenger_name,
            tournament_run_ticket_id=run_ticket_id,
            skipped=True,
            skip_reason=f"complete_failed:{exc}",
        )

    return MaterializeOutcome(
        ticket_id=ticket_id,
        challenger_name=challenger_name,
        tournament_run_ticket_id=run_ticket_id,
        skipped=False,
        skip_reason=None,
    )


def run(
    *,
    tournament: Any | None = None,
    queue: Any,
    max_spawn: int,
    rounds: int,
    dry_run: bool,
) -> list[MaterializeOutcome]:
    """Drain up to ``max_spawn`` HYPOTHESIS tickets. Returns the outcomes.

    ``tournament`` is optional: when None, ``materialize_one`` looks up
    the per-domain Tournament via the registry, so multiple domains'
    tickets in one queue drain are dispatched correctly. Tests can pass
    a fake tournament to force a specific instance.
    """
    outcomes: list[MaterializeOutcome] = []
    held_for_release: list[int] = []
    # A domain whose tournament is at capacity is skipped for the rest of this drain, never
    # the whole drain (2026-10-19: crypto at 10/10 with a ticket queued since 2026-07-11
    # stopped every domain, 0 challengers on each of three nights). Its tickets are held
    # claimed, so claim_next cannot hand them back, and released at the end, budget-free.
    held_at_capacity: list[int] = []
    full_domains: dict[str, int] = {}  # domain -> its tickets skipped at capacity
    claimed_per_domain: dict[str, int] = {}
    spent = 0
    try:
        while spent < max_spawn:
            ticket = queue.claim_next(
                kinds=["HYPOTHESIS"],
                worker_id="auto:hypothesis_to_tournament",
            )
            if ticket is None:
                break
            domain = str((ticket.payload or {}).get("domain") or "")
            claimed_per_domain[domain] = claimed_per_domain.get(domain, 0) + 1
            if domain in full_domains:
                # No registration can succeed in this drain, so none is attempted, and
                # the skip spends none of max_spawn (a full domain's backlog must not eat
                # the budget the other domains' tickets need).
                full_domains[domain] += 1
                held_at_capacity.append(int(ticket.ticket_id))
                outcomes.append(
                    MaterializeOutcome(
                        ticket_id=int(ticket.ticket_id),
                        challenger_name=None,
                        tournament_run_ticket_id=None,
                        skipped=True,
                        skip_reason=f"{DOMAIN_AT_CAPACITY_SKIP}:{domain}",
                    )
                )
                continue
            spent += 1
            outcome = materialize_one(
                ticket,
                tournament=tournament,
                queue=queue,
                rounds=rounds,
                dry_run=dry_run,
            )
            # Reader tickets are held EVEN under --dry-run (panel 2026-08-05):
            # claim_next claimed them regardless, and the old placement under
            # `not dry_run` left them claimed with no release. Exact-prefix
            # match: a future reason like "reader_ticket_queue_full" must not
            # silently route here.
            if outcome.skipped and (outcome.skip_reason or "").startswith(READER_TICKET_SKIP + ":"):
                # paper_intake: hold claimed for the rest of the drain (so
                # claim_next can't hand it back) and release at the end — the
                # Tue/Thu reader's ticket survives untouched, no retry budget.
                held_for_release.append(outcome.ticket_id)
                outcomes.append(outcome)
                continue
            # A skipped ticket must NOT be re-queued: claim_next is oldest-first
            # (priority DESC, created_at ASC), so retry=True re-claimed the same
            # unconvertible ticket every iteration of this drain — one missing-origin
            # ticket spun the loop and starved the convertible backlog (45 good
            # tickets blocked behind 23 origin-less ones for days). Unsupported
            # origin/domain are PERMANENT structural mismatches → terminal-fail so
            # the drain advances; when Stage 3b lands a new domain Tournament class,
            # the synthesizer emits fresh tickets (failed ones are operator-requeueable).
            # Transient skips (e.g. complete_failed) keep retrying.
            if outcome.skipped and not dry_run:
                reason = outcome.skip_reason or "skipped"
                # Capacity full (2026-10-19): mark THIS ticket's domain full for the
                # rest of the drain, HOLD the ticket claimed (a release now would make
                # it the oldest queued ticket again, re-claimed at once), refund the
                # attempt to max_spawn (nothing was spawned), and CONTINUE with every
                # other domain; the domain's later tickets are held without a
                # registration attempt. Every hold is released in `finally` (a raise
                # mid-drain included). Use release(), NOT fail(retry=True): capacity is
                # a not-our-fault stop, so it must not consume the retry budget. The
                # #840 budget guard made fail(retry=True) dead-letter a ticket after
                # _MAX_RETRIES, and this converter runs DAILY while slots only free
                # WEEKLY (the round runner's prune_underperformers) — so the oldest
                # convertible hypothesis was dead-lettered in ~3 days, before any slot
                # freed (re-audit 2026-06-10). release() leaves retry_count untouched so
                # the ticket waits indefinitely for a real slot.
                if reason.startswith("register_failed:max_active"):
                    full_domains[domain] = full_domains.get(domain, 0) + 1
                    held_at_capacity.append(outcome.ticket_id)
                    outcomes.append(outcome)
                    spent -= 1
                    logger.info(
                        "tournament at capacity: skipping domain %r for the rest of this "
                        "drain (%s)",
                        domain,
                        reason,
                    )
                    continue
                # Permanent structural mismatches → terminal-fail so the drain
                # advances (failed tickets are operator-requeueable). invalid_spec
                # is a malformed payload that won't fix itself on retry.
                permanent = reason.startswith(
                    ("unsupported_origin", "unsupported_domain", "invalid_spec")
                )
                try:
                    queue.fail(
                        outcome.ticket_id,
                        error_message=reason,
                        retry=not permanent,
                    )
                except Exception as exc:  # noqa: BLE001 — best-effort
                    logger.warning(
                        "fail failed for ticket %d: %s",
                        outcome.ticket_id,
                        exc,
                    )
            outcomes.append(outcome)
    finally:
        # Capacity holds go back to the queue budget-free (release(), never fail(retry=
        # True): slots free weekly and the converter runs daily, so a retry budget would
        # dead-letter the oldest convertible hypothesis before a slot frees; re-audit
        # 2026-06-10). In finally, like the reader's tickets: an exception mid-drain must
        # not strand them claimed.
        for tid in held_at_capacity:
            try:
                queue.release(tid, note="register_failed:max_active (domain at capacity)")
            except Exception as exc:  # noqa: BLE001 — the stale reclaimer is the backstop
                logger.warning("capacity release failed for %d: %s", tid, exc)
        for dom, n_skipped in sorted(full_domains.items()):
            logger.info(
                "%s: %d of %d ticket(s) skipped, tournament at capacity (released, retry "
                "budget untouched)",
                dom or "<no domain>",
                n_skipped,
                claimed_per_domain.get(dom, 0),
            )
        # finally (panel 2026-08-05): a mid-drain exception must not strand the
        # reader's tickets in `claimed` — the stale reclaimer would recover them
        # at the cost of retry budget, which this path promises not to spend.
        released = 0
        for tid in held_for_release:
            try:
                queue.release(tid, note="paper_intake — reader routine's ticket, not materialized")
                released += 1
            except Exception as exc:  # noqa: BLE001 — reclaimer is the backstop
                logger.warning("paper_intake release failed for %d: %s", tid, exc)
        if held_for_release:
            logger.info(
                "released %d of %d paper_intake ticket(s) untouched for the reader routine",
                released,
                len(held_for_release),
            )
    return outcomes


# ── CLI ───────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--max-spawn",
        type=int,
        default=DEFAULT_MAX_SPAWN,
        help=f"Cap challengers spawned per run (default: {DEFAULT_MAX_SPAWN}).",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=DEFAULT_TOURNAMENT_ROUNDS,
        help=f"Tournament rounds per challenger (default: {DEFAULT_TOURNAMENT_ROUNDS}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print plan without claiming, registering, or enqueuing.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    # Tournament instances are looked up per-ticket via the registry
    # (see materialize_one), so main() doesn't need to instantiate them
    # here. Tests still pass `tournament=` explicitly for control.
    from sibyl.research.queue import ResearchQueue

    queue = ResearchQueue()

    if args.dry_run:
        # Dry-run uses peek (list_tickets) instead of claim_next so we
        # don't lock tickets while operators are auditing the plan.
        peek = queue.list_tickets(status="queued", kind="HYPOTHESIS", limit=args.max_spawn)
        outcomes: list[MaterializeOutcome] = []
        for ticket in peek:
            outcome = materialize_one(
                ticket,
                queue=queue,
                rounds=args.rounds,
                dry_run=True,
            )
            outcomes.append(outcome)
    else:
        outcomes = run(
            queue=queue,
            max_spawn=args.max_spawn,
            rounds=args.rounds,
            dry_run=False,
        )

    n_materialized = sum(1 for o in outcomes if not o.skipped and o.tournament_run_ticket_id)
    n_deduped = sum(1 for o in outcomes if o.deduped)
    n_skipped = sum(1 for o in outcomes if o.skipped)
    skip_reasons: dict[str, int] = {}
    for o in outcomes:
        if o.skipped and o.skip_reason:
            key = o.skip_reason.split(":", 1)[0]
            skip_reasons[key] = skip_reasons.get(key, 0) + 1

    for o in outcomes:
        if o.skipped:
            print(f"[hyp→tour] SKIP ticket={o.ticket_id} reason={o.skip_reason}")
        elif o.deduped:
            print(
                f"[hyp→tour] DEDUP ticket={o.ticket_id} "
                f"already covered by challenger={o.challenger_name!r}"
            )
        else:
            print(
                f"[hyp→tour] OK ticket={o.ticket_id} challenger={o.challenger_name!r} "
                f"tournament_run={o.tournament_run_ticket_id}"
            )

    # Final JSON summary line for cron / log aggregation
    print(
        json.dumps(
            {
                "n_processed": len(outcomes),
                "n_materialized": n_materialized,
                "n_deduped": n_deduped,
                "n_skipped": n_skipped,
                "skip_reasons": skip_reasons,
                "dry_run": args.dry_run,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
