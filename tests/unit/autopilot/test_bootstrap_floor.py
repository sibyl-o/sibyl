"""Revoking a model must never LOWER the bar for its successor.

On 2026-08-08 `mlb_20260712` was revoked for failing its pre-registered ADR-025
gate. That emptied the production tier, and an empty tier is exactly what opens
the bootstrap branch — which asks only for AUC >= 0.53 rather than a comparison.
The weekly retrain fired ~15h later and enthroned `mlb_20260809`, worse on every
discriminative metric:

    model            win_accuracy   win_auc   win_brier
    mlb_20260712        0.5512      0.5606     0.2472   (revoked)
    mlb_20260809        0.5387      0.5445     0.2488   (promoted, unchallenged)

So the punishment for failing a gate was that the next candidate did not have to
face one. These tests pin the inverse.
"""

from __future__ import annotations

import pytest

from sibyl.autopilot.sports_promotion import (
    FLOOR_INCOMPARABLE,
    evaluate_sports_promotion,
    gate_floor_metrics,
)

pytestmark = pytest.mark.usefixtures("registry_metric_policy_evidence")

REVOKED = {"win_accuracy": 0.5512, "win_auc": 0.5606, "win_brier": 0.2472}
WORSE = {"win_accuracy": 0.5387, "win_auc": 0.5445, "win_brier": 0.2488}
BETTER = {"win_accuracy": 0.5700, "win_auc": 0.5800, "win_brier": 0.2400}


class _Entry:
    def __init__(self, model_id, status, metrics, registered_at):
        self.model_id, self.status = model_id, status
        self.metrics, self.registered_at = metrics, registered_at
        self.domain = "mlb"


class _Registry:
    def __init__(self, entries):
        self._e = entries

    def get_production(self, domain):
        return next((e for e in self._e if e.status == "production"), None)

    def list_all(self, domain=None, status=None):
        return [e for e in self._e if status is None or e.status == status]


def test_the_real_regression_a_worse_model_is_refused_after_a_revocation():
    """The exact 2026-08-09 case. With the revoked predecessor as the floor,
    mlb_20260809 is refused."""
    d = evaluate_sports_promotion(REVOKED, WORSE, n_val_cand=1046)
    assert not d.promote
    assert "dacc" in d.reason or "AUC" in d.reason or "acc" in d.reason.lower()


def test_a_genuinely_better_candidate_still_promotes_after_a_revocation():
    """The fix must not freeze the domain — it raises the bar, it does not close
    the door."""
    d = evaluate_sports_promotion(REVOKED, BETTER, n_val_cand=1046)
    assert d.promote


