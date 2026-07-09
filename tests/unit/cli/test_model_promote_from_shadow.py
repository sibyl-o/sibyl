"""Tests for model_promote_from_shadow_impl — the operator shadow→live exit.

Mocks ModelRegistry, PaperSoakProgress, and ChatActions so the suite never
touches PG. Covers the soak-gate guard, the --force override, the dry-run
preview, and the optional registry promotion.
"""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import MagicMock, patch

import pytest
import typer

from sibyl.cli.models_cli import model_promote_from_shadow_impl


@dataclass
class _Report:
    gate_verdict: str
    days_elapsed: int = 30
    days_target: int = 28
    settlement_events: int = 250
    events_target: int = 100
    reconciliation_status: str = "reconciled"
    blockers: list[str] | None = None

    def __post_init__(self):
        if self.blockers is None:
            self.blockers = []


@dataclass
class _Entry:
    model_id: str
    domain: str
    status: str = "shadow_production"
    version: int = 1


def _patches(*, verdict: str, shadow: _Entry | None, production: _Entry | None = None):
    """Build the three mocks the impl constructs internally."""
    registry = MagicMock()
    registry.get_shadow_production.return_value = shadow
    registry.get_production.return_value = production
    soak = MagicMock()
    soak.report_one.return_value = _Report(gate_verdict=verdict)
    soak_cls = MagicMock(return_value=soak)
    chat = MagicMock()
    chat.record_promotion_approval.return_value = 77
    chat_cls = MagicMock(return_value=chat)
    return registry, soak_cls, chat, chat_cls


def _run(domain, registry, soak_cls, chat_cls, **kwargs):
    # These tests cover the soak-gate + --force approval mechanics, NOT the
    # ADR-021 live gate. For a live-gate domain (crypto joined the gate in #1178,
    # equities), `_consult_live_verdict` reaches the DB via `get_db()`; patching
    # it to raise forces the impl's documented fail-soft path (no DB → None → no
    # override), so these stay hermetic. Without this a dev with a running devdb
    # gets a real non-passing verdict and the promote is (correctly) refused, so
    # the test outcome would depend on DB reachability. The live-gate override
    # path itself is covered separately by `_run_equities`.
    with (
        patch("sibyl.models.registry.ModelRegistry", return_value=registry),
        patch("sibyl.monitoring.paper_soak.PaperSoakProgress", soak_cls),
        patch("sibyl.chat_ops.actions.ChatActions", chat_cls),
        patch("sibyl.db.get_db", side_effect=RuntimeError("no DB in unit tests")),
    ):
        model_promote_from_shadow_impl(domain, **kwargs)


def test_records_approval_when_ready_for_approval():
    shadow = _Entry("crypto_v17", "crypto")
    registry, soak_cls, chat, chat_cls = _patches(verdict="READY_FOR_APPROVAL", shadow=shadow)
    _run("crypto", registry, soak_cls, chat_cls)
    chat.record_promotion_approval.assert_called_once()
    args, kwargs = chat.record_promotion_approval.call_args
    assert args[0] == "crypto"
    assert kwargs["model_id"] == "crypto_v17"
    assert kwargs["payload_extra"]["verdict_at_approval"] == "READY_FOR_APPROVAL"
    assert kwargs["payload_extra"]["forced"] is False


def test_records_approval_when_already_ready():
    shadow = _Entry("nhl_v2", "nhl")
    registry, soak_cls, chat, chat_cls = _patches(verdict="READY", shadow=shadow)
    _run("nhl", registry, soak_cls, chat_cls)
    chat.record_promotion_approval.assert_called_once()


def test_refuses_when_waiting_without_force():
    shadow = _Entry("crypto_v17", "crypto")
    registry, soak_cls, chat, chat_cls = _patches(verdict="WAITING", shadow=shadow)
    with pytest.raises(typer.Exit):
        _run("crypto", registry, soak_cls, chat_cls)
    chat.record_promotion_approval.assert_not_called()


def test_force_overrides_waiting_and_marks_forced():
    shadow = _Entry("crypto_v17", "crypto")
    registry, soak_cls, chat, chat_cls = _patches(verdict="WAITING", shadow=shadow)
    _run("crypto", registry, soak_cls, chat_cls, force=True)
    chat.record_promotion_approval.assert_called_once()
    assert chat.record_promotion_approval.call_args.kwargs["payload_extra"]["forced"] is True


def test_already_live_is_noop():
    shadow = _Entry("crypto_v17", "crypto")
    registry, soak_cls, chat, chat_cls = _patches(verdict="LIVE", shadow=shadow)
    _run("crypto", registry, soak_cls, chat_cls)
    chat.record_promotion_approval.assert_not_called()


def test_dry_run_records_nothing():
    shadow = _Entry("crypto_v17", "crypto")
    registry, soak_cls, chat, chat_cls = _patches(verdict="READY_FOR_APPROVAL", shadow=shadow)
    _run("crypto", registry, soak_cls, chat_cls, dry_run=True)
    chat.record_promotion_approval.assert_not_called()


