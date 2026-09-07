"""Unit tests for ``sibyl equities revalidate`` (Stream 7c).

Exercises the 3-tier verdict gate (PASS/WARN/HALT), HALT side-effect
(IpcBridge.write_halt), and the metadata extraction helper. The
classify_verdict function is the load-bearing pure piece — every test
parametrizes it.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sibyl.cli.equities_revalidate import (
    HALT_THRESHOLD,
    PASS_THRESHOLD,
    _config_hash_from_metadata,
    _extract_ic,
    classify_verdict,
    revalidate_impl,
)

# ---------------------------------------------------------------------------
# Pure verdict classifier — exhaustive band coverage.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ic, expected_verdict, expected_exit",
    [
        # PASS band (>= 0.111).
        (0.111, "PASS", 0),
        (0.139, "PASS", 0),  # actual equities_v7 IC
        (0.50, "PASS", 0),
        # WARN band ([0.08, 0.111)).
        (0.110, "WARN", 1),
        (0.10, "WARN", 1),
        (0.08, "WARN", 1),  # boundary — HALT_THRESHOLD itself is WARN
        # HALT band (< 0.08).
        (0.0799, "HALT", 2),
        (0.05, "HALT", 2),
        (0.0, "HALT", 2),
        (-0.05, "HALT", 2),
    ],
)
def test_classify_verdict_bands(ic, expected_verdict, expected_exit):
    verdict, exit_code = classify_verdict(ic)
    assert verdict == expected_verdict
    assert exit_code == expected_exit


def test_pass_threshold_constant_matches_adr_002():
    """ADR-002 §5.1 specifies PASS≥0.111 and HALT<0.08. Hard-pin both
    constants so a refactor that drifts either band fails CI before
    reaching production."""
    assert PASS_THRESHOLD == 0.111
    assert HALT_THRESHOLD == 0.08


# ---------------------------------------------------------------------------
# Metadata IC extraction — covers v7 (nested under "metrics") and legacy
# flat shapes.
# ---------------------------------------------------------------------------


def test_extract_ic_handles_v7_nested_metrics():
    """Equities v7 metadata nests metrics under a ``metrics`` key —
    confirmed by reading models/equities_v7/metadata.json (Stream 7
    ground truth)."""
    metadata = {
        "domain": "equities",
        "metrics": {
            "rank_ic": 0.139116,
            "rank_ic_ir": 1.0559,
            "hit_rate": 0.8986,
        },
    }
    ic, ir, hit = _extract_ic(metadata)
    assert ic == pytest.approx(0.139116)
    assert ir == pytest.approx(1.0559)
    assert hit == pytest.approx(0.8986)


def test_extract_ic_handles_flat_legacy_metadata():
    """Pre-v7 XGBoost format stored metrics flat at top-level."""
    metadata = {
        "ic": 0.05,
        "ic_ir": 0.4,
        "hit_rate": 0.55,
    }
    ic, ir, hit = _extract_ic(metadata)
    assert ic == pytest.approx(0.05)
    assert ir == pytest.approx(0.4)
    assert hit == pytest.approx(0.55)


def test_extract_ic_raises_when_no_ic_field():
    metadata = {"metrics": {"accuracy": 0.6}}
    with pytest.raises(ValueError, match="rank_ic"):
        _extract_ic(metadata)


def test_extract_ic_tolerates_missing_optional_fields():
    metadata = {"metrics": {"rank_ic": 0.12}}
    ic, ir, hit = _extract_ic(metadata)
    assert ic == pytest.approx(0.12)
    assert ir is None
    assert hit is None


# ---------------------------------------------------------------------------
# config_hash — short, stable, sensitive to training-relevant params.
# ---------------------------------------------------------------------------


def test_config_hash_stable_for_same_input():
    md = {"model_type": "lambdarank", "target_horizon_days": 252}
    assert _config_hash_from_metadata(md) == _config_hash_from_metadata(md)


def test_config_hash_changes_when_horizon_changes():
    a = {"model_type": "lambdarank", "target_horizon_days": 252}
    b = {"model_type": "lambdarank", "target_horizon_days": 63}
    assert _config_hash_from_metadata(a) != _config_hash_from_metadata(b)


def test_config_hash_ignores_irrelevant_keys():
    """trained_at / metrics / random fields must not affect the hash —
    the hash names the config recipe, not the artifact."""
    a = {"model_type": "lambdarank", "trained_at": "2026-04-12T15:51:15"}
    b = {"model_type": "lambdarank", "trained_at": "2026-05-10T12:00:00"}
    assert _config_hash_from_metadata(a) == _config_hash_from_metadata(b)


# ---------------------------------------------------------------------------
# revalidate_impl side-effects — HALT writes IPC sentinel; WARN fires
# webhook; PASS does neither. All persist a row.
# ---------------------------------------------------------------------------


def _write_metadata(tmp_path: Path, model_name: str, rank_ic: float) -> Path:
    """Build a minimal model dir with a metadata.json carrying
    ``rank_ic``. Returns the project_root for revalidate_impl."""
    project_root = tmp_path
    model_dir = project_root / "models" / model_name
    model_dir.mkdir(parents=True)
    (model_dir / "metadata.json").write_text(
        json.dumps(
            {
                "domain": "equities",
                "model_type": "lambdarank",
                "target_horizon_days": 252,
                "n_features": 97,
                "metrics": {
                    "rank_ic": rank_ic,
                    "rank_ic_ir": 1.0,
                    "hit_rate": 0.85,
                },
            }
        )
    )
    return project_root


@patch("sibyl.cli.equities_revalidate._persist_verdict")
def test_pass_verdict_writes_no_halt_no_webhook(mock_persist, tmp_path):
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=0.139)
    with patch("sibyl.ipc.bridge.DXBridge") as mock_bridge_cls:
        with patch("sibyl.monitoring.webhooks.WebhookNotifier") as mock_wh_cls:
            exit_code = revalidate_impl(
                tag="testpass",
                use_existing=True,
                model_dir="models/equities_v7",
                project_root=project_root,
            )
    assert exit_code == 0
    mock_bridge_cls.assert_not_called()
    mock_wh_cls.assert_not_called()
    mock_persist.assert_called_once()
    # Verify the persisted verdict was PASS.
    args, kwargs = mock_persist.call_args
    assert args[1] == "PASS"


@patch("sibyl.cli.equities_revalidate._persist_verdict")
def test_warn_verdict_fires_webhook_no_halt(mock_persist, tmp_path):
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=0.10)
    with patch("sibyl.ipc.bridge.DXBridge") as mock_bridge_cls:
        with patch("sibyl.monitoring.webhooks.WebhookNotifier") as mock_wh_cls:
            mock_wh = MagicMock()
            mock_wh_cls.return_value = mock_wh
            exit_code = revalidate_impl(
                tag="testwarn",
                use_existing=True,
                model_dir="models/equities_v7",
                project_root=project_root,
            )
    assert exit_code == 1
    mock_bridge_cls.assert_not_called()
    mock_wh.notify_sync.assert_called_once()
    # The webhook event_type must be the canonical revalidation.warn so
    # severity routers can subscribe to a stable name.
    _, kw = mock_wh.notify_sync.call_args
    assert kw["event_type"] == "revalidation.warn"
    args, _ = mock_persist.call_args
    assert args[1] == "WARN"


@patch("sibyl.cli.equities_revalidate._persist_verdict")
def test_halt_band_is_demoted_to_warn_page_no_sentinel(mock_persist, tmp_path):
    """F20 (2026-09-02): halt authority SUSPENDED — the retired-basis 0.08
    would halt healthy corrected-basis draws with p≈0.85. The band still
    classifies and persists as HALT, but pages (halt_demoted) with exit 1
    and writes NO sentinel."""
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=0.05)
    with patch("sibyl.ipc.bridge.DXBridge") as mock_bridge_cls:
        with patch("sibyl.monitoring.webhooks.WebhookNotifier") as mock_wh_cls:
            mock_wh = MagicMock()
            mock_wh_cls.return_value = mock_wh
            exit_code = revalidate_impl(
                tag="testhalt",
                use_existing=True,
                model_dir="models/equities_v7",
                project_root=project_root,
            )
    assert exit_code == 1  # the WARN path, not 2
    mock_bridge_cls.assert_not_called()  # NO sentinel while authority is suspended
    mock_wh.notify_sync.assert_called_once()
    _, kw = mock_wh.notify_sync.call_args
    assert kw["event_type"] == "revalidation.halt_demoted"
    assert "SUSPENDED" in kw["message"] and "VS-20" in kw["message"]
    args, _ = mock_persist.call_args
    assert args[1] == "HALT"  # the ROW stays honest about the band


@patch("sibyl.cli.equities_revalidate._persist_verdict")
def test_halt_authority_restored_writes_the_sentinel(mock_persist, tmp_path, monkeypatch):
    """The sentinel machinery must survive the suspension intact: with
    HALT_AUTHORITY=True (the future, calibrated gate) the original
    contract holds — exit 2, sentinel written, reason carries the IC."""
    import sibyl.cli.equities_revalidate as mod

    monkeypatch.setattr(mod, "HALT_AUTHORITY", True)
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=0.05)
    with (
        patch("sibyl.ipc.bridge.DXBridge") as mock_bridge_cls,
        patch("sibyl.monitoring.webhooks.WebhookNotifier") as mock_wh_cls,
    ):
        mock_bridge = MagicMock()
        mock_bridge_cls.return_value = mock_bridge
        exit_code = revalidate_impl(
            tag="testhalt",
            use_existing=True,
            model_dir="models/equities_v7",
            project_root=project_root,
        )
    assert exit_code == 2
    mock_bridge.write_halt.assert_called_once()
    halt_reason = mock_bridge.write_halt.call_args[0][0]
    assert "IC<" in halt_reason
    assert "0.050000" in halt_reason
    mock_wh_cls.assert_not_called()  # restored authority: sentinel, not a page
    args, _ = mock_persist.call_args
    assert args[1] == "HALT"


@patch("sibyl.cli.equities_revalidate._persist_verdict")
def test_demoted_page_failure_is_contained_and_escalated(mock_persist, tmp_path):
    """During the suspension the page IS the halt — a broken notifier must
    not change the exit contract, and must scream (panel F21, Kimi)."""
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=0.05)
    with patch("sibyl.ipc.bridge.DXBridge") as mock_bridge_cls:
        with patch("sibyl.monitoring.webhooks.WebhookNotifier") as mock_wh_cls:
            mock_wh_cls.return_value.notify_sync.side_effect = RuntimeError("down")
            exit_code = revalidate_impl(
                tag="testhalt",
                use_existing=True,
                model_dir="models/equities_v7",
                project_root=project_root,
            )
    assert exit_code == 1  # containment: the exit contract survives
    mock_bridge_cls.assert_not_called()
    args, _ = mock_persist.call_args
    assert args[1] == "HALT"


@patch("sibyl.cli.equities_revalidate._persist_verdict")
def test_demoted_row_notes_say_so(mock_persist, tmp_path):
    """The persisted row must self-describe the suspension (panel F21, 5 legs):
    verdict=HALT alone would imply a sentinel that was never written."""
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=0.05)
    with patch("sibyl.ipc.bridge.DXBridge"):
        with patch("sibyl.monitoring.webhooks.WebhookNotifier"):
            revalidate_impl(
                tag="testhalt",
                use_existing=True,
                model_dir="models/equities_v7",
                project_root=project_root,
            )
    _, kwargs = mock_persist.call_args
    assert "halt_authority=suspended" in kwargs["notes"]
    assert "no_sentinel" in kwargs["notes"]


def test_missing_metadata_json_returns_halt(tmp_path):
    """No metadata.json → CLI must NOT silently exit 0.

    A missing file is itself a "we can't tell whether IC is OK" signal
    and the safe action is HALT (operator must investigate)."""
    project_root = tmp_path
    (project_root / "models" / "equities_v7").mkdir(parents=True)
    # Note: no metadata.json written.
    import typer

    with pytest.raises(typer.Exit) as exc_info:
        revalidate_impl(
            tag="testmissing",
            use_existing=True,
            model_dir="models/equities_v7",
            project_root=project_root,
        )
    assert exc_info.value.exit_code == 2


def test_extract_ic_failure_returns_halt(tmp_path):
    """Metadata present but no IC field → HALT (same reasoning)."""
    project_root = tmp_path
    model_dir = project_root / "models" / "equities_v7"
    model_dir.mkdir(parents=True)
    (model_dir / "metadata.json").write_text(json.dumps({"metrics": {"acc": 0.6}}))
    exit_code = revalidate_impl(
        tag="testnoic",
        use_existing=True,
        model_dir="models/equities_v7",
        project_root=project_root,
    )
    assert exit_code == 2