def test_production_is_ranked_INTO_the_pool_not_automatically_binding():
    """A production model that beats every predecessor sets the floor — but it
    wins on its metrics, not on its tier."""
    reg = _Registry(
        [
            _Entry("prod", "production", BETTER, "2026-08-20"),
            _Entry("old", "deprecated", REVOKED, "2026-07-12"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == BETTER
    assert "prod" in source


def test_a_worse_incumbent_does_not_lower_the_bar_either():
    """The mirror of the revocation defect, arriving through the other door.

    mlb_20260809 serves today at auc 0.5445 while the revoked mlb_20260712
    stands at 0.5606. Treating production as automatically binding would hand
    the next retrain the enthroned regression's bar and require an operator to
    revoke by hand to get the right one. The floor is the best model on the
    basis, whichever tier it currently sits in.
    """
    reg = _Registry(
        [
            _Entry("mlb_20260809", "production", WORSE, "2026-08-09"),
            _Entry("mlb_20260712", "deprecated", REVOKED, "2026-07-12"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == REVOKED, "the enthroned worse model must not set the bar"
    assert "mlb_20260712" in source


def test_an_emptied_tier_falls_back_to_the_revoked_predecessor():
    """The defect, directly: no production model must NOT mean no bar."""
    reg = _Registry(
        [
            _Entry("mlb_honest2_20260711", "deprecated", {"win_auc": 0.51}, "2026-07-11"),
            _Entry("mlb_20260712", "deprecated", REVOKED, "2026-07-12"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == REVOKED, "an emptied tier must still present a floor"
    assert "mlb_20260712" in source


def test_a_true_bootstrap_still_bootstraps():
    """A domain that has never had a model keeps the bootstrap path — the fix
    must not make a brand-new domain unpromotable."""
    metrics, source = gate_floor_metrics(_Registry([]), "brandnew")
    assert metrics is None
    assert "no prior" in source.lower()


def test_a_predecessor_without_metrics_does_not_silently_become_a_bootstrap():
    """An unreadable floor is not an absent floor.

    This originally returned the empty blob itself, on the reasoning that
    *something* beats falling through to bootstrap. But a floor missing a gated
    leg leaves that leg unchecked, so a candidate promotes on an axis nobody
    examined — the conjunction quietly becomes a disjunction. Blocking serves the
    same intent without that hole.
    """
    reg = _Registry([_Entry("nometrics", "deprecated", {}, "2026-07-12")])
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics is FLOOR_INCOMPARABLE
    assert "complete gated metrics" in source


def test_incomplete_metrics_cannot_bind_the_floor_even_as_a_last_resort():
    """The changelog claim, made true. The fallback fired exactly when NO model
    was complete — and then crowned an incomplete one."""
    reg = _Registry(
        [
            _Entry("auc_only", "deprecated", {"win_auc": 0.99}, "2026-08-01"),
            _Entry("acc_only", "deprecated", {"win_accuracy": 0.99}, "2026-08-02"),
        ]
    )
    metrics, _ = gate_floor_metrics(reg, "mlb")
    assert metrics is FLOOR_INCOMPARABLE


def test_an_unparseable_registration_date_blocks_instead_of_lowering_the_bar():
    """Guessing is fail-OPEN. Treating a malformed date as pre-epoch drops that
    model, which LOWERS the floor and lets a worse candidate through."""
    reg = _Registry(
        [
            _Entry("typo", "deprecated", REVOKED, "2O26-07-12"),
            _Entry("ok", "deprecated", WORSE, "2026-08-09"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics is FLOOR_INCOMPARABLE, "must not silently fall back to WORSE"
    assert "typo" in source


def test_history_without_metrics_is_not_a_true_bootstrap():
    """A domain with incumbents whose metrics are all unreadable HAS history; it
    simply cannot be measured. Calling that 'true bootstrap' promotes a
    challenger against an incumbent it never faced."""
    reg = _Registry([_Entry("blank", "production", None, "2026-08-01")])
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics is FLOOR_INCOMPARABLE
    assert "none carrying metrics" in source


def test_an_arithmetically_unreachable_floor_is_handed_to_an_operator():
    """The freeze mode of a componentwise floor, surfaced instead of silent."""
    reg = _Registry(
        [
            _Entry(
                "nearly_perfect",
                "deprecated",
                {"win_accuracy": 0.999, "win_auc": 0.999, "win_brier": 0.01},
                "2026-08-01",
            )
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics is FLOOR_INCOMPARABLE
    assert "unreachable" in source


# ── integration: the caller must actually USE the floor ──────────────────────
#
# Mutation testing found this gap. Replacing the caller's `floor_metrics` with
# the old `prod.metrics if prod else None` left all 500 autopilot tests green:
# the helper was correct and unused, which is the shape of defect this whole
# workstream keeps turning up. A unit test on the helper cannot see it.


def _entry(model_id, status, metrics, registered_at, path="models/x"):
    e = _Entry(model_id, status, metrics, registered_at)
    e.path, e.version, e.features, e.n_val = path, 0, ["f"], 1046
    return e


class _IntegrationRegistry(_Registry):
    def get(self, model_id):
        return next((e for e in self._e if e.model_id == model_id), None)


def test_auto_promote_refuses_a_worse_candidate_after_a_revocation(monkeypatch, tmp_path):
    """END TO END on the real entry point: production tier emptied by a
    revocation, candidate worse than the revoked model -> must NOT promote.

    This is the 2026-08-09 event replayed through auto_promote_domain.
    """
    from sibyl.autopilot import sports_promotion as sp

    art = tmp_path / "cand"
    art.mkdir()
    (art / "model.pkl").write_bytes(b"x")

    reg = _IntegrationRegistry(
        [
            _entry("mlb_20260712", "deprecated", REVOKED, "2026-07-12"),
            _entry("mlb_20260809", "experimental", WORSE, "2026-08-09", path=str(art)),
        ]
    )
    monkeypatch.setattr(sp, "_artifacts_ok", lambda e: True)

    decision = sp.auto_promote_domain("mlb", registry=reg, dry_run=True)

    assert not decision.promote, (
        "a candidate worse than the REVOKED predecessor was promoted — the "
        "revocation lowered the bar, which is the defect this guards"
    )
    assert "mlb_20260712" in decision.reason, "the verdict must name the floor it used"


# ── The compounded case: revocation must not freeze a DEGRADED bar ────────────
#
# The tests above pin the single-predecessor case, where "most recent" and "best"
# happen to name the same model. They diverge the moment a domain has revoked
# more than once, which is precisely the state MLB reached on 2026-08-29:
#
#     mlb_20260712  deprecated  2026-07-12   auc 0.5606   (revoked, ADR-025 fail)
#     mlb_20260809  production  2026-08-09   auc 0.5445   (bootstrap-enthroned)
#
# Revoking mlb_20260809 empties the tier again and makes IT the most-recent
# deprecated model — so a "most recent" floor hands the successor the degraded
# 0.5445 bar and the high-water mark of 0.5606 is lost for good. Each further
# revocation repeats the step down.


def test_revoking_a_worse_incumbent_does_not_freeze_the_degraded_bar():
    """Two revocations deep, the floor must still be the best model ever served.

    'Most recent' selects mlb_20260809 here (2026-08-09 > 2026-07-12) and hands
    the next candidate a bar its predecessor already failed to clear.
    """
    reg = _Registry(
        [
            _Entry("mlb_20260712", "deprecated", REVOKED, "2026-07-12"),
            _Entry("mlb_20260809", "deprecated", WORSE, "2026-08-09"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == REVOKED, "the bar must not step down to the newer, worse model"
    assert "mlb_20260712" in source


def test_the_floor_never_walks_down_across_repeated_revocations():
    """The ratchet property itself: adding a worse deprecated model can only
    ever leave the floor unchanged or raise it — never lower it."""
    history = [_Entry("best", "deprecated", BETTER, "2026-06-01")]
    baseline, _ = gate_floor_metrics(_Registry(list(history)), "mlb")
    for i, worse in enumerate((REVOKED, WORSE, {"win_auc": 0.50, "win_accuracy": 0.50})):
        history.append(_Entry(f"later{i}", "deprecated", worse, f"2026-07-{i + 1:02d}"))
        metrics, _ = gate_floor_metrics(_Registry(list(history)), "mlb")
        assert metrics == baseline, f"floor stepped down after revocation {i}"


def test_a_genuinely_better_predecessor_raises_the_floor():
    """The ratchet turns the other way too — the fix must not pin the floor to
    whatever came first."""
    reg = _Registry(
        [
            _Entry("early", "deprecated", WORSE, "2026-06-01"),
            _Entry("later", "deprecated", BETTER, "2026-08-01"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == BETTER
    assert "later" in source


# ── A retired measurement basis must never supply the bar (ADR-025) ───────────
#
# The high-water rule above is only safe among metrics that mean the same thing.
# MLB's do not. ADR-025 (`docs/adr/025-mlb-nhl-leakage-rebaseline.md`) removed
# leaking cumulative extractors on 2026-07-11 and force-promoted honest
# rebaselines; every MLB model registered BEFORE that date was fitted on leaked
# features, and its metrics describe a basis that no longer exists:
#
#     sibyl_autopilot_mlb_1781403127  2026-06-14   auc 0.6309   LEAK ERA
#     mlb_v1                          2026-05-10   auc 0.5935   LEAK ERA
#     ── ADR-025 rebaseline, 2026-07-11 ──────────────────────────────────
#     mlb_20260712                    2026-07-12   auc 0.5606   honest
#     mlb_20260809                    2026-08-09   auc 0.5445   honest
#
# Taking the high-water mark across ALL of them selects 0.6309 and freezes the
# domain against a number that was never real. ADR-025 says of its own invalid
# round-1 artifact that it "must never be cited as a bar" — these tests make
# that prose enforceable.

LEAK_ERA = {"win_accuracy": 0.6082, "win_auc": 0.6309, "win_brier": 0.2365}


def test_a_pre_rebaseline_model_cannot_supply_the_floor():
    """The ADR-028 failure mode, in MLB: a retired basis promoted to a live bar."""
    reg = _Registry(
        [
            _Entry("sibyl_autopilot_mlb_1781403127", "deprecated", LEAK_ERA, "2026-06-14"),
            _Entry("mlb_20260712", "deprecated", REVOKED, "2026-07-12"),
            _Entry("mlb_20260809", "deprecated", WORSE, "2026-08-09"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == REVOKED, "the leak-era 0.6309 must not become the bar"
    assert "mlb_20260712" in source


def test_domains_without_a_rebaseline_are_unaffected():
    """The basis filter is per-domain and opt-in — a domain ADR-025 never
    touched keeps its full history."""
    reg = _Registry(
        [
            _Entry("old_but_best", "deprecated", BETTER, "2026-01-01"),
            _Entry("recent", "deprecated", WORSE, "2026-08-01"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "weather")
    assert metrics == BETTER
    assert "old_but_best" in source


# ── "no comparable floor" is NOT "bootstrap" ─────────────────────────────────


def test_all_predecessors_off_basis_blocks_rather_than_bootstraps():
    """The panel's CRITICAL finding, pinned.

    Returning None here would route the caller into the bootstrap branch — the
    same `AUC >= min_bootstrap_auc`, no-comparison path that enthroned
    mlb_20260809. A domain whose whole history was invalidated is the LAST one
    that should promote uncontested.
    """
    reg = _Registry([_Entry("leak_only", "deprecated", LEAK_ERA, "2026-06-14")])
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics is FLOOR_INCOMPARABLE
    assert metrics is not None, "None would mean 'bootstrap' downstream"
    assert "blocked" in source


def test_the_sentinel_refuses_to_be_truth_tested():
    """A falsy sentinel is the fail-OPEN direction, not the safe one.

    `None` is the PERMISSIVE outcome here — it routes to the bootstrap branch —
    so a sentinel that evaluates False collapses into it for any caller written
    as `if not floor_metrics: bootstrap()`, silently promoting the exact case it
    exists to block. An earlier revision of this file asserted the opposite.
    """
    reg = _Registry([_Entry("leak_only", "deprecated", LEAK_ERA, "2026-06-14")])
    metrics, _ = gate_floor_metrics(reg, "mlb")
    with pytest.raises(TypeError, match="no truth value"):
        bool(metrics)
    with pytest.raises(TypeError):
        if not metrics:  # the fail-open idiom must not silently succeed
            pass


def test_the_caller_refuses_to_promote_on_an_incomparable_floor(monkeypatch):
    """The sentinel has to be READ, not merely returned.

    A helper that is correct but unwired is indistinguishable from no helper at
    all, so this drives the real `auto_promote_domain` and asserts the gate is
    never even evaluated.
    """
    from sibyl.autopilot import sports_promotion as sp

    cand = _Entry("cand", "experimental", BETTER, "2026-08-20")
    monkeypatch.setattr(sp, "_resolve_candidate", lambda *a, **k: cand)
    monkeypatch.setattr(sp, "_artifacts_ok", lambda e: True)
    monkeypatch.setattr(
        sp, "gate_floor_metrics", lambda *a, **k: (sp.FLOOR_INCOMPARABLE, "all predate X — blocked")
    )

    def _must_not_run(*a, **k):
        raise AssertionError("the gate was evaluated against an invalid floor")

    monkeypatch.setattr(sp, "evaluate_sports_promotion", _must_not_run)

    d = sp.auto_promote_domain("mlb", registry=_Registry([cand]), dry_run=True)
    assert d.promote is False
    assert "no comparable gate floor" in d.reason


def test_a_true_bootstrap_is_still_distinguishable_from_an_invalid_one():
    """The two must not collapse: one should bootstrap, the other must not."""
    fresh, fresh_src = gate_floor_metrics(_Registry([]), "brandnew")
    invalid, _ = gate_floor_metrics(
        _Registry([_Entry("leak", "deprecated", LEAK_ERA, "2026-06-14")]), "mlb"
    )
    assert fresh is None and "no prior" in fresh_src
    assert invalid is FLOOR_INCOMPARABLE
    assert fresh is not invalid


# ── registration timestamps are parsed, never string-compared ────────────────


def test_iso_timestamps_with_time_and_zone_are_parsed():
    reg = _Registry(
        [
            _Entry("a", "deprecated", REVOKED, "2026-07-12T00:00:00Z"),
            _Entry("b", "deprecated", LEAK_ERA, "2026-06-14T00:00:00Z"),
        ]
    )
    metrics, _ = gate_floor_metrics(reg, "mlb")
    assert metrics == REVOKED, "the leak-era row must still be excluded"


def test_a_unix_timestamp_is_never_admitted_as_current_basis():
    """A unix timestamp sorts BELOW '2026-07-11' as a string and ABOVE it under
    other formats — it must never be admitted as current-basis, the direction
    that lets leak metrics set the bar. It must also not be silently dropped,
    which is the direction that lowers the bar: it blocks and names the row.
    """
    reg = _Registry(
        [
            _Entry("unix", "deprecated", LEAK_ERA, "1781403127"),
            _Entry("good", "deprecated", REVOKED, "2026-07-12"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics is FLOOR_INCOMPARABLE
    assert "unix" in source
    assert "0.6309" not in source


# ── a floor missing a gated leg is a floor nobody checked ────────────────────


def test_a_model_missing_a_gated_metric_does_not_win_the_floor():
    """The gate is a conjunction. A floor lacking accuracy silently drops that
    leg, so a candidate clears a bar that was never applied."""
    reg = _Registry(
        [
            _Entry("auc_only", "deprecated", {"win_auc": 0.99}, "2026-08-01"),
            _Entry("complete", "deprecated", REVOKED, "2026-07-12"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == REVOKED
    assert "complete" in source


def test_the_componentwise_floor_takes_the_best_of_each_metric():
    """Where no single model dominates, each leg binds at its own high-water."""
    sharp_auc = {"win_accuracy": 0.50, "win_auc": 0.60, "win_brier": 0.30}
    sharp_acc = {"win_accuracy": 0.70, "win_auc": 0.55, "win_brier": 0.20}
    reg = _Registry(
        [
            _Entry("auc_leader", "deprecated", sharp_auc, "2026-07-20"),
            _Entry("acc_leader", "deprecated", sharp_acc, "2026-07-21"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == {"win_accuracy": 0.70, "win_auc": 0.60, "win_brier": 0.20}
    assert "componentwise" in source