def test_no_shadow_model_still_records_domain_approval():
    # A domain can be live-routed without a distinct shadow model (the
    # approval is domain-level); model_id falls through as None.
    registry, soak_cls, chat, chat_cls = _patches(verdict="READY_FOR_APPROVAL", shadow=None)
    _run("crypto", registry, soak_cls, chat_cls)
    chat.record_promotion_approval.assert_called_once()
    assert chat.record_promotion_approval.call_args.kwargs["model_id"] is None


def test_promote_registry_flips_shadow_to_production():
    shadow = _Entry("nhl_v2", "nhl")
    old_prod = _Entry("nhl_v1", "nhl", status="production")
    registry, soak_cls, chat, chat_cls = _patches(
        verdict="READY_FOR_APPROVAL", shadow=shadow, production=old_prod
    )
    _run("nhl", registry, soak_cls, chat_cls, promote_registry=True)
    registry.promote.assert_called_once_with("nhl_v2", "production")


def test_promote_registry_skipped_when_no_shadow():
    registry, soak_cls, chat, chat_cls = _patches(verdict="READY_FOR_APPROVAL", shadow=None)
    _run("crypto", registry, soak_cls, chat_cls, promote_registry=True)
    registry.promote.assert_not_called()
    chat.record_promotion_approval.assert_called_once()


# ── ADR-021 PR-D: live-verdict override audit ───────────────────────────────


def _lc(verdict: str, passed: bool):
    """Minimal LiveConfirmation stand-in for the override path."""
    from sibyl.autopilot.live_confirmation import LiveConfirmation

    return LiveConfirmation(
        domain="equities",
        challenger_id="equities_v8",
        challenger_version=8,
        incumbent_id="equities_v7",
        incumbent_version=7,
        metric_kind="rank_ic",
        verdict=verdict,
        stage="superiority",
        passed=passed,
        pre_registered=True,
        n_matched=30,
        n_dropped_universe_mismatch=1,
        mismatch_frac=0.03,
        mean_delta=0.01,
        delta_ci_low=0.004,
        delta_ci_high=0.016,
        low_sample=False,
        min_n=12,
        superiority_n=26,
        reason=f"{verdict} reason",
    )


def _run_equities(registry, soak_cls, chat_cls, *, live_lc, record_mock, **kwargs):
    """Run the impl for equities with the live gate + override recorder patched."""
    with (
        patch("sibyl.models.registry.ModelRegistry", return_value=registry),
        patch("sibyl.monitoring.paper_soak.PaperSoakProgress", soak_cls),
        patch("sibyl.chat_ops.actions.ChatActions", chat_cls),
        patch("sibyl.db.get_db", MagicMock()),
        patch("sibyl.autopilot.live_confirmation.live_confirmation", return_value=live_lc),
        patch("sibyl.autopilot.promotion_candidates.record_operator_override", record_mock),
    ):
        model_promote_from_shadow_impl("equities", **kwargs)


def test_override_without_justification_is_refused():
    from sibyl.autopilot.live_confirmation import FAIL_DEGRADATION

    shadow = _Entry("equities_v8", "equities", version=8)
    registry, soak_cls, chat, chat_cls = _patches(verdict="READY_FOR_APPROVAL", shadow=shadow)
    rec = MagicMock()
    with pytest.raises(typer.Exit):
        _run_equities(
            registry,
            soak_cls,
            chat_cls,
            live_lc=_lc(FAIL_DEGRADATION, passed=False),
            record_mock=rec,
        )
    # Neither the override nor the approval is recorded when justification is missing.
    rec.assert_not_called()
    chat.record_promotion_approval.assert_not_called()


def test_override_with_justification_records_audit_and_approval():
    from sibyl.autopilot.live_confirmation import FAIL_DEGRADATION

    shadow = _Entry("equities_v8", "equities", version=8)
    registry, soak_cls, chat, chat_cls = _patches(verdict="READY_FOR_APPROVAL", shadow=shadow)
    rec = MagicMock(return_value=99)
    _run_equities(
        registry,
        soak_cls,
        chat_cls,
        live_lc=_lc(FAIL_DEGRADATION, passed=False),
        record_mock=rec,
        justification="risk-accepted: regime change favours challenger",
    )
    rec.assert_called_once()
    assert rec.call_args.kwargs["live_verdict"] == FAIL_DEGRADATION
    assert rec.call_args.kwargs["justification"].startswith("risk-accepted")
    chat.record_promotion_approval.assert_called_once()
    payload = chat.record_promotion_approval.call_args.kwargs["payload_extra"]
    assert payload["override_against_live_verdict"] is True
    assert payload["override_audit_id"] == 99


def test_passing_live_verdict_needs_no_justification():
    from sibyl.autopilot.live_confirmation import PASS_SUPERIORITY

    shadow = _Entry("equities_v8", "equities", version=8)
    registry, soak_cls, chat, chat_cls = _patches(verdict="READY_FOR_APPROVAL", shadow=shadow)
    rec = MagicMock()
    _run_equities(
        registry,
        soak_cls,
        chat_cls,
        live_lc=_lc(PASS_SUPERIORITY, passed=True),
        record_mock=rec,
    )
    rec.assert_not_called()  # passing verdict → not an override
    chat.record_promotion_approval.assert_called_once()
    payload = chat.record_promotion_approval.call_args.kwargs["payload_extra"]
    assert payload.get("override_against_live_verdict") is None
    assert payload["live_verdict_at_approval"] == PASS_SUPERIORITY
