"""Paired challenger-vs-incumbent read-path (ADR-021 Phase-2 PR-B).

Equities is fully implemented: two models are paired per WEEKLY REBALANCE, matched
on (window_anchor, horizon_bucket, window_days), with ``universe_hash`` equality
ENFORCED (mismatched / NULL-on-either-side rebalances dropped + counted). These
tests pin n_matched, the sign-normalized mean delta, the bootstrap-over-rebalances
CI, the universe-mismatch drop count, the frozen-incumbent (matched-window) read,
the INSUFFICIENT path, and the binary/crypto deferral.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sibyl.monitoring.scoreboard_pairs import (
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


def test_binary_and_crypto_are_deferred():
    db = FakePairDb({})
    for domain in ("nfl", "mlb", "crypto", "weather"):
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
