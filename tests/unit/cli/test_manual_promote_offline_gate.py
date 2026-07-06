from sibyl.domains.crypto.offline_gate import OfflineGateVerdict, enforce_offline_gate_or_bypass


def test_non_crypto_model_allowed():
    ok, reason = enforce_offline_gate_or_bypass(
        "equities_v7", "/x", "production", bypass=False, actor="op"
    )
    assert ok is True and "not_crypto" in reason


def test_downgrade_status_not_gated():
    ok, reason = enforce_offline_gate_or_bypass(
        "crypto_20260705_0100", "/x", "deprecated", bypass=False, actor="op"
    )
    assert ok is True and "status_not_gated" in reason


def test_crypto_upgrade_block_denies(monkeypatch):
    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate.evaluate_crypto_offline_gate",
        lambda md: OfflineGateVerdict(False, "offline_gate:BLOCK", 4, -0.01, -0.03),
    )
    ok, reason = enforce_offline_gate_or_bypass(
        "crypto_20260705_0100", "/x", "shadow_production", bypass=False, actor="op"
    )
    assert ok is False and "BLOCK" in reason


def test_crypto_upgrade_pass_allows(monkeypatch):
    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate.evaluate_crypto_offline_gate",
        lambda md: OfflineGateVerdict(True, "offline_gate:PASS", 5, 0.03, 0.02),
    )
    ok, reason = enforce_offline_gate_or_bypass(
        "crypto_20260705_0100", "/x", "shadow_production", bypass=False, actor="op"
    )
    assert ok is True


def test_crypto_bypass_allows_with_audit(caplog):
    import logging

    with caplog.at_level(logging.ERROR):
        ok, reason = enforce_offline_gate_or_bypass(
            "crypto_20260705_0100", "/x", "shadow_production", bypass=True, actor="op"
        )
    assert ok is True and reason == "SKIPPED_MANUAL"
    assert any("SKIPPED_MANUAL" in r.message for r in caplog.records)
