from dataclasses import dataclass

from sibyl.autopilot.promotion_gate import PromotionDecision
from sibyl.autopilot.retrain_loop import _apply_offline_gate


@dataclass
class _Entry:
    path: str


def _decision(promote=True):
    return PromotionDecision(promote=promote, reason="canary_ok")


def test_non_crypto_domain_untouched(monkeypatch):
    d = _decision(promote=True)
    _apply_offline_gate("equities", _Entry("/x"), d)
    assert d.promote is True  # gate only applies to crypto


def test_crypto_block_flips_promote(monkeypatch):
    from sibyl.domains.crypto import offline_gate as og

    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop.evaluate_crypto_offline_gate",
        lambda md: og.OfflineGateVerdict(False, "offline_gate:BLOCK:x", 4, -0.02, -0.05),
    )
    d = _decision(promote=True)
    _apply_offline_gate("crypto", _Entry("/x"), d)
    assert d.promote is False
    assert "offline_gate" in d.reason


def test_crypto_pass_keeps_promote(monkeypatch):
    from sibyl.domains.crypto import offline_gate as og

    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop.evaluate_crypto_offline_gate",
        lambda md: og.OfflineGateVerdict(True, "offline_gate:PASS:ok", 5, 0.03, 0.02),
    )
    d = _decision(promote=True)
    _apply_offline_gate("crypto", _Entry("/x"), d)
    assert d.promote is True


def test_crypto_gate_exception_fail_closed(monkeypatch):
    def _boom(md):
        raise RuntimeError("kaboom")

    monkeypatch.setattr("sibyl.autopilot.retrain_loop.evaluate_crypto_offline_gate", _boom)
    d = _decision(promote=True)
    _apply_offline_gate("crypto", _Entry("/x"), d)
    assert d.promote is False  # fail-closed


def test_already_rejected_stays_rejected(monkeypatch):
    # If decide() already rejected, the gate must not resurrect it.
    d = _decision(promote=False)
    _apply_offline_gate("crypto", _Entry("/x"), d)
    assert d.promote is False
