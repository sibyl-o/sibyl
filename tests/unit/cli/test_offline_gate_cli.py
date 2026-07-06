"""CliRunner-based tests for `sibyl research offline-gate` (read-only inspection).

Lets an operator whose manual `research promote` was REFUSED see the same
verdict `enforce_offline_gate_or_bypass` consulted, without performing any
promotion. Covers the CLI wiring: args -> evaluate_crypto_offline_gate ->
printed verdict -> exit code.
"""

from __future__ import annotations

from typer.testing import CliRunner

from sibyl.cli import app as root_app


def test_offline_gate_cli_blocks_on_missing_artifact(tmp_path):
    result = CliRunner().invoke(root_app, ["research", "offline-gate", str(tmp_path)])
    assert result.exit_code == 1
    assert "no_artifact" in result.stdout


def test_offline_gate_cli_reports_verdict_fields(tmp_path, monkeypatch):
    from sibyl.domains.crypto.offline_gate import OfflineGateVerdict

    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate.evaluate_crypto_offline_gate",
        lambda model_dir, min_folds=4: OfflineGateVerdict(
            True, "offline_gate:PASS:ok", 5, 0.03, 0.02
        ),
    )
    result = CliRunner().invoke(root_app, ["research", "offline-gate", str(tmp_path)])
    assert result.exit_code == 0
    assert "PASS" in result.stdout
    assert "0.0300" in result.stdout
    assert "0.0200" in result.stdout


def test_offline_gate_cli_passes_min_folds_option(tmp_path, monkeypatch):
    captured: dict = {}

    def _fake_evaluate(model_dir, min_folds=4):
        captured["model_dir"] = model_dir
        captured["min_folds"] = min_folds
        from sibyl.domains.crypto.offline_gate import OfflineGateVerdict

        return OfflineGateVerdict(False, "offline_gate:insufficient_folds:1<8", 1, None, None)

    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate.evaluate_crypto_offline_gate", _fake_evaluate
    )
    result = CliRunner().invoke(
        root_app, ["research", "offline-gate", str(tmp_path), "--min-folds", "8"]
    )
    assert result.exit_code == 1
    assert captured["min_folds"] == 8
    assert captured["model_dir"] == str(tmp_path)
    assert "insufficient_folds" in result.stdout
