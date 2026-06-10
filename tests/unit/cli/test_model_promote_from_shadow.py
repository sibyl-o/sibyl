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
    with (
        patch("sibyl.models.registry.ModelRegistry", return_value=registry),
        patch("sibyl.monitoring.paper_soak.PaperSoakProgress", soak_cls),
        patch("sibyl.chat_ops.actions.ChatActions", chat_cls),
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
