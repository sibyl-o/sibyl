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

from sibyl.autopilot.sports_promotion import evaluate_sports_promotion, gate_floor_metrics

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


def test_gate_floor_prefers_production_when_one_exists():
    reg = _Registry(
        [
            _Entry("prod", "production", BETTER, "2026-08-20"),
            _Entry("old", "deprecated", REVOKED, "2026-07-12"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == BETTER
    assert "production" in source


def test_an_emptied_tier_falls_back_to_the_revoked_predecessor():
    """The defect, directly: no production model must NOT mean no bar."""
    reg = _Registry(
        [
            _Entry("mlb_honest2_20260711", "deprecated", {"win_auc": 0.51}, "2026-07-11"),
            _Entry("mlb_20260712", "deprecated", REVOKED, "2026-07-12"),
        ]
    )
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == REVOKED, "must use the MOST RECENT predecessor, not any of them"
    assert "mlb_20260712" in source


def test_a_true_bootstrap_still_bootstraps():
    """A domain that has never had a model keeps the bootstrap path — the fix
    must not make a brand-new domain unpromotable."""
    metrics, source = gate_floor_metrics(_Registry([]), "brandnew")
    assert metrics is None
    assert "no prior" in source.lower()


def test_a_predecessor_without_metrics_does_not_silently_become_a_bootstrap():
    """An unreadable floor is not an absent floor. Falling through to bootstrap
    here would reopen the hole under a different condition."""
    reg = _Registry([_Entry("nometrics", "deprecated", {}, "2026-07-12")])
    metrics, source = gate_floor_metrics(reg, "mlb")
    assert metrics == {} and metrics is not None
    assert "nometrics" in source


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
