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
        # Bands restated on the ADR-028 corrected basis: reference 0.0563
        # (v7's recipe retrained on shared-calendar cross-sections), SE 0.00424.
        # PASS = ref-2SE, HALT = ref-4SE. The retired 0.111/0.08 were derived
        # from 0.139116, which ADR-028 invalidated, and would HALT a healthy
        # book — measured 2026-09-02, verdict=HALT on the live model.
        # PASS band (>= 0.0478).
        (0.0478, "PASS", 0),
        (0.0563, "PASS", 0),  # a healthy recipe retrain on the corrected basis
        (0.139, "PASS", 0),  # the retired figure still passes; it is not a bar
        (0.50, "PASS", 0),
        # WARN band ([0.0394, 0.0478)).
        (0.0477, "WARN", 1),
        (0.0474, "WARN", 1),  # the DEPLOYED artifact — warns, must never halt
        (0.0394, "WARN", 1),  # boundary — HALT_THRESHOLD itself is WARN
        # HALT band (< 0.0394). Exit 3 = ADVISORY: classified, NOT actuated.
        # HALT_ACTUATES is off because this command RETRAINS and a single draw
        # has recorded scatter ~7-10x the SE the bands use — four of five
        # recorded corrected-basis retrains of this recipe land in this band.
        (0.0393, "HALT", 3),
        (0.02, "HALT", 3),
        (0.0, "HALT", 3),
        (-0.05, "HALT", 3),
    ],
)
def test_classify_verdict_bands(ic, expected_verdict, expected_exit):
    verdict, exit_code = classify_verdict(ic)
    assert verdict == expected_verdict
    assert exit_code == expected_exit


def test_the_bands_are_derived_from_a_RECORDED_measurement():
    """Hard-pin both constants AND the measurement they come from.

    The previous version pinned 0.111/0.08 as "ADR-002 §5.1" without recording
    what they were derived from. ADR-028 then invalidated that anchor (v7's
    0.139116) and nothing connected the two, so the bands survived their own
    basis — and would have halted a healthy book on the first real run.

    Pinning the derivation as well as the values means a future rebaseline
    changes ONE number and this test names every band that must move with it.
    """
    from sibyl.cli.equities_revalidate import THRESHOLD_BASIS

    ref = THRESHOLD_BASIS["reference_rank_ic"]
    se = THRESHOLD_BASIS["se_mean"]
    assert PASS_THRESHOLD == pytest.approx(ref - 2 * se, abs=5e-4)
    assert HALT_THRESHOLD == pytest.approx(ref - 4 * se, abs=5e-4)
    # And the retired numbers must not come back.
    assert PASS_THRESHOLD != pytest.approx(0.111)
    assert HALT_THRESHOLD != pytest.approx(0.08)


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
    # DERIVED from the band, not a literal. The previous 0.10 was chosen for
    # the retired thresholds and became a PASS when the bands were restated —
    # the test would have silently stopped exercising the WARN path.
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=PASS_THRESHOLD - 0.001)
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
def test_halt_verdict_does_NOT_write_the_sentinel_while_actuation_is_off(mock_persist, tmp_path):
    """The verdict is honest; the actuation is withheld.

    Renamed from `test_halt_verdict_writes_ipc_sentinel`, which asserted the
    behaviour that would have stopped live trading on ordinary retrain noise.
    """
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=HALT_THRESHOLD - 0.001)
    with patch("sibyl.ipc.bridge.DXBridge") as mock_bridge_cls:
        mock_bridge = MagicMock()
        mock_bridge_cls.return_value = mock_bridge
        exit_code = revalidate_impl(
            tag="testhalt",
            use_existing=True,
            model_dir="models/equities_v7",
            project_root=project_root,
        )
    from sibyl.cli.equities_revalidate import EXIT_HALT_ADVISORY

    assert exit_code == EXIT_HALT_ADVISORY
    mock_bridge.write_halt.assert_not_called()
    args, _ = mock_persist.call_args
    assert args[1] == "HALT", "the reading is still recorded as HALT"


@patch("sibyl.cli.equities_revalidate._persist_verdict")
def test_the_sentinel_IS_written_when_actuation_is_enabled(mock_persist, tmp_path):
    """The actuation path still works — it is gated, not deleted.

    Without this, turning HALT_ACTUATES on later would be unexercised code.
    """
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=HALT_THRESHOLD - 0.001)
    with patch("sibyl.cli.equities_revalidate.HALT_ACTUATES", True):
        with patch("sibyl.ipc.bridge.DXBridge") as mock_bridge_cls:
            mock_bridge = MagicMock()
            mock_bridge_cls.return_value = mock_bridge
            revalidate_impl(
                tag="testhalt_actuating",
                use_existing=True,
                model_dir="models/equities_v7",
                project_root=project_root,
            )
    mock_bridge.write_halt.assert_called_once()
    halt_reason = mock_bridge.write_halt.call_args[0][0]
    assert "IC<" in halt_reason
    assert f"{HALT_THRESHOLD - 0.001:.6f}" in halt_reason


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
