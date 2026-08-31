"""B-4: the two unit-liveness alert families coalesce on membership-free keys.

Two different defects, verified empirically against the live 6-issue flood
(issues #2044/#2043/#2034/#1987 CRITICAL, #2023/#2002/#1936 WARNING):

* CRITICAL (``unit liveness failed_units=...``) keyed on the sorted, deduped
  failed-unit SET (``_canonicalize_service_enumeration``, now folded into
  ``canonical_liveness``). Any membership churn — a unit joining or leaving
  the failing set — minted a fresh signature every audit run, so the flood's
  4 distinct sets produced 4 distinct signatures instead of 1 incident with 4
  occurrences. Before this fix, ``template_reason(CRITICAL_REASONS[0])`` was
  the set-keyed string itself:
  ``"unit liveness failed_units=openclaw-gateway.service,sibyl-nfl-props-backfill.service,sibyl-pipeline-audit.service"``
  — and each of the other three CRITICAL_REASONS below produced its OWN
  distinct variant of that string (different unit lists), never matching
  each other.

* WARNING (``unit liveness: N warning finding(s), ...``) carries no
  ``.service`` token at all, so it fell through the set-key rule entirely and
  templated via the generic volatile-token path — none of ``_UUID_RE``/
  ``_HEX_RE``/``_TIME_RE``/``_NUM_RE`` strip a timer name like
  ``sibyl-borg-restore-drill-external.timer``, so it survived intact and
  forked a fresh signature per timer. Before this fix,
  ``template_reason(WARNING_REASONS[0])`` was (lowercased, volatile numbers
  redacted, timer name intact):
  ``"unit liveness: <n> warning finding(s), <n> triggering system-scope timer sibyl-borg-restore-drill-external.timer last fired <n>h ago (threshold <n>h) user-scope timer sibyl-mlb-odds"``
  — and each of the other two WARNING_REASONS produced its OWN distinct
  variant (different timer names), never matching each other or the above.

The fix: ``canonical_liveness(reason) -> (family_key, detail) | None`` for
BOTH families, routed in ``template_reason`` BEFORE the volatile-token rules.
``family_key`` is now a FIXED wildcard per family — stable across any
membership churn — while ``detail`` carries the full membership payload
(coalescing groups, never drops). ``parse_liveness_signature`` — the
supersede sweep's inverse — returns None on a wildcard tail so it can never
mis-parse the literal ``*`` as a one-member unit set.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.monitoring.incident_reconcile import run_supersede_sweep
from sibyl.monitoring.incident_signature import (
    canonical_liveness,
    canonical_liveness_key,
    compute_signature,
    parse_liveness_signature,
    template_reason,
)

# Fixtures verbatim from the live flood: open issues #2044/#2043/#2034/#1987
# (CRITICAL) and #2023/#2002/#1936 (WARNING).
CRITICAL_REASONS = [
    "unit liveness failed_units=openclaw-gateway.service,sibyl-nfl-props-backfill.service,sibyl-pipeline-audit.service",
    "unit liveness failed_units=openclaw-gateway.service,sibyl-ingest-odds.service,sibyl-nfl-props-backfill.service,sibyl-pipeline-audit.service",
    "unit liveness failed_units=openclaw-gateway.service,sibyl-ingest-crypto-intraday.service,sibyl-nfl-props-backfill.service,sibyl-pipeline-audit.service",
    "unit liveness failed_units=sibyl-paper-ledger-soak.service",
]
WARNING_REASONS = [
    "unit liveness: 3 warning finding(s), 2 triggering system-scope timer sibyl-borg-restore-drill-external.timer last fired 40h ago (threshold 30h) user-scope timer sibyl-mlb-odds",
    "unit liveness: 2 warning finding(s), 1 triggering user-scope timer sibyl-memory-pressure.timer last fired 26h ago (threshold 24h) user-scope timer sibyl-mlb-odds-backfill-aug",
    "unit liveness: 1 warning finding(s), 1 triggering user-scope timer sibyl-mlb-odds-backfill-aug18.timer last fired 30h ago (threshold 24h)",
]


def test_all_critical_liveness_reasons_share_one_signature():
    keys = {canonical_liveness_key(r) for r in CRITICAL_REASONS}
    assert keys == {"unit liveness failed_units=*"}  # ONE incident, N occurrences


def test_all_warning_liveness_reasons_share_one_signature():
    keys = {canonical_liveness_key(r) for r in WARNING_REASONS}
    assert keys == {"unit liveness warnings=*"}


def test_membership_survives_in_payload_not_key():
    key, detail = canonical_liveness(CRITICAL_REASONS[0])
    assert key == "unit liveness failed_units=*"
    assert detail == (
        "failed_units=openclaw-gateway.service,sibyl-nfl-props-backfill.service,"
        "sibyl-pipeline-audit.service"
    )


def test_warning_detail_also_carries_its_membership_payload():
    """Same coalescing-groups-never-drops discipline for the WARNING family:
    the timer name that used to fork the signature now lives in `detail`."""
    key, detail = canonical_liveness(WARNING_REASONS[0])
    assert key == "unit liveness warnings=*"
    assert "sibyl-borg-restore-drill-external.timer" in detail
    assert "3 warning finding(s)" in detail


def test_non_liveness_reason_untouched():
    assert canonical_liveness_key("risk_breach: something") is None
    assert canonical_liveness("risk_breach: something") is None


def test_non_liveness_message_merely_mentioning_service_stays_ungated():
    """Anchored-prefix discipline preserved: a message that only MENTIONS a
    `.service` unit (never claims to be a liveness alert) must not be
    swallowed by either branch."""
    assert (
        canonical_liveness_key("watchdog restarted sibyl-executor.service after OOM kill") is None
    )


def test_supersede_parse_skips_wildcard_tails():
    # the sweep's inverse must NO-OP on the new family keys, never mis-parse '*' as a unit set
    assert parse_liveness_signature("unit_liveness|||unit liveness failed_units=*") is None


def test_wildcard_and_legacy_rows_produce_no_supersessions():
    """A legacy real-set row (written before this fix) and a new wildcard row
    (written after) sit in the same signature family: 0 supersessions, 0
    closes. The wildcard row is unparseable by design, so it can neither
    supersede the legacy row nor be superseded by it — new occurrences of the
    wildcard-keyed incident are handled by the existing occurrence/re-bump
    mechanism, not the supersede sweep (which the family-key collapse now
    obviates for anything written going forward)."""
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        {
            "id": 1,
            "signature_debug": "system|||unit liveness failed_units=a.service",
            "gh_issue_number": 11,
        },
        {
            "id": 2,
            "signature_debug": "system|||unit liveness failed_units=*",
            "gh_issue_number": 22,
        },
    ]
    assert run_supersede_sweep(store, client) == 0
    store.close.assert_not_called()
    client.close.assert_not_called()


def test_one_non_liveness_signature_byte_identical_through_compute_signature():
    """Pin a real risk_breach-style (hash, debug) pair THROUGH
    compute_signature — the liveness routing change in `template_reason` must
    not perturb anything for a message that was never a liveness alert."""
    h, dbg = compute_signature("risk_breach", "crypto", "kraken", "drawdown -8.1% (equity: $92000)")
    assert dbg == "risk_breach|crypto|kraken|drawdown <n> (equity: $<n>)"
    assert h == "0ad74ee5e90bb7821c8c1e3ae818b1a733e90412"


def test_critical_family_now_ignores_membership_end_to_end_via_template_reason():
    """The four live-flood CRITICAL reasons, run through the actual
    template_reason entrypoint (not just canonical_liveness_key), all collapse
    to the identical templated string — this is what compute_signature hashes,
    so it is what makes them ONE incident."""
    templated = {template_reason(r) for r in CRITICAL_REASONS}
    assert templated == {"unit liveness failed_units=*"}


def test_warning_family_now_ignores_membership_end_to_end_via_template_reason():
    templated = {template_reason(r) for r in WARNING_REASONS}
    assert templated == {"unit liveness warnings=*"}
