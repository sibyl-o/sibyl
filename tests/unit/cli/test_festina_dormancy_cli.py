"""CLI wiring for `sibyl festina dormancy-check` (the silent '0 orders' alarm).

Pure detection logic is covered in tests/unit/trading/festina/test_dormancy.py;
these tests verify the CLI glue: repo → assess → print → webhook, fail-open.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from sibyl.cli import app as root_app


def _run(run_id: int, composites: list[float]) -> dict:
    return {
        "run_id": run_id,
        "scores": {f"T{i}": {"composite": c} for i, c in enumerate(composites)},
    }


def _invoke(args: list[str]):
    return CliRunner().invoke(root_app, ["festina", "dormancy-check", *args])


def _patch_repo(runs: list[dict]):
    repo = MagicMock()
    repo.iter_runs_in_window.return_value = runs
    return patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=repo)


def test_dormant_fires_webhook():
    runs = [_run(85, [0.2, 0.1]), _run(84, [0.18, -0.1])]  # nothing clears 0.3
    notifier = MagicMock()
    with (
        _patch_repo(runs),
        patch("sibyl.monitoring.webhooks.WebhookNotifier.from_env", return_value=notifier),
    ):
        result = _invoke(["--window", "2", "--min-conviction", "0.3"])
    assert result.exit_code == 0
    assert "dormancy=DORMANT" in result.output
    # The per-run detail must survive to the console (rich must NOT eat the
    # "runs=[r85:…]" brackets as markup) — the journal line is the operator's signal.
    assert "r85:" in result.output and "r84:" in result.output
    notifier.notify_sync.assert_called_once()
    assert notifier.notify_sync.call_args.args[0] == "festina_dormant"


def test_healthy_does_not_fire():
    runs = [_run(86, [0.45, 0.1]), _run(85, [0.2])]  # latest has a gate-clearer
    notifier = MagicMock()
    with (
        _patch_repo(runs),
        patch("sibyl.monitoring.webhooks.WebhookNotifier.from_env", return_value=notifier),
    ):
        result = _invoke(["--window", "2", "--min-conviction", "0.3"])
    assert result.exit_code == 0
    assert "dormancy=OK" in result.output
    notifier.notify_sync.assert_not_called()


def test_no_alert_flag_suppresses_webhook():
    runs = [_run(85, [0.2]), _run(84, [0.1])]
    notifier = MagicMock()
    with (
        _patch_repo(runs),
        patch("sibyl.monitoring.webhooks.WebhookNotifier.from_env", return_value=notifier),
    ):
        result = _invoke(["--window", "2", "--no-alert"])
    assert result.exit_code == 0
    assert "dormancy=DORMANT" in result.output
    notifier.notify_sync.assert_not_called()


def test_fail_open_on_repo_error():
    repo = MagicMock()
    repo.iter_runs_in_window.side_effect = RuntimeError("db down")
    with patch("sibyl.trading.festina.repo.FestinaRunRepository", return_value=repo):
        result = _invoke([])
    assert result.exit_code == 0  # monitor must not wedge its own timer
    assert "skipped" in result.output.lower()


def test_execution_gap_fires_advisory(tmp_path):
    # Latest runs have NON-empty targets (clear 0.3) but the ledger records no orders
    # for them → execution gap (book emptied downstream / additive no-op).
    runs = [_run(86, [0.45, 0.35]), _run(85, [0.4])]
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text('{"run_id": 99, "ticker": "X"}\n')  # unrelated run → none placed for 85/86
    notifier = MagicMock()
    with (
        _patch_repo(runs),
        patch("sibyl.monitoring.webhooks.WebhookNotifier.from_env", return_value=notifier),
    ):
        result = _invoke(
            ["--window", "2", "--min-conviction", "0.3", "--order-ledger", str(ledger)]
        )
    assert result.exit_code == 0
    assert "dormancy=OK" in result.output  # target is NOT dormant (names cleared)
    assert "EXECUTION GAP" in result.output
    notifier.notify_sync.assert_called_once()
    assert notifier.notify_sync.call_args.args[0] == "festina_execution_gap"


def test_no_gap_when_orders_present(tmp_path):
    runs = [_run(86, [0.45]), _run(85, [0.4])]
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text('{"run_id": 86, "ticker": "X"}\n{"run_id": 85, "ticker": "Y"}\n')
    notifier = MagicMock()
    with (
        _patch_repo(runs),
        patch("sibyl.monitoring.webhooks.WebhookNotifier.from_env", return_value=notifier),
    ):
        result = _invoke(["--window", "2", "--order-ledger", str(ledger)])
    assert result.exit_code == 0
    assert "dormancy=OK" in result.output
    notifier.notify_sync.assert_not_called()
