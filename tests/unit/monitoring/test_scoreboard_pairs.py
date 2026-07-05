"""Paired challenger-vs-incumbent read-path (ADR-021 Phase-2 PR-B).

Equities: two models are paired per WEEKLY REBALANCE, matched on (window_anchor,
horizon_bucket, window_days), with ``universe_hash`` equality ENFORCED
(mismatched / NULL-on-either-side rebalances dropped + counted). These tests pin
n_matched, the sign-normalized mean delta, the bootstrap-over-rebalances CI, the
universe-mismatch drop count, the frozen-incumbent (matched-window) read, the
INSUFFICIENT path, and the binary-sports/weather deferral.

Crypto: two models are paired per SETTLED CONTRACT both scored in
``validator_outcomes.jsonl``; the metric is the per-contract Brier
(lower-is-better → delta = incumbent − challenger, positive = challenger better —
the same sign as the #1174 entry gate's Δ Brier-skill).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring.scoreboard_pairs import (
    CRYPTO_LEDGER_METRIC_KIND,
    CRYPTO_METRIC_KIND,
    PairedComparison,
    PairedComparisonConfig,
    paired_comparison,
)

_HB = "252d"
_WD = 252


def _row(anchor: datetime, ic: float, uhash: str | None) -> dict[str, Any]:
    return {
        "window_anchor": anchor,
        "horizon_bucket": _HB,
        "window_days": _WD,
        "universe_hash": uhash,
        "rank_ic": ic,
        "n_observations": 480,
        "low_sample": False,
    }


class FakePairDb:
    """fetch_all_dicts dispatches the equities rows by the model_id param."""

    def __init__(self, rows_by_model: dict[str, list[dict[str, Any]]]) -> None:
        self.rows_by_model = rows_by_model

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        assert "model_performance_series" in query
        assert params is not None
        return list(self.rows_by_model.get(params[0], []))


_A = [datetime(2026, 3, 6, tzinfo=UTC) + timedelta(days=7 * i) for i in range(6)]


def test_equities_paired_matches_drops_and_mean_delta():
    challenger = [
        _row(_A[0], 0.15, "h1"),  # matched (uh equal)        delta +0.05
        _row(_A[1], 0.12, "h2"),  # matched (uh equal)        delta -0.02
        _row(_A[2], 0.20, "h3"),  # DROP: incumbent uh differs
        _row(_A[3], 0.30, "hX"),  # DROP: incumbent uh differs
        _row(_A[4], 0.25, None),  # DROP: challenger uh NULL
    ]
    incumbent = [
        _row(_A[0], 0.10, "h1"),
        _row(_A[1], 0.14, "h2"),
        _row(_A[2], 0.05, "hZ"),  # universe mismatch vs challenger h3
        _row(_A[3], 0.10, "h4"),  # universe mismatch vs challenger hX
        _row(_A[4], 0.10, "h5"),  # challenger side NULL → still a mismatch drop
        _row(_A[5], 0.99, "h6"),  # challenger has no A5 row → no pair, no drop
    ]
    db = FakePairDb({"chal": challenger, "equities_v7": incumbent})
    res = paired_comparison(
        db,
        domain="equities",
        challenger_id="chal",
        challenger_version=1,
        incumbent_id="equities_v7",
        incumbent_version=7,
        min_n=2,
        config=PairedComparisonConfig(bootstrap_n=200),
    )
    assert isinstance(res, PairedComparison)
    assert res.sufficient is True
    assert res.n_matched == 2  # only A0, A1 survive same-universe enforcement
    assert res.n_dropped_universe_mismatch == 3  # A2, A3, A4(NULL)
    assert res.mean_delta == pytest.approx((0.05 + -0.02) / 2)
    # CI bootstraps over the MATCHED REBALANCES and brackets the sample mean.
    assert res.delta_ci_low is not None and res.delta_ci_high is not None
    assert res.delta_ci_low <= res.mean_delta <= res.delta_ci_high
    assert res.match_key == ("window_anchor", "horizon_bucket", "window_days")
    assert res.higher_is_better is True
    # verdict_inputs mirrors the gate-facing fields.
    assert res.verdict_inputs["n_matched"] == 2
    assert res.verdict_inputs["sufficient"] is True


def test_equities_paired_insufficient_when_below_min_n():
    challenger = [_row(_A[0], 0.15, "h1"), _row(_A[1], 0.12, "h2")]
    incumbent = [_row(_A[0], 0.10, "h1"), _row(_A[1], 0.14, "h2")]
    db = FakePairDb({"chal": challenger, "inc": incumbent})
    res = paired_comparison(
        db,
        domain="equities",
        challenger_id="chal",
        challenger_version=1,
        incumbent_id="inc",
        incumbent_version=7,
        min_n=5,  # need 5 matched, only 2 available
    )
    assert res.sufficient is False
    assert res.low_sample is True
    assert res.n_matched == 2
    # Descriptive mean still reported, but the gate must refuse to act on it.
    assert res.mean_delta == pytest.approx((0.05 + -0.02) / 2)
    assert res.verdict_inputs["reason"] == "insufficient_matched_units"


def test_equities_paired_frozen_incumbent_uses_matched_window():
    # The incumbent has a great IC at a DIFFERENT (unmatched) rebalance; the pairing
    # must read the incumbent's IC AT THE MATCHED window_anchor, not cherry-pick.
    challenger = [_row(_A[1], 0.15, "h1")]
    incumbent = [
        _row(_A[1], 0.10, "h1"),  # the matched rebalance — this is the one to use
        _row(_A[3], 0.50, "hZ"),  # a different, better window — must be IGNORED
    ]
    db = FakePairDb({"chal": challenger, "inc": incumbent})
    res = paired_comparison(
        db,
        domain="equities",
        challenger_id="chal",
        challenger_version=1,
        incumbent_id="inc",
        incumbent_version=7,
        min_n=1,
    )
    assert res.n_matched == 1
    # delta = 0.15 − 0.10 (matched window), NOT 0.15 − 0.50.
    assert res.mean_delta == pytest.approx(0.05)


def test_equities_paired_no_overlap_is_insufficient():
    challenger = [_row(_A[0], 0.15, "h1")]
    incumbent = [_row(_A[3], 0.10, "h9")]  # disjoint rebalance
    db = FakePairDb({"chal": challenger, "inc": incumbent})
    res = paired_comparison(
        db,
        domain="equities",
        challenger_id="chal",
        challenger_version=1,
        incumbent_id="inc",
        incumbent_version=7,
        min_n=1,
    )
    assert res.n_matched == 0
    assert res.sufficient is False
    assert res.n_dropped_universe_mismatch == 0  # never paired, so not a "mismatch"


def test_equities_paired_width_ceiling_flags_low_sample():
    # Wildly dispersed per-rebalance deltas → wide delta CI → low_sample even though
    # n_matched clears min_n.
    challenger = [_row(_A[i], 0.5 if i % 2 else -0.5, f"h{i}") for i in range(4)]
    incumbent = [_row(_A[i], 0.0, f"h{i}") for i in range(4)]
    db = FakePairDb({"chal": challenger, "inc": incumbent})
    res = paired_comparison(
        db,
        domain="equities",
        challenger_id="chal",
        challenger_version=1,
        incumbent_id="inc",
        incumbent_version=7,
        min_n=2,
        config=PairedComparisonConfig(bootstrap_n=200, max_ci_halfwidth=0.05),
    )
    assert res.sufficient is True
    assert res.low_sample is True  # CI far wider than 0.05 half-width


def test_binary_sports_and_weather_are_deferred():
    db = FakePairDb({})
    for domain in ("nfl", "mlb", "weather"):
        with pytest.raises(NotImplementedError):
            paired_comparison(
                db,
                domain=domain,
                challenger_id="c",
                challenger_version=1,
                incumbent_id="i",
                incumbent_version=1,
            )


def test_unknown_domain_raises():
    db = FakePairDb({})
    with pytest.raises(ValueError):
        paired_comparison(
            db,
            domain="politics",
            challenger_id="c",
            challenger_version=1,
            incumbent_id="i",
            incumbent_version=1,
        )


# ── Crypto: per-contract Brier pairing over validator_outcomes.jsonl ─────────


def _vo_row(
    cid: str,
    model_id: str,
    prob: float,
    outcome: bool,
    *,
    domain: str = "crypto",
    settled_at: str = "2026-06-20T00:00:00+00:00",
    decided_at: str | None = None,
    legacy: bool = False,
) -> dict[str, Any]:
    row = {
        "contract_id": cid,
        "model_id": model_id,
        "domain": domain,
        "side": "yes",
        "signal_predicted_prob": prob,
        "actual_outcome_yes": outcome,
        "settled_at": settled_at,
        "decision": "approve",
    }
    # ADR-021 #24: the pairing reads yes_prob fail-closed; yes-side rows carry
    # yes_prob == signal_predicted_prob. legacy=True builds a pre-fix row
    # lacking the field (must be EXCLUDED + counted, never guessed).
    if not legacy:
        row["yes_prob"] = prob
    if decided_at is not None:
        row["decided_at"] = decided_at
    return row


def _write_outcomes(tmp_path: Path, rows: list[dict[str, Any]]) -> str:
    p = tmp_path / "validator_outcomes.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(p)


def _crypto_pair(path: str, *, min_n: int = 2) -> PairedComparison:
    return paired_comparison(
        object(),  # type: ignore[arg-type] — the crypto branch never touches the db
        domain="crypto",
        challenger_id="chal_v17",
        challenger_version=2,
        incumbent_id="crypto_v16b",
        incumbent_version=16,
        min_n=min_n,
        config=PairedComparisonConfig(bootstrap_n=200),
        outcomes_path=path,
    )


def test_crypto_paired_challenger_better(tmp_path: Path):
    rows = [
        # y=1: chal 0.8 (brier .04) vs inc 0.6 (brier .16) → delta +0.12
        _vo_row("KXBTC-A", "chal_v17", 0.8, True),
        _vo_row("KXBTC-A", "crypto_v16b", 0.6, True),
        # y=0: chal 0.2 (brier .04) vs inc 0.4 (brier .16) → delta +0.12
        _vo_row("KXBTC-B", "chal_v17", 0.2, False),
        _vo_row("KXBTC-B", "crypto_v16b", 0.4, False),
        # y=1: chal 0.7 (brier .09) vs inc 0.5 (brier .25) → delta +0.16
        _vo_row("KXBTC-C", "chal_v17", 0.7, True),
        _vo_row("KXBTC-C", "crypto_v16b", 0.5, True),
    ]
    res = _crypto_pair(_write_outcomes(tmp_path, rows), min_n=3)
    assert res.domain == "crypto"
    assert res.metric_kind == CRYPTO_METRIC_KIND == "brier"
    assert res.higher_is_better is False  # brier — the DELTA is already sign-normalized
    assert res.match_key == ("contract_id",)
    assert res.sufficient is True
    assert res.n_matched == 3
    assert res.n_dropped_universe_mismatch == 0
    assert res.mean_delta == pytest.approx((0.12 + 0.12 + 0.16) / 3)
    assert res.delta_ci_low is not None and res.delta_ci_high is not None
    assert res.delta_ci_low <= res.mean_delta <= res.delta_ci_high


def test_crypto_paired_challenger_worse(tmp_path: Path):
    rows = [
        _vo_row("KXBTC-A", "chal_v17", 0.5, True),  # brier .25
        _vo_row("KXBTC-A", "crypto_v16b", 0.9, True),  # brier .01 → delta -0.24
        _vo_row("KXBTC-B", "chal_v17", 0.6, False),  # brier .36
        _vo_row("KXBTC-B", "crypto_v16b", 0.1, False),  # brier .01 → delta -0.35
    ]
    res = _crypto_pair(_write_outcomes(tmp_path, rows), min_n=2)
    assert res.sufficient is True
    assert res.n_matched == 2
    assert res.mean_delta == pytest.approx((-0.24 + -0.35) / 2)
    assert res.mean_delta < 0  # positive would mean challenger better


def test_crypto_paired_insufficient_below_min_n(tmp_path: Path):
    rows = [
        _vo_row("KXBTC-A", "chal_v17", 0.8, True),
        _vo_row("KXBTC-A", "crypto_v16b", 0.6, True),
    ]
    res = _crypto_pair(_write_outcomes(tmp_path, rows), min_n=3)
    assert res.sufficient is False
    assert res.low_sample is True
    assert res.n_matched == 1
    # Descriptive mean still reported; the gate must refuse to act on it.
    assert res.mean_delta == pytest.approx(0.12)
    assert res.verdict_inputs["reason"] == "insufficient_matched_units"


def test_crypto_paired_only_settled_shared_contracts_pair(tmp_path: Path):
    rows = [
        # Paired.
        _vo_row("KXBTC-A", "chal_v17", 0.8, True),
        _vo_row("KXBTC-A", "crypto_v16b", 0.6, True),
        # Incumbent-only contract → no pair, no drop count.
        _vo_row("KXBTC-B", "crypto_v16b", 0.9, True),
        # Challenger-only contract → no pair, no drop count.
        _vo_row("KXBTC-C", "chal_v17", 0.7, False),
        # A third model's rows never leak into the pairing.
        _vo_row("KXBTC-A", "other_model", 0.99, True),
        # Non-crypto rows are excluded even when the model_id matches.
        _vo_row("NFLGAME-X", "chal_v17", 0.9, True, domain="nfl"),
        _vo_row("NFLGAME-X", "crypto_v16b", 0.1, True, domain="nfl"),
    ]
    res = _crypto_pair(_write_outcomes(tmp_path, rows), min_n=1)
    assert res.n_matched == 1
    assert res.n_dropped_universe_mismatch == 0
    assert res.mean_delta == pytest.approx(0.12)


def test_crypto_paired_outcome_disagreement_dropped_and_counted(tmp_path: Path):
    # Two rows disagreeing on how one contract settled cannot be paired honestly.
    rows = [
        _vo_row("KXBTC-A", "chal_v17", 0.8, True),
        _vo_row("KXBTC-A", "crypto_v16b", 0.6, False),  # conflicting settled outcome
        _vo_row("KXBTC-B", "chal_v17", 0.8, True),
        _vo_row("KXBTC-B", "crypto_v16b", 0.6, True),
    ]
    res = _crypto_pair(_write_outcomes(tmp_path, rows), min_n=1)
    assert res.n_matched == 1
    assert res.n_dropped_universe_mismatch == 1


def test_crypto_paired_duplicate_rows_last_write_wins(tmp_path: Path):
    # Chronologically-appended re-decisions collapse to the most recent row
    # (the cohort_prediction_correlation rule).
    rows = [
        _vo_row("KXBTC-A", "chal_v17", 0.1, True),  # stale — must be superseded
        _vo_row("KXBTC-A", "chal_v17", 0.8, True),
        _vo_row("KXBTC-A", "crypto_v16b", 0.6, True),
    ]
    res = _crypto_pair(_write_outcomes(tmp_path, rows), min_n=1)
    assert res.n_matched == 1
    # delta from the LATEST challenger row: .16 − .04 = +0.12 (not .16 − .81).
    assert res.mean_delta == pytest.approx(0.12)


def test_crypto_paired_missing_ledger_is_insufficient(tmp_path: Path):
    res = _crypto_pair(str(tmp_path / "nope.jsonl"), min_n=1)
    assert res.sufficient is False
    assert res.n_matched == 0


def test_crypto_paired_legacy_rows_excluded_and_counted(tmp_path: Path):
    # ADR-021 #24: rows lacking yes_prob predate the YES-prob producers; their
    # signal_predicted_prob is SIDE-RELATIVE and unscoreable — EXCLUDED + COUNTED.
    rows = [
        _vo_row("KXBTC-A", "chal_v17", 0.8, True),
        _vo_row("KXBTC-A", "crypto_v16b", 0.6, True),
        # Legacy pair — both rows lack yes_prob → 2 excluded, 0 extra matches.
        _vo_row("KXBTC-B", "chal_v17", 0.8, True, legacy=True),
        _vo_row("KXBTC-B", "crypto_v16b", 0.6, True, legacy=True),
        # Half-legacy pair — the legacy side is excluded → no match for KXBTC-C.
        _vo_row("KXBTC-C", "chal_v17", 0.8, True),
        _vo_row("KXBTC-C", "crypto_v16b", 0.6, True, legacy=True),
    ]
    res = _crypto_pair(_write_outcomes(tmp_path, rows), min_n=1)
    assert res.n_matched == 1  # only the fully-modern KXBTC-A pair scores
    assert res.n_legacy_rows_excluded == 3
    assert res.verdict_inputs["legacy_rows_excluded"] == 3
    # y=1: chal 0.8 (brier .04) vs inc 0.6 (brier .16) → delta +0.12
    assert res.mean_delta == pytest.approx(0.12)


def test_crypto_paired_scores_yes_prob_not_signal_predicted_prob(tmp_path: Path):
    # A side='no' book: signal_predicted_prob is the bet-side confidence while
    # yes_prob is the true P(YES). The pairing must score yes_prob.
    rows = [
        {
            "contract_id": "KXBTC-A",
            "model_id": "chal_v17",
            "domain": "crypto",
            "side": "no",
            "signal_predicted_prob": 0.8,  # P(bet side) — would Brier 0.64 vs y=1
            "yes_prob": 0.2,
            "actual_outcome_yes": False,
            "settled_at": "2026-06-20T00:00:00+00:00",
            "decision": "approve",
        },
        {
            "contract_id": "KXBTC-A",
            "model_id": "crypto_v16b",
            "domain": "crypto",
            "side": "no",
            "signal_predicted_prob": 0.6,
            "yes_prob": 0.4,
            "actual_outcome_yes": False,
            "settled_at": "2026-06-20T00:00:00+00:00",
            "decision": "approve",
        },
    ]
    res = _crypto_pair(_write_outcomes(tmp_path, rows), min_n=1)
    assert res.n_matched == 1
    # y=0: chal yes_prob 0.2 (brier .04) vs inc 0.4 (brier .16) → delta +0.12.
    # Scoring signal_predicted_prob would have given .36 − .64 = −0.28.
    assert res.mean_delta == pytest.approx(0.12)


# ── Self-comparison guard (in the SHARED utility, per panel) ─────────────────


def test_crypto_self_comparison_never_passes(tmp_path: Path):
    # Ledger pairing keys on model_id only → identical model_id is a self-comparison
    # regardless of version (every contract would pair against itself, Δ≡0 — a
    # guaranteed non-inferiority "pass" with zero information).
    rows = []
    for i in range(50):
        rows.append(_vo_row(f"KXBTC-C{i}", "chal_v17", 0.8, True))
    path = _write_outcomes(tmp_path, rows)
    res = paired_comparison(
        object(),  # type: ignore[arg-type]
        domain="crypto",
        challenger_id="chal_v17",
        challenger_version=2,
        incumbent_id="chal_v17",
        incumbent_version=1,  # different version — still self on the model_id key
        min_n=2,
        outcomes_path=path,
    )
    assert res.sufficient is False
    assert res.low_sample is True
    assert res.n_matched == 0
    assert res.verdict_inputs["reason"] == "self_comparison"
    # And through the graduated rule: never a PASS.
    from sibyl.autopilot.live_confirmation import (
        INSUFFICIENT,
        LiveGateConfig,
        decide_live_confirmation,
    )

    lc = decide_live_confirmation(res, LiveGateConfig(min_n=1))
    assert lc.passed is False
    assert lc.verdict == INSUFFICIENT


def test_equities_self_comparison_insufficient():
    challenger = [_row(_A[i], 0.15, f"h{i}") for i in range(6)]
    db = FakePairDb({"equities_v7": challenger})
    res = paired_comparison(
        db,
        domain="equities",
        challenger_id="equities_v7",
        challenger_version=7,
        incumbent_id="equities_v7",
        incumbent_version=7,  # identical (model_id, model_version)
        min_n=2,
    )
    assert res.sufficient is False
    assert res.n_matched == 0
    assert res.verdict_inputs["reason"] == "self_comparison"


def test_equities_same_id_different_version_is_not_self():
    # Distinct versions of one model family are DIFFERENT models in
    # model_performance_series (versioned rows) — the guard must not overtrigger.
    rows = [_row(_A[i], 0.15, f"h{i}") for i in range(4)]
    db = FakePairDb({"equities_v8": rows})
    res = paired_comparison(
        db,
        domain="equities",
        challenger_id="equities_v8",
        challenger_version=2,
        incumbent_id="equities_v8",
        incumbent_version=1,
        min_n=2,
        config=PairedComparisonConfig(bootstrap_n=200),
    )
    assert res.verdict_inputs.get("reason") != "self_comparison"


# ── Crypto OOS window (since = the trial's frozen registered_at) ─────────────

_SINCE = "2026-06-28T00:00:00+00:00"


def _oos_row(cid: str, model_id: str, prob: float, *, decided_at: str, settled_at: str):
    return _vo_row(cid, model_id, prob, True, decided_at=decided_at, settled_at=settled_at)


def _oos_rows() -> list[dict[str, Any]]:
    rows = []
    # A: decided AND settled BEFORE registration → excluded (pre-flip evidence).
    # B: decided BEFORE, settled AFTER → excluded (the panel rule: post-promotion
    #    PREDICTIONS, not just post-promotion settles).
    # C: decided AND settled AFTER → the only OOS pair.
    # D: no decided_at at all → cannot prove OOS → excluded when since is active.
    windows = {
        "A": ("2026-06-20T00:00:00+00:00", "2026-06-21T00:00:00+00:00"),
        "B": ("2026-06-27T00:00:00+00:00", "2026-06-29T00:00:00+00:00"),
        "C": ("2026-06-29T00:00:00+00:00", "2026-06-30T00:00:00+00:00"),
    }
    for key, (dec, set_) in windows.items():
        rows.append(_oos_row(f"KXBTC-{key}", "chal_v17", 0.8, decided_at=dec, settled_at=set_))
        rows.append(_oos_row(f"KXBTC-{key}", "crypto_v16b", 0.6, decided_at=dec, settled_at=set_))
    rows.append(_vo_row("KXBTC-D", "chal_v17", 0.8, True, settled_at="2026-06-30T00:00:00+00:00"))
    rows.append(
        _vo_row("KXBTC-D", "crypto_v16b", 0.6, True, settled_at="2026-06-30T00:00:00+00:00")
    )
    return rows


def _crypto_pair_since(path: str, since: Any, *, min_n: int = 1) -> PairedComparison:
    return paired_comparison(
        object(),  # type: ignore[arg-type]
        domain="crypto",
        challenger_id="chal_v17",
        challenger_version=2,
        incumbent_id="crypto_v16b",
        incumbent_version=16,
        min_n=min_n,
        config=PairedComparisonConfig(bootstrap_n=200),
        outcomes_path=path,
        since=since,
    )


def test_crypto_since_filters_to_post_registration_predictions(tmp_path: Path):
    path = _write_outcomes(tmp_path, _oos_rows())
    res = _crypto_pair_since(path, _SINCE)
    # Only C survives: decided_at AND settled_at both >= since.
    assert res.n_matched == 1
    assert res.mean_delta == pytest.approx(0.12)


def test_crypto_without_since_still_reads_everything(tmp_path: Path):
    path = _write_outcomes(tmp_path, _oos_rows())
    res = _crypto_pair_since(path, None)
    # Unfiltered API preserved for callers that need the full ledger (A, B, C, D).
    assert res.n_matched == 4


def test_crypto_since_accepts_datetime(tmp_path: Path):
    path = _write_outcomes(tmp_path, _oos_rows())
    res = _crypto_pair_since(path, datetime(2026, 6, 28, tzinfo=UTC))
    assert res.n_matched == 1


def test_crypto_since_min_n_applies_after_window_filter(tmp_path: Path):
    # 4 matched contracts exist in-ledger, but only 1 is OOS: min_n=2 must judge
    # the POST-filter count → INSUFFICIENT.
    path = _write_outcomes(tmp_path, _oos_rows())
    res = _crypto_pair_since(path, _SINCE, min_n=2)
    assert res.sufficient is False
    assert res.n_matched == 1


def test_crypto_unparseable_since_fails_closed(tmp_path: Path):
    path = _write_outcomes(tmp_path, _oos_rows())
    res = _crypto_pair_since(path, "not-a-timestamp")
    assert res.sufficient is False
    assert res.n_matched == 0
    assert res.verdict_inputs["reason"] == "invalid_since_timestamp"


def test_crypto_metric_kind_single_source_of_truth():
    """Drift guard (the #20 mislabel-bug class, crypto edition) — updated for the
    Task-2 metric split: the STAGE-1 entry gate (validator-outcomes, binary_gate)
    keys on CRYPTO_METRIC_KIND (Brier); the STAGE-2 live gate's pre-registration
    DEFAULT (``metric_kind_for_domain``) now keys on CRYPTO_LEDGER_METRIC_KIND
    (event-level RPS, the shadow-forecaster ledger) — these are DELIBERATELY
    different constants post-flip (until a later task reroutes the live-gate's
    paired read itself to match). Both must still agree on sign orientation
    (lower-is-better) or the delta convention breaks."""
    from sibyl.autopilot.live_confirmation import metric_kind_for_domain
    from sibyl.monitoring.scoreboard_pairs import _higher_is_better

    assert metric_kind_for_domain("crypto") == CRYPTO_LEDGER_METRIC_KIND == "rps"
    assert _higher_is_better(CRYPTO_METRIC_KIND) is False
    assert _higher_is_better(CRYPTO_LEDGER_METRIC_KIND) is False


def test_equities_metric_kind_single_source_of_truth():
    """Drift guard (ADR-021 #20 — the mislabel-bug class).

    The metric_kind the equities composite series is PERSISTED under, the paired
    comparison READS, and the live-gate pre-registration KEYS on must all be the
    ONE ``EQUITIES_COMPOSITE_METRIC_KIND`` constant. If they ever drift a challenger
    and the incumbent silently fail to join (n_matched=0 → INSUFFICIENT, the gate
    never confirms). This metric is the 7-source COMPOSITE rank-IC, NOT the model's
    standalone IC — so the constant is deliberately NOT the generic 'rank_ic'.
    """
    from sibyl.autopilot.live_confirmation import metric_kind_for_domain
    from sibyl.monitoring.scoreboard import persist_equities_rank_ic_point
    from sibyl.monitoring.scoreboard_metrics import EQUITIES_COMPOSITE_METRIC_KIND

    # It is its own self-documenting kind, distinct from the generic 'rank_ic'.
    assert EQUITIES_COMPOSITE_METRIC_KIND == "composite_rank_ic"

    # (1) The paired READ binds the constant as the metric_kind param (params[2]).
    seen: list[tuple[Any, ...] | None] = []

    class _CaptureReadDb:
        def fetch_all_dicts(self, query: str, params: tuple[Any, ...] | None = None):
            seen.append(params)
            return []

    paired_comparison(
        _CaptureReadDb(),
        domain="equities",
        challenger_id="chal",
        challenger_version=1,
        incumbent_id="equities_v7",
        incumbent_version=7,
        min_n=2,
    )
    assert seen, "the equities read-path should issue at least one query"
    assert all(p is not None and p[2] == EQUITIES_COMPOSITE_METRIC_KIND for p in seen)
    # #22: the read is also constrained to the PRODUCTION horizon (proxies excluded).
    from sibyl.monitoring.scoreboard_metrics import EQUITIES_GATE_HORIZON_BUCKET

    assert all(p[3] == EQUITIES_GATE_HORIZON_BUCKET for p in seen)

    # (2) The pre-registration keys on the same constant.
    assert metric_kind_for_domain("equities") == EQUITIES_COMPOSITE_METRIC_KIND

    # (3) The persist WRITES the same constant (captured INSERT params).
    captured: list[tuple[Any, ...] | None] = []

    class _CaptureWriteDb:
        def execute(self, query: str, params: tuple[Any, ...] | None = None):
            captured.append(params)

    persist_equities_rank_ic_point(
        _CaptureWriteDb(),
        model_id="equities_v7",
        model_version=7,
        rank_ic=0.1,
        n_observations=480,
        window_anchor=datetime(2026, 3, 6, tzinfo=UTC),
        horizon_bucket=_HB,
        window_days=_WD,
        universe_hash="u",
    )
    assert captured and captured[0] is not None
    assert EQUITIES_COMPOSITE_METRIC_KIND in captured[0]
    # And NOT the bare generic kind that would re-introduce the v7-mislabel read.
    assert "rank_ic" not in captured[0] or EQUITIES_COMPOSITE_METRIC_KIND in captured[0]


def test_equities_paired_excludes_proxy_horizons():
    """ADR-021 #22: the gate reads ONLY the production horizon. The 21d/63d proxy
    series (#1159, diagnostic-only) must NOT be pooled into the comparison — different
    forward horizons are different quantities. A horizon-aware fake (respecting the
    bound horizon_bucket param, like the real SQL) proves the proxy rows are excluded.
    """
    from sibyl.monitoring.scoreboard_metrics import EQUITIES_GATE_HORIZON_BUCKET

    class _HorizonAwareDb:
        def __init__(self, rows_by_model: dict[str, list[dict[str, Any]]]) -> None:
            self.rows_by_model = rows_by_model

        def fetch_all_dicts(self, query: str, params: tuple[Any, ...] | None = None):
            assert params is not None
            mid, horizon = params[0], params[3]
            return [r for r in self.rows_by_model.get(mid, []) if r["horizon_bucket"] == horizon]

    def _hrow(anchor, ic, hb, wd):  # noqa: ANN001, ANN202
        return {
            "window_anchor": anchor,
            "horizon_bucket": hb,
            "window_days": wd,
            "universe_hash": "u",
            "rank_ic": ic,
            "n_observations": 480,
            "low_sample": False,
        }

    anchors = [datetime(2026, 3, 6, tzinfo=UTC) + timedelta(days=7 * i) for i in range(3)]
    pb = EQUITIES_GATE_HORIZON_BUCKET
    # Each model has a PRODUCTION row AND a 21d PROXY row at the same anchor. The proxy
    # ICs are wildly different (would flip the verdict if pooled).
    chal = [_hrow(a, 0.15, pb, 90) for a in anchors] + [_hrow(a, -0.90, "21d", 21) for a in anchors]
    inc = [_hrow(a, 0.10, pb, 90) for a in anchors] + [_hrow(a, 0.90, "21d", 21) for a in anchors]
    db = _HorizonAwareDb({"chal": chal, "equities_v7": inc})

    res = paired_comparison(
        db,
        domain="equities",
        challenger_id="chal",
        challenger_version=1,
        incumbent_id="equities_v7",
        incumbent_version=7,
        min_n=2,
        config=PairedComparisonConfig(bootstrap_n=200),
    )
    # Only the 3 production rows pair; mean delta = +0.05. The proxy's -0.90/0.90 (delta
    # -1.80) is excluded — if it leaked in, the mean would crater negative.
    assert res.n_matched == 3
    assert res.mean_delta == pytest.approx(0.05)
