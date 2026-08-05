"""Ledger-backed crypto paired comparison, keyed ``(model_id, model_version)``.

Phase 1 shadow-forecaster (#1198 Task 5): the shadow forecaster accrues its
predictions in ``alpha_event_ledger`` under a SECOND ``(model_id,
model_version)`` identity, with PERFECT same-tick pairing vs production (both
score the identical context). ``crypto_paired_comparison_ledger`` is the reader
that pairs those two identities directly off the ledger — unlike
``paired_comparison(domain="crypto")`` (the JSONL-backed reader above it in the
module), which keys on ``model_id`` ALONE and therefore cannot discriminate two
versions of one model_id lineage.

These tests pin: correct pairing (challenger-only / incumbent-only events
excluded from both sides and counted), the RPS delta sign convention (positive
= challenger better), the self-comparison refusal on the FULL
``(model_id, model_version)`` tuple, empty-window → ``None`` (never a
fabricated comparison), version discrimination (the whole point vs the JSONL
path), and that the returned shape is the SAME ``PairedComparison`` the rest of
the module returns (so a follow-up gate can swap sources transparently).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from sibyl.monitoring.scoreboard_metrics import ranked_probability_score
from sibyl.monitoring.scoreboard_pairs import (
    CRYPTO_LEDGER_METRIC_KIND,
    NUMERICAL_IDENTITY_REASON,
    SELF_COMPARISON_REASON,
    PairedComparison,
    PairedComparisonConfig,
    crypto_paired_comparison_ledger,
)

_T0 = datetime(2026, 6, 1, tzinfo=UTC)


class FakeLedgerDb:
    """``fetch_all_dicts`` dispatches ledger rows by the ``(model_id,
    model_version)`` params — the whole point being that two versions of one
    model_id are DISTINCT keys, unlike the JSONL path's model_id-only dispatch
    (``FakePairDb`` in ``test_scoreboard_pairs.py``).

    Also simulates the ``since`` OOS predicate (Task 1, #1198 gate-wiring) —
    and crucially models its TWO-LEVEL SQL structure faithfully (the T1
    round-2 fix), NOT as a single uniform row filter (which would silently
    reproduce the very bug the fix closes):

    * the event-ticker SUBQUERY whitelists an event only when it has >=1
      SETTLED row that is OOS on BOTH bounds (``settled_at IS NOT NULL AND
      predicted_at >= since AND settled_at >= since``);
    * the OUTER fetch then returns that event's rows filtered ONLY on
      ``predicted_at >= since`` — so still-OPEN brackets (``settled_at IS
      NULL``) are KEPT, exactly as a real Postgres outer WHERE (which carries
      no ``settled_at`` bound) would keep them. Keeping the open rows is what
      lets the completeness gate reject an incomplete partition instead of
      scoring its settled subset prematurely.

    ``since`` is recovered from ``params[2]`` (the outer ``predicted_at``
    bind); the query text is captured in ``self.queries`` so a test can also
    assert the exact SQL shape (fragment present/absent, param count).
    """

    def __init__(self, rows_by_identity: dict[tuple[str, int], list[dict[str, Any]]]) -> None:
        self.rows_by_identity = rows_by_identity
        self.calls: list[tuple[Any, ...]] = []
        self.queries: list[str] = []

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        assert "alpha_event_ledger" in query
        assert params is not None
        self.calls.append(params)
        self.queries.append(query)
        model_id, model_version = params[0], params[1]
        rows = list(self.rows_by_identity.get((model_id, int(model_version)), []))
        if "predicted_at >=" in query:
            since = params[2]
            # SUBQUERY: whitelist events with a SETTLED row OOS on both bounds.
            whitelist = {
                r.get("scalar_bracket_event_id")
                for r in rows
                if r.get("settled_at") is not None
                and r.get("predicted_at") is not None
                and r["predicted_at"] >= since
                and r["settled_at"] >= since
            }
            # OUTER: predicted_at bound ONLY (open brackets kept), event in the
            # whitelist. No settled_at bound here — that is the whole fix.
            rows = [
                r
                for r in rows
                if r.get("predicted_at") is not None
                and r["predicted_at"] >= since
                and r.get("scalar_bracket_event_id") in whitelist
            ]
        return rows


def _bracket(
    eid,
    cid,
    prob,
    outcome,
    floor,
    cap,
    *,
    predicted_at=_T0,
    settled_at=_T0,
    market_price_cents=None,
):
    return {
        "scalar_bracket_event_id": eid,
        "contract_id": cid,
        "predicted_prob": prob,
        "outcome": outcome,
        "floor_strike": floor,
        "cap_strike": cap,
        "predicted_at": predicted_at,
        "settled_at": settled_at,
        "market_price_cents": market_price_cents,
    }


def _event(
    eid,
    *,
    probs=(0.2, 0.5, 0.3),
    realized=1,
    market_price_cents=None,
    predicted_at=_T0,
    settled_at=_T0,
):
    # 3 ordered brackets: less[None,100], between[100,110], greater[110,None].
    # ``market_price_cents`` is a placeholder/provenance column carried by the
    # SELECT (see _CRYPTO_LEDGER_PAIR_SELECT) but never read by
    # _crypto_ledger_scoreable_events's RPS computation — accept either a
    # single value (broadcast to all 3 brackets) or a per-bracket sequence so
    # callers can independently vary it per test (see
    # test_rps_gate_metric_is_price_independent).
    edges = [(None, 100.0), (100.0, 110.0), (110.0, None)]
    if market_price_cents is None:
        mkt = [None, None, None]
    elif isinstance(market_price_cents, (list, tuple)):
        mkt = list(market_price_cents)
    else:
        mkt = [market_price_cents] * 3
    return [
        _bracket(
            eid,
            f"{eid}-{i}",
            probs[i],
            (i == realized),
            edges[i][0],
            edges[i][1],
            market_price_cents=mkt[i],
            predicted_at=predicted_at,
            settled_at=settled_at,
        )
        for i in range(3)
    ]


def _pair(
    rows_by_identity: dict[tuple[str, int], list[dict[str, Any]]],
    *,
    challenger: tuple[str, int] = ("chal", 2),
    incumbent: tuple[str, int] = ("crypto_v14", 1),
    window_days: int = 7,
    min_n: int = 1,
    config: PairedComparisonConfig | None = None,
    since: datetime | None = None,
    db: FakeLedgerDb | None = None,
) -> PairedComparison | None:
    return crypto_paired_comparison_ledger(
        db if db is not None else FakeLedgerDb(rows_by_identity),
        challenger=challenger,
        incumbent=incumbent,
        window_days=window_days,
        since=since,
        min_n=min_n,
        config=config,
    )


# ── (a) correct pairing: challenger-only / incumbent-only events excluded ────


def test_correct_pairing_excludes_unpaired_events():
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    # Distinct probs per identity (2026-08-05): identical fixtures now hit the
    # #35 numerical-identity refusal, which is its own test — pairing mechanics
    # need genuinely different forecasts.
    rows_by_identity = {
        chal_id: _event("E1", probs=(0.1, 0.6, 0.3)) + _event("E2"),  # E2 chal-only
        inc_id: _event("E1", probs=(0.3, 0.4, 0.3)) + _event("E3"),  # E3 inc-only
    }
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1)
    assert isinstance(res, PairedComparison)
    assert res.sufficient is True
    assert res.n_matched == 1  # only E1 is scored on BOTH sides
    assert res.n_dropped_universe_mismatch == 2  # E2 (chal-only) + E3 (inc-only)
    assert res.verdict_inputs["n_challenger_only_events"] == 1
    assert res.verdict_inputs["n_incumbent_only_events"] == 1
    assert res.mean_delta is not None


def test_uncalibrated_partition_unpairs_the_event():
    # P0b Σp firewall in the gate's data path: if ONE identity's partition for an
    # event is un-normalized (Σp≉1), that event is absent from its scored set, so
    # the intersection-pairing UNPAIRS it (never half-scored). This preserves the
    # paired symmetry for free — an event uncalibrated for EITHER side is dropped
    # from the pair, not scored on the coherent side alone.
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    rows_by_identity = {
        # Challenger's E1 sums to 1.65 (un-normalized) → dropped for challenger.
        chal_id: _event("E1", probs=(0.85, 0.5, 0.3)) + _event("E2", probs=(0.1, 0.6, 0.3)),
        inc_id: _event("E1") + _event("E2"),  # incumbent's E1 is coherent (Σ=1.0)
    }
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1)
    assert isinstance(res, PairedComparison)
    assert res.n_matched == 1  # only E2 pairs; E1 uncalibrated for challenger
    assert res.n_dropped_universe_mismatch == 1  # E1 becomes incumbent-only
    assert res.verdict_inputs["n_incumbent_only_events"] == 1


def test_incomplete_bracket_set_excluded_from_pairing():
    # Incumbent's E1 has an unsettled bracket (outcome=None) — an INCOMPLETE
    # partition per compute_scalar_bracket_scoreboard's own gate — so it must
    # NOT be treated as a scoreable, pairable event even though the event id
    # exists on both sides.
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    inc_rows = _event("E1")
    inc_rows[2]["outcome"] = None
    rows_by_identity = {chal_id: _event("E1"), inc_id: inc_rows}
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1)
    assert res.n_matched == 0
    assert res.sufficient is False
    assert res.mean_delta is None  # no fabricated delta from zero pairs
    assert res.verdict_inputs["n_challenger_only_events"] == 1
    assert res.verdict_inputs["n_incumbent_only_events"] == 0


# ── (b) RPS delta sign: challenger obviously sharper on the realized bracket ─


def test_rps_delta_sign_favors_sharper_challenger():
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    # Challenger puts most mass on the realized (index-1) bracket; incumbent is
    # nearly uniform. Challenger's RPS must be LOWER (better).
    chal_probs = (0.05, 0.90, 0.05)
    inc_probs = (0.34, 0.33, 0.33)
    rows_by_identity = {
        chal_id: _event("E1", probs=chal_probs, realized=1),
        inc_id: _event("E1", probs=inc_probs, realized=1),
    }
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1)
    assert res.sufficient is True
    assert res.n_matched == 1
    assert res.metric_kind == CRYPTO_LEDGER_METRIC_KIND
    assert res.higher_is_better is False

    chal_rps = ranked_probability_score(chal_probs, 1)
    inc_rps = ranked_probability_score(inc_probs, 1)
    assert chal_rps < inc_rps  # challenger really is sharper (lower RPS = better)
    # Sign convention: positive mean_delta = challenger better = incumbent − challenger.
    assert res.mean_delta == pytest.approx(inc_rps - chal_rps)
    assert res.mean_delta > 0


# ── (c) self-comparison refusal (identical (model_id, model_version)) ───────


def test_self_comparison_refused_on_full_identity_tuple():
    identity = ("crypto_v14", 3)
    rows_by_identity = {identity: _event("E1") + _event("E2") + _event("E3")}
    res = _pair(rows_by_identity, challenger=identity, incumbent=identity, min_n=1)
    assert res.sufficient is False
    assert res.low_sample is True
    assert res.n_matched == 0
    assert res.verdict_inputs["reason"] == SELF_COMPARISON_REASON


# ── (d) empty window → None (never a fabricated comparison) ─────────────────


def test_empty_window_returns_none():
    res = _pair({}, min_n=1)
    assert res is None


def test_empty_window_still_none_regardless_of_window_days():
    res = _pair({}, window_days=365, min_n=1)
    assert res is None


# ── (e) version discrimination — the whole point vs the JSONL path ──────────


def test_same_model_id_different_versions_are_distinct_identities():
    # Both challenger and incumbent share model_id "crypto_v14" but at DIFFERENT
    # versions — the ledger reader must treat them as separate identities and
    # actually pair their events (not refuse as self-comparison, unlike the
    # JSONL-backed paired_comparison(domain="crypto") which keys on model_id
    # alone and WOULD refuse this).
    chal_id, inc_id = ("crypto_v14", 2), ("crypto_v14", 1)
    rows_by_identity = {
        chal_id: _event("E1", probs=(0.1, 0.8, 0.1), realized=1),
        inc_id: _event("E1", probs=(0.3, 0.4, 0.3), realized=1),
    }
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1)
    assert res.sufficient is True
    assert res.n_matched == 1
    assert res.verdict_inputs.get("reason") != SELF_COMPARISON_REASON
    assert res.challenger_id == "crypto_v14"
    assert res.incumbent_id == "crypto_v14"
    assert res.challenger_version == 2
    assert res.incumbent_version == 1


def test_dispatch_keys_on_full_identity_tuple_not_model_id_alone():
    # A FakeLedgerDb keyed by (model_id, version) proves the query params
    # actually carry the version — if the reader dispatched on model_id alone,
    # this fake would be unable to distinguish the two rows sets at all.
    db = FakeLedgerDb(
        {
            ("crypto_v14", 2): _event("E1", probs=(0.1, 0.8, 0.1), realized=1),
            ("crypto_v14", 1): _event("E1", probs=(0.3, 0.4, 0.3), realized=1),
        }
    )
    res = crypto_paired_comparison_ledger(
        db,
        challenger=("crypto_v14", 2),
        incumbent=("crypto_v14", 1),
        window_days=7,
        min_n=1,
    )
    assert res is not None
    assert res.n_matched == 1
    # Both queries carried the respective version as params[1].
    versions_seen = {c[1] for c in db.calls}
    assert versions_seen == {1, 2}


# ── (f) result shape matches paired_comparison's (the gate-consumed fields) ─


def test_result_shape_matches_paired_comparison():
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    rows_by_identity = {
        chal_id: _event("E1", probs=(0.1, 0.8, 0.1), realized=1)
        + _event("E2", probs=(0.1, 0.8, 0.1), realized=1),
        inc_id: _event("E1", probs=(0.3, 0.4, 0.3), realized=1)
        + _event("E2", probs=(0.3, 0.4, 0.3), realized=1),
    }
    res = _pair(
        rows_by_identity,
        challenger=chal_id,
        incumbent=inc_id,
        min_n=1,
        config=PairedComparisonConfig(bootstrap_n=200),
    )
    assert isinstance(res, PairedComparison)
    # The exact fields the live-confirmation gate reads off a PairedComparison.
    assert res.domain == "crypto"
    assert res.metric_kind == CRYPTO_LEDGER_METRIC_KIND
    assert res.higher_is_better is False
    assert res.challenger_id == "chal"
    assert res.challenger_version == 2
    assert res.incumbent_id == "crypto_v14"
    assert res.incumbent_version == 1
    assert res.match_key == ("scalar_bracket_event_id",)
    assert res.n_matched == 2
    assert res.n_dropped_universe_mismatch == 0
    assert res.mean_delta is not None
    assert res.delta_ci_low is not None and res.delta_ci_high is not None
    assert res.delta_ci_low <= res.mean_delta <= res.delta_ci_high
    assert res.low_sample is False
    assert res.sufficient is True
    assert res.min_n == 1
    assert res.verdict_inputs["source"] == "alpha_ledger"
    # to_dict() round-trips the same shape every other PairedComparison uses.
    d = res.to_dict()
    assert d["n_matched"] == 2
    assert d["mean_delta"] == pytest.approx(res.mean_delta)


# ── Fix wave (T5 round 2): bracket-composition parity ───────────────────────


def test_bracket_composition_mismatch_drops_pair():
    # Fail-soft asymmetry: ShadowForecaster.observe() fails soft PER CONTRACT,
    # so identity B can realistically record only {c0, c1} of an event whose
    # full partition is {c0, c1, c2} — and STILL pass the completeness gate on
    # its own (M=2, exactly one YES among its recorded brackets, no NULLs).
    # RPS over different M is not comparable → the pair must be DROPPED and
    # counted, contributing to NEITHER side's RPS.
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    full = _event("E1", probs=(0.2, 0.5, 0.3), realized=1)  # {E1-0, E1-1, E1-2}
    partial = [
        r for r in _event("E1", probs=(0.3, 0.7, 0.0), realized=1) if r["contract_id"] != "E1-2"
    ]
    # Sanity: the partial set is complete ON ITS OWN TERMS (one YES, no NULLs).
    assert len(partial) == 2
    assert sum(1 for r in partial if r["outcome"]) == 1
    rows_by_identity = {chal_id: full, inc_id: partial}
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1)
    assert res is not None  # data exists on both sides — not an empty window
    assert res.n_matched == 0  # the mismatched event pairs on NEITHER side
    assert res.sufficient is False
    assert res.mean_delta is None  # no fabricated delta from a dropped pair
    assert res.n_dropped_universe_mismatch == 1
    assert res.verdict_inputs["n_bracket_composition_mismatch"] == 1
    # It is NOT a one-sided event — both sides scored it; composition differed.
    assert res.verdict_inputs["n_challenger_only_events"] == 0
    assert res.verdict_inputs["n_incumbent_only_events"] == 0


def test_identical_bracket_sets_still_pair():
    # The composition guard must not overtrigger: identical bracket sets pair
    # exactly as before (regression lock on the pre-fix behavior).
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    rows_by_identity = {
        chal_id: _event("E1", probs=(0.1, 0.8, 0.1), realized=1),
        inc_id: _event("E1", probs=(0.3, 0.4, 0.3), realized=1),
    }
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1)
    assert res.sufficient is True
    assert res.n_matched == 1
    assert res.n_dropped_universe_mismatch == 0
    assert res.verdict_inputs["n_bracket_composition_mismatch"] == 0
    assert res.mean_delta > 0


def test_composition_mismatch_counts_alongside_one_sided_events():
    # Mixed drop reasons aggregate into n_dropped_universe_mismatch while the
    # per-reason split stays readable in verdict_inputs.
    # partial_e2 keeps its two remaining brackets summing to ~1 (the dropped
    # bracket carried ~0 mass) so it PASSES the Σp firewall and reaches the
    # composition check — isolating the composition-mismatch reason from the
    # un-calibrated-partition reason (an un-normalized partial would instead be
    # firewalled and counted as one-sided).
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    partial_e2 = [
        r for r in _event("E2", probs=(0.3, 0.7, 0.0), realized=1) if r["contract_id"] != "E2-2"
    ]
    rows_by_identity = {
        chal_id: _event("E1", probs=(0.1, 0.6, 0.3)) + _event("E2") + _event("E3"),  # E3 chal-only
        inc_id: _event("E1") + partial_e2,  # E2 composition-mismatched
    }
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1)
    assert res.n_matched == 1  # only E1 pairs
    assert res.n_dropped_universe_mismatch == 2  # E2 (composition) + E3 (one-sided)
    assert res.verdict_inputs["n_bracket_composition_mismatch"] == 1
    assert res.verdict_inputs["n_challenger_only_events"] == 1
    assert res.verdict_inputs["n_incumbent_only_events"] == 0


def test_self_comparison_refusal_carries_source_stamp():
    # A future consumer keying off verdict_inputs["source"] must classify a
    # self-comparison refusal as an alpha_ledger result too.
    identity = ("crypto_v14", 3)
    res = _pair({identity: _event("E1")}, challenger=identity, incumbent=identity, min_n=1)
    assert res.sufficient is False
    assert res.verdict_inputs["reason"] == SELF_COMPARISON_REASON
    assert res.verdict_inputs["source"] == "alpha_ledger"


def test_insufficient_below_min_n_still_reports_descriptive_delta():
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    rows_by_identity = {
        chal_id: _event("E1", probs=(0.1, 0.8, 0.1), realized=1),
        inc_id: _event("E1", probs=(0.3, 0.4, 0.3), realized=1),
    }
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=5)
    assert res is not None
    assert res.sufficient is False
    assert res.low_sample is True
    assert res.n_matched == 1
    assert res.mean_delta is not None  # descriptive, not hidden
    assert res.verdict_inputs["reason"] == "insufficient_matched_units"


# ── Price-independence regression (rejected-CRITICAL, permanently refuted) ──
#
# Panel review: Mistral flagged the ``market_price_cents=50`` placeholder
# used in fake/test ledger rows as potentially "starving" this gate — i.e.
# that the RPS comparison is secretly sensitive to what price got recorded
# alongside a prediction. It is not: ``_crypto_ledger_scoreable_events``
# (the function this reader scores every partition through) computes RPS
# from ``predicted_prob``/``outcome`` alone — ``market_price_cents`` is
# selected by ``_CRYPTO_LEDGER_PAIR_SELECT`` for provenance only and is
# never referenced by the scoring path. This test locks that fact down
# permanently: running the IDENTICAL paired comparison once with every row's
# ``market_price_cents`` pinned at the historical 50c placeholder, and once
# with varied "real" per-bracket prices, must produce byte-identical
# n_matched / mean_delta / CI / per-event RPS outcomes.


def test_rps_gate_metric_is_price_independent():
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    chal_probs_e1, inc_probs_e1 = (0.05, 0.90, 0.05), (0.34, 0.33, 0.33)
    chal_probs_e2, inc_probs_e2 = (0.60, 0.30, 0.10), (0.20, 0.30, 0.50)

    def _rows(market_price_cents: int | list[int]) -> dict[tuple[str, int], list[dict[str, Any]]]:
        return {
            chal_id: (
                _event("E1", probs=chal_probs_e1, realized=1, market_price_cents=market_price_cents)
                + _event(
                    "E2", probs=chal_probs_e2, realized=0, market_price_cents=market_price_cents
                )
            ),
            inc_id: (
                _event("E1", probs=inc_probs_e1, realized=1, market_price_cents=market_price_cents)
                + _event(
                    "E2", probs=inc_probs_e2, realized=0, market_price_cents=market_price_cents
                )
            ),
        }

    res_placeholder = _pair(_rows(50), challenger=chal_id, incumbent=inc_id, min_n=1)
    res_real_prices = _pair(_rows([12, 58, 91]), challenger=chal_id, incumbent=inc_id, min_n=1)

    assert res_placeholder is not None
    assert res_real_prices is not None
    assert res_placeholder.n_matched == res_real_prices.n_matched == 2
    assert res_placeholder.sufficient == res_real_prices.sufficient is True
    assert res_placeholder.mean_delta == pytest.approx(res_real_prices.mean_delta)
    assert res_placeholder.delta_ci_low == pytest.approx(res_real_prices.delta_ci_low)
    assert res_placeholder.delta_ci_high == pytest.approx(res_real_prices.delta_ci_high)

    # And each identity's per-event RPS matches independently of the price
    # attached to the rows it was computed from.
    chal_rps_e1 = ranked_probability_score(chal_probs_e1, 1)
    inc_rps_e1 = ranked_probability_score(inc_probs_e1, 1)
    chal_rps_e2 = ranked_probability_score(chal_probs_e2, 0)
    inc_rps_e2 = ranked_probability_score(inc_probs_e2, 0)
    expected_mean_delta = ((inc_rps_e1 - chal_rps_e1) + (inc_rps_e2 - chal_rps_e2)) / 2
    assert res_placeholder.mean_delta == pytest.approx(expected_mean_delta)
    assert res_real_prices.mean_delta == pytest.approx(expected_mean_delta)


# ── (g) `since` OOS filter (Task 1, #1198 gate-wiring) ──────────────────────
#
# The live-promotion gate must never confirm on an incumbent forecast MADE
# before trial registration — even if it happens to SETTLE after. So `since`
# filters on BOTH `predicted_at >= since` (primary) AND `settled_at >= since`
# (defensive), applied per-identity to BOTH ledger queries.

_SINCE = datetime(2026, 6, 15, tzinfo=UTC)
_BEFORE = datetime(2026, 6, 1, tzinfo=UTC)
_AFTER = datetime(2026, 6, 20, tzinfo=UTC)


def test_since_drops_predicted_before_even_if_settled_after():
    # THE critical OOS case: incumbent's E1 was PREDICTED pre-registration
    # but happened to SETTLE post-registration. It must be dropped in full —
    # not partially credited via the settle-time-only check.
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    rows_by_identity = {
        chal_id: _event("E1", predicted_at=_AFTER, settled_at=_AFTER),
        inc_id: _event("E1", predicted_at=_BEFORE, settled_at=_AFTER),
    }
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1, since=_SINCE)
    assert res is not None  # data exists on both sides pre-filter — not an empty window
    assert res.n_matched == 0  # incumbent's E1 is entirely filtered -> one-sided
    assert res.verdict_inputs["n_challenger_only_events"] == 1
    assert res.verdict_inputs["n_incumbent_only_events"] == 0
    assert res.mean_delta is None  # no fabricated delta from a dropped pair


def test_since_drops_settled_before():
    # The defensive bound: even a post-registration PREDICTION doesn't count
    # if it somehow settled before the registration timestamp.
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    rows_by_identity = {
        chal_id: _event("E1", predicted_at=_AFTER, settled_at=_BEFORE),
        inc_id: _event("E1", predicted_at=_AFTER, settled_at=_AFTER),
    }
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1, since=_SINCE)
    assert res is not None
    assert res.n_matched == 0  # challenger's E1 is entirely filtered -> one-sided
    assert res.verdict_inputs["n_challenger_only_events"] == 0
    assert res.verdict_inputs["n_incumbent_only_events"] == 1
    assert res.mean_delta is None


def test_since_none_reproduces_todays_behavior():
    # Regression lock: passing ``since=None`` (the default) must be
    # byte-identical to the pre-``since`` implementation — same SQL text
    # (the ``predicted_at >=`` fragment absent), same 5-positional-param
    # shape, same pairing result as the un-filtered baseline test.
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    rows_by_identity = {
        chal_id: _event("E1", probs=(0.1, 0.6, 0.3)) + _event("E2"),  # E2 chal-only
        inc_id: _event("E1", probs=(0.3, 0.4, 0.3)) + _event("E3"),  # E3 inc-only
    }
    db = FakeLedgerDb(rows_by_identity)
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1, since=None, db=db)
    assert isinstance(res, PairedComparison)
    assert res.sufficient is True
    assert res.n_matched == 1
    assert res.n_dropped_universe_mismatch == 2
    assert res.verdict_inputs["n_challenger_only_events"] == 1
    assert res.verdict_inputs["n_incumbent_only_events"] == 1
    assert res.mean_delta is not None
    assert len(db.calls) == 2
    for params in db.calls:
        assert len(params) == 5
    for query in db.queries:
        assert "predicted_at >=" not in query


def test_event_pairs_only_when_both_identities_are_oos_on_both_legs():
    # One identity OOS-clean, the other violating `predicted_at` -> the event
    # must NOT pair even though both sides nominally scored "E1".
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    rows_by_identity = {
        chal_id: _event("E1", predicted_at=_AFTER, settled_at=_AFTER),  # OOS-clean
        inc_id: _event("E1", predicted_at=_BEFORE, settled_at=_AFTER),  # violates predicted_at
    }
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1, since=_SINCE)
    assert res.n_matched == 0
    assert res.verdict_inputs["n_challenger_only_events"] == 1
    assert res.verdict_inputs["n_incumbent_only_events"] == 0

    # Symmetric check: both OOS-clean -> pairs normally (the filter doesn't
    # overtrigger when both legs are actually in-window).
    rows_by_identity_clean = {
        chal_id: _event("E1", predicted_at=_AFTER, settled_at=_AFTER),
        inc_id: _event("E1", predicted_at=_AFTER, settled_at=_AFTER),
    }
    res_clean = _pair(
        rows_by_identity_clean, challenger=chal_id, incumbent=inc_id, min_n=1, since=_SINCE
    )
    assert res_clean.n_matched == 1
    assert res_clean.mean_delta == pytest.approx(0.0)


def test_since_keeps_open_brackets_so_incomplete_partition_is_rejected():
    # REVIEWER'S CRITICAL (T1 round 2): the OOS ``since`` filter must NOT drop
    # still-OPEN brackets from the OUTER fetch. A 3-bracket event where ONE
    # bracket is still open (settled_at=None, outcome=None) but ALL were
    # forecast post-registration is INCOMPLETE — the completeness gate in
    # ``_crypto_ledger_scoreable_events`` needs to SEE the open bracket (its
    # NULL outcome triggers rejection). If the outer WHERE carried
    # ``settled_at >= since`` it would drop the open row (``NULL >= since`` is
    # unknown → excluded), the event would shrink to its 2 settled brackets,
    # look complete, and be scored PREMATURELY on incomplete evidence — and
    # since both identities see the same settlement state same-tick, both
    # shrink to the same 2-of-3 set, the composition guard passes, and they
    # pair on corrupt evidence on the MANDATORY promotion gate.
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)

    def _mixed_event():
        # 3 brackets, all forecast post-registration; bracket index 2 is still
        # OPEN (unsettled, outcome unknown).
        rows = _event(
            "E1", probs=(0.2, 0.5, 0.3), realized=1, predicted_at=_AFTER, settled_at=_AFTER
        )
        rows[2]["settled_at"] = None
        rows[2]["outcome"] = None
        return rows

    rows_by_identity = {chal_id: _mixed_event(), inc_id: _mixed_event()}
    res = _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1, since=_SINCE)
    # Both identities have rows post-filter (2 settled + 1 open each) → not an
    # empty window, but the partition is INCOMPLETE → NOT scored, never paired.
    assert res is not None
    assert res.n_matched == 0
    assert res.sufficient is False
    assert res.mean_delta is None  # no fabricated delta from a premature score


def test_since_params_bound_in_both_outer_and_subquery():
    # ASYMMETRIC binding (T1 round-2 fix): the OUTER WHERE carries the
    # predicted_at bound ONLY (no settled_at — it must keep open brackets so
    # the completeness gate works), while the SUBQUERY carries BOTH bounds. So
    # ``since`` appears 3x per call (1 outer predicted_at + 2 subquery), and
    # predicted_at>= appears twice, settled_at>= twice (subquery cutoff +
    # subquery since; the outer has NO settled_at bound).
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    rows_by_identity = {
        chal_id: _event("E1", predicted_at=_AFTER, settled_at=_AFTER),
        inc_id: _event("E1", predicted_at=_AFTER, settled_at=_AFTER),
    }
    db = FakeLedgerDb(rows_by_identity)
    _pair(rows_by_identity, challenger=chal_id, incumbent=inc_id, min_n=1, since=_SINCE, db=db)
    assert len(db.calls) == 2  # one query per identity
    for params in db.calls:
        assert params.count(_SINCE) == 3  # 1 outer predicted_at + 2 subquery
        assert len(params) == 8  # 5 baseline + 3 since binds
    for query in db.queries:
        assert query.count("predicted_at >=") == 2  # outer + subquery
        assert query.count("settled_at >=") == 2  # subquery cutoff + subquery since (NOT outer)


def test_since_independent_of_window_days_bound():
    # ``window_days`` stays an independent bound — both apply simultaneously
    # when both are present (the stricter of the two wins per-row).
    chal_id, inc_id = ("chal", 2), ("crypto_v14", 1)
    rows_by_identity = {
        chal_id: _event("E1", predicted_at=_AFTER, settled_at=_AFTER),
        inc_id: _event("E1", predicted_at=_AFTER, settled_at=_AFTER),
    }
    res = _pair(
        rows_by_identity,
        challenger=chal_id,
        incumbent=inc_id,
        min_n=1,
        since=_SINCE,
        window_days=3650,
    )
    assert res is not None
    assert res.n_matched == 1


# ── #35 (2026-08-05): numerical-identity guard — two labels, one forecast ────


def test_identical_ladders_refused_not_passed():
    """The live #35 case: with v18 off both identities emit the SAME lognormal
    ladder — Δ≡0 at any n auto-passes non-inferiority. Must refuse."""
    rows_chal = []
    rows_inc = []
    for i in range(6):
        rows_chal += _event(f"EV{i}", probs=(0.2, 0.5, 0.3))
        rows_inc += _event(f"EV{i}", probs=(0.2, 0.5, 0.3))
    res = _pair({("chal", 2): rows_chal, ("crypto_v14", 1): rows_inc}, min_n=3)
    assert res is not None
    assert not res.sufficient
    assert res.verdict_inputs["reason"] == NUMERICAL_IDENTITY_REASON
    assert res.verdict_inputs["max_abs_delta"] == 0.0
    assert res.verdict_inputs["zero_fraction"] == 1.0  # the #35 vacuity signature
    assert res.verdict_inputs["source"] == "alpha_ledger"
    assert res.n_matched == 6  # it DID pair — pairing isn't the problem


def test_sub_epsilon_residual_still_refused():
    """The observed vacuous residual (per-artifact vol fallback) is ≤~2e-6 —
    orders below any genuine model difference. Still a refusal."""
    rows_chal = []
    rows_inc = []
    for i in range(6):
        rows_chal += _event(f"EV{i}", probs=(0.2, 0.5, 0.3))
        rows_inc += _event(f"EV{i}", probs=(0.2000001, 0.4999999, 0.3))
    res = _pair({("chal", 2): rows_chal, ("crypto_v14", 1): rows_inc}, min_n=3)
    assert res is not None and not res.sufficient
    assert res.verdict_inputs["reason"] == NUMERICAL_IDENTITY_REASON
    assert 0 < res.verdict_inputs["max_abs_delta"] < 1e-4
    assert res.verdict_inputs["zero_fraction"] < 1.0  # residual, not pure vacuity


def test_genuine_difference_passes_the_guard():
    rows_chal = []
    rows_inc = []
    for i in range(6):
        rows_chal += _event(f"EV{i}", probs=(0.1, 0.6, 0.3))
        rows_inc += _event(f"EV{i}", probs=(0.3, 0.4, 0.3))
    res = _pair({("chal", 2): rows_chal, ("crypto_v14", 1): rows_inc}, min_n=3)
    assert res is not None and res.sufficient
    assert res.verdict_inputs.get("reason") != NUMERICAL_IDENTITY_REASON
