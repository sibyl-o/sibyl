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
    EXIT_BROKEN,
    EXIT_HALT,
    EXIT_HALT_ADVISORY,
    EXIT_PASS,
    HALT_THRESHOLD,
    PASS_THRESHOLD,
    _config_hash_from_metadata,
    _extract_ic,
    classify_verdict,
    revalidate_impl,
)


def _executable_source(src: str) -> str:
    """Function source with its docstring and `#` comments removed.

    An assertion over raw source cannot tell "raises EXIT_HALT" from "explains
    why it does not raise EXIT_HALT" — the same trap `_executable_lines` in the
    runner suite solves the same way.
    """
    import ast
    import textwrap

    tree = ast.parse(textwrap.dedent(src))
    fn = tree.body[0]
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body  # type: ignore[arg-type]
    out = []
    for node in body:
        for line in ast.unparse(node).splitlines():
            out.append(line.split("  #", 1)[0])
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Pure verdict classifier — exhaustive band coverage.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ic, expected_verdict, expected_exit",
    [
        # THE RETIRED BANDS ARE DELIBERATELY STILL LIVE (PASS 0.111 / HALT 0.08).
        #
        # A restatement onto the ADR-028 corrected reference was written and then
        # WITHDRAWN: it needed TODOS VS-20 plus an operator-signed pre-registration
        # ID, and it was independently mis-scaled (the SE it used is a within-run
        # dispersion; this command retrains, and a fresh draw's scatter is 7-10x
        # larger) and mis-centred (the anchor was the largest draw on record).
        # Until VS-20 lands the honest state is a visibly retired band, so these
        # cases pin the RETIRED thresholds — and that every realistic corrected-
        # basis reading falls below them, which is why HALT_AUTHORITY is off.
        # PASS band (>= 0.111).
        (0.111, "PASS", 0),
        (0.139, "PASS", 0),  # the retired figure passes its own retired bar
        (0.50, "PASS", 0),
        # WARN band ([0.08, 0.111)).
        (0.1109, "WARN", 1),
        (0.08, "WARN", 1),  # boundary — HALT_THRESHOLD itself is WARN
        # HALT band (< 0.08). Exit 3 = ADVISORY: classified, NOT actuated.
        # Every corrected-basis observation that exists lands here, including
        # the deployed artifact and a healthy retrain of the current recipe.
        (0.0799, "HALT", 3),
        (0.0563, "HALT", 3),  # a healthy recipe retrain on the corrected basis
        (0.0474, "HALT", 3),  # the DEPLOYED artifact's own corrected rank IC
        (0.02, "HALT", 3),
        (0.0, "HALT", 3),
        (-0.05, "HALT", 3),
    ],
)
def test_classify_verdict_bands(ic, expected_verdict, expected_exit):
    verdict, exit_code = classify_verdict(ic)
    assert verdict == expected_verdict
    assert exit_code == expected_exit


def test_the_bands_are_NOT_derived_from_the_recorded_measurement_and_say_so():
    """The inverse of what this once pinned, and deliberately.

    It used to assert PASS/HALT == reference -2SE/-4SE, pinning a restatement
    that has since been withdrawn (ungoverned, and mis-scaled by 7-10x besides).
    The corrected measurement is still recorded — VS-20 should not have to
    re-derive it — but it no longer feeds the bands, and the module must SAY so
    in a field rather than leave a reader to infer it from two numbers that
    happen not to line up.
    """
    from sibyl.cli.equities_revalidate import THRESHOLD_BASIS

    assert PASS_THRESHOLD == pytest.approx(0.111)
    assert HALT_THRESHOLD == pytest.approx(0.08)
    assert THRESHOLD_BASIS["live_bands_are_derived_from_this"] is False
    assert THRESHOLD_BASIS["live_pass_threshold"] == PASS_THRESHOLD
    assert THRESHOLD_BASIS["live_halt_threshold"] == HALT_THRESHOLD
    assert "RETIRED" in THRESHOLD_BASIS["live_band_basis"].upper()
    # The corrected reference survives, unspent, with its governance attached.
    ref, se = THRESHOLD_BASIS["reference_rank_ic"], THRESHOLD_BASIS["se_mean"]
    assert ref == pytest.approx(0.0563) and se == pytest.approx(0.00424)
    assert "VS-20" in THRESHOLD_BASIS["restatement_requires"]
    # And the withdrawn pair must not be live.
    assert PASS_THRESHOLD != pytest.approx(ref - 2 * se, abs=5e-4)
    assert HALT_THRESHOLD != pytest.approx(ref - 4 * se, abs=5e-4)


def test_se_mean_is_derived_from_the_reference_it_describes():
    """0.00424 was a retyped literal beside the three numbers it comes from.

    IR is mean/sd of the per-period rank IC (v7's own metadata pins the
    convention: 0.139116 / 0.131751 = 1.0559), so mean / IR / sqrt(n) is the
    within-run standard error of the n-period mean. The module now computes it
    from `reference_rank_ic`, `reference_ir` and `n_periods`, and says in a
    field what it is — the within-run SE, NOT the retrain noise floor the gate's
    statistic actually has. A rebaseline that edits one input can no longer
    leave a stale SE beside it.
    """
    import math

    from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS, THRESHOLD_BASIS

    tb = THRESHOLD_BASIS
    derived = tb["reference_rank_ic"] / tb["reference_ir"] / math.sqrt(tb["n_periods"])
    assert tb["se_mean"] == pytest.approx(derived, abs=5e-6)
    assert tb["se_mean"] == pytest.approx(0.00424)  # the figure every doc quotes
    assert tb["per_period_ic_sd"] == pytest.approx(
        tb["reference_rank_ic"] / tb["reference_ir"], abs=5e-5
    )
    # The derivation travels with the number, and names all three inputs.
    for token in ("reference_rank_ic", "reference_ir", "sqrt(n_periods)", "0.0563", "1.88", "50"):
        assert token in tb["se_mean_derivation"], f"derivation does not name {token}"
    # And the number is labelled for what it is NOT.
    assert "NOT the noise floor" in tb["se_mean_is"]
    # The reconciliation: the measured retrain dispersion sits beside it, each
    # figure with its derivation, and reproduces the two censuses it cites.
    measured = HALT_ACTUATION_BASIS["measured_retrain_dispersion"]
    assert measured["within_run_se_mean"] == tb["se_mean"]
    assert measured["operational_weeklies_sd_n5"] == pytest.approx(0.0369, abs=5e-5)  # TODOS VS-20
    assert measured["operational_weeklies_sd_n4"] == pytest.approx(0.0342, abs=5e-5)  # #2113 body
    assert measured["frozen_store_seed_sd_n3"] == pytest.approx(0.0278, abs=5e-5)  # both
    assert measured["quadrature_n4"] == pytest.approx(0.0440, abs=5e-5)  # #2113 body
    assert measured["quadrature_n5"] == pytest.approx(0.0462, abs=5e-5)  # TODOS VS-20
    for key in (
        "operational_weeklies_sd_n5",
        "operational_weeklies_sd_n4",
        "frozen_store_seed_sd_n3",
        "within_run_se_mean",
    ):
        assert measured[f"{key}_derivation"], f"{key} carries no derivation"
    assert measured["quadrature_derivation"]
    assert measured["ratio_across_draw_sd_to_se_mean"] == pytest.approx(
        measured["operational_weeklies_sd_n5"] / tb["se_mean"], abs=0.05
    )
    assert measured["ratio_across_draw_sd_to_se_mean"] > 7.0
    # `why_disarmed` quotes that ratio, so it is formatted from it.
    assert (
        f"~{measured['ratio_across_draw_sd_to_se_mean']}x" in HALT_ACTUATION_BASIS["why_disarmed"]
    )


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
def test_halt_verdict_does_NOT_write_the_sentinel_while_authority_is_suspended(
    mock_persist, tmp_path
):
    """The verdict is honest; the actuation is withheld.

    Renamed from `test_halt_verdict_writes_ipc_sentinel`, which asserted the
    behaviour that would have stopped live trading on ordinary retrain noise.
    The band still classifies and persists as HALT, pages `halt_demoted`, and
    exits 3 — its OWN code, not the WARN 1 (see EXIT_HALT_ADVISORY).
    """
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=HALT_THRESHOLD - 0.001)
    with patch("sibyl.ipc.bridge.DXBridge") as mock_bridge_cls:
        with patch("sibyl.monitoring.webhooks.WebhookNotifier") as mock_wh_cls:
            mock_bridge = MagicMock()
            mock_bridge_cls.return_value = mock_bridge
            mock_wh = MagicMock()
            mock_wh_cls.return_value = mock_wh
            exit_code = revalidate_impl(
                tag="testhalt",
                use_existing=True,
                model_dir="models/equities_v7",
                project_root=project_root,
            )
    from sibyl.cli.equities_revalidate import EXIT_HALT_ADVISORY, EXIT_WARN

    assert exit_code == EXIT_HALT_ADVISORY
    assert exit_code != EXIT_WARN, (
        "a suspended HALT must not wear the WARN code — one code with two "
        "meanings is the defect this module exists to fix"
    )
    mock_bridge.write_halt.assert_not_called()
    # While authority is suspended the PAGE is the halt.
    mock_wh.notify_sync.assert_called_once()
    _, kw = mock_wh.notify_sync.call_args
    assert kw["event_type"] == "revalidation.halt_demoted"
    assert "SUSPENDED" in kw["message"] and "VS-20" in kw["message"]
    # THE COUNT IN THE PAGE IS DERIVED, not typed. It read "four of the five"
    # while the module derived five of five; the string is now an f-string over
    # the same data, so it cannot drift from the evidence again.
    from sibyl.cli.equities_revalidate import HALT_ACTUATION_BASIS

    n_halt, n_draws = (
        HALT_ACTUATION_BASIS["n_draws_classified_halt"],
        HALT_ACTUATION_BASIS["n_draws"],
    )
    assert f"{n_halt} of the {n_draws} recorded corrected-basis draws" in kw["message"]
    assert "four of the five" not in kw["message"]
    args, _ = mock_persist.call_args
    assert args[1] == "HALT", "the reading is still recorded as HALT"


@patch("sibyl.cli.equities_revalidate._persist_verdict")
def test_demoted_page_failure_is_contained_and_escalated(mock_persist, tmp_path):
    """During the suspension the page IS the halt — a broken notifier must
    not change the exit contract, and must scream (panel F21, Kimi)."""
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=HALT_THRESHOLD - 0.001)
    with patch("sibyl.ipc.bridge.DXBridge") as mock_bridge_cls:
        with patch("sibyl.monitoring.webhooks.WebhookNotifier") as mock_wh_cls:
            mock_wh_cls.return_value.notify_sync.side_effect = RuntimeError("down")
            exit_code = revalidate_impl(
                tag="testhalt",
                use_existing=True,
                model_dir="models/equities_v7",
                project_root=project_root,
            )
    from sibyl.cli.equities_revalidate import EXIT_HALT_ADVISORY

    assert exit_code == EXIT_HALT_ADVISORY  # containment: the exit contract survives
    mock_bridge_cls.assert_not_called()
    args, _ = mock_persist.call_args
    assert args[1] == "HALT"


@patch("sibyl.cli.equities_revalidate._persist_verdict")
def test_demoted_row_notes_say_so(mock_persist, tmp_path):
    """The persisted row must self-describe the suspension (panel F21, 5 legs):
    verdict=HALT alone would imply a sentinel that was never written.

    `exit=advisory`, not `exit=warn` — the note has to name the code the run
    actually returned, or the row re-introduces the ambiguity exit 3 removes.
    """
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=HALT_THRESHOLD - 0.001)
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
    assert "exit=advisory" in kwargs["notes"]
    assert "exit=warn" not in kwargs["notes"]


@patch("sibyl.cli.equities_revalidate._persist_verdict")
def test_the_sentinel_IS_written_when_halt_authority_is_restored(mock_persist, tmp_path):
    """The actuation path still works — it is gated, not deleted.

    Without this, turning HALT_AUTHORITY on later would be unexercised code.
    With authority restored the original contract holds: exit 2, sentinel
    written, reason carries the IC, and no demotion page.
    """
    project_root = _write_metadata(tmp_path, "equities_v7", rank_ic=HALT_THRESHOLD - 0.001)
    with patch("sibyl.cli.equities_revalidate.HALT_AUTHORITY", True):
        with patch("sibyl.ipc.bridge.DXBridge") as mock_bridge_cls:
            with patch("sibyl.monitoring.webhooks.WebhookNotifier") as mock_wh_cls:
                mock_bridge = MagicMock()
                mock_bridge_cls.return_value = mock_bridge
                exit_code = revalidate_impl(
                    tag="testhalt_actuating",
                    use_existing=True,
                    model_dir="models/equities_v7",
                    project_root=project_root,
                )
    from sibyl.cli.equities_revalidate import EXIT_HALT

    assert exit_code == EXIT_HALT
    mock_bridge.write_halt.assert_called_once()
    halt_reason = mock_bridge.write_halt.call_args[0][0]
    assert "IC<" in halt_reason
    assert f"{HALT_THRESHOLD - 0.001:.6f}" in halt_reason
    mock_wh_cls.assert_not_called()  # restored authority: sentinel, not a page
    args, _ = mock_persist.call_args
    assert args[1] == "HALT"
    _, kwargs = mock_persist.call_args
    assert "halt_authority=suspended" not in kwargs["notes"]


# ---------------------------------------------------------------------------
# A BROKEN INSTRUMENT IS NOT A DECAY VERDICT.
#
# These three paths used to exit 2 — the code that means "the model decayed"
# and, once HALT_AUTHORITY is re-armed, stops live trading. Their old docstrings
# argued "a missing file is itself a signal and the safe action is HALT". That
# is the repo's standing rule inverted: a DETECTION is not a FAILURE, and the
# safe action for an unreadable instrument is to say so, not to claim a reading
# it never took.
#
# It was also incoherent while it lasted. With HALT_AUTHORITY False,
# `classify_verdict` cannot return EXIT_HALT for any input, so EVERY exit 2 this
# CLI emitted was an instrument failure wearing the actuating code. The runner
# rescued it (exit 2 without a fresh sentinel reads as BROKEN) — by accident of
# the sentinel check, and that accident expires the moment actuation returns.
# ---------------------------------------------------------------------------


def test_missing_metadata_json_is_BROKEN_not_a_decay_verdict(tmp_path):
    """No metadata.json → BROKEN (10), never 0 and never the HALT code.

    Renamed from `test_missing_metadata_json_returns_halt`, which pinned exit 2
    and argued for it. The two requirements are separable and both hold: it must
    not silently pass (an unread metrics file is not a PASS), and it must not
    claim decay (an unread metrics file is not evidence the model got worse — it
    is evidence we cannot tell).
    """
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
    assert exc_info.value.exit_code == EXIT_BROKEN
    assert exc_info.value.exit_code != EXIT_HALT, "must not borrow the actuating code"
    assert exc_info.value.exit_code != 0, "and must not silently pass"


def test_malformed_metadata_json_is_BROKEN_not_a_decay_verdict(tmp_path):
    """The other half of `_load_metadata` — unparseable JSON, same contract."""
    project_root = tmp_path
    model_dir = project_root / "models" / "equities_v7"
    model_dir.mkdir(parents=True)
    (model_dir / "metadata.json").write_text("{not json at all")
    import typer

    with pytest.raises(typer.Exit) as exc_info:
        revalidate_impl(
            tag="testmalformed",
            use_existing=True,
            model_dir="models/equities_v7",
            project_root=project_root,
        )
    assert exc_info.value.exit_code == EXIT_BROKEN


def test_extract_ic_failure_is_BROKEN_not_a_decay_verdict(tmp_path):
    """Metadata present but carrying no IC field → BROKEN, same reasoning.

    Renamed from `test_extract_ic_failure_returns_halt`. A metadata file whose
    metrics block lacks `rank_ic` tells us the training output changed shape,
    not that the ranker lost skill.
    """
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
    assert exit_code == EXIT_BROKEN
    assert exit_code not in (0, EXIT_HALT)


def test_a_missing_retrain_script_is_BROKEN(tmp_path):
    """The third path: `_retrain` could not even start."""
    import typer

    with pytest.raises(typer.Exit) as exc_info:
        revalidate_impl(
            tag="testnoscript",
            use_existing=False,
            model_dir="models/equities_v7",
            project_root=tmp_path,  # no scripts/ dir at all
        )
    assert exc_info.value.exit_code == EXIT_BROKEN


def test_a_failed_retrain_is_BROKEN_not_a_decay_verdict(tmp_path):
    """A retrain that exits non-zero produced no model, so it produced no reading.

    The old code called this "treat as HALT" — a pipeline crash rendered as
    evidence about the model's skill.
    """
    import typer

    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "retrain_equities_taskflow.sh").write_text("exit 1\n")
    with patch("sibyl.cli.equities_revalidate.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=1)
        with pytest.raises(typer.Exit) as exc_info:
            revalidate_impl(
                tag="testretrainfail",
                use_existing=False,
                model_dir="models/equities_v7",
                project_root=tmp_path,
            )
    assert exc_info.value.exit_code == EXIT_BROKEN


def test_a_retrain_that_produces_no_model_dir_is_BROKEN(tmp_path):
    """Taskflow returned 0 but the model directory is absent."""
    import typer

    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "retrain_equities_taskflow.sh").write_text("exit 0\n")
    with patch("sibyl.cli.equities_revalidate.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        with pytest.raises(typer.Exit) as exc_info:
            revalidate_impl(
                tag="testnomodeldir",
                use_existing=False,
                model_dir="models/equities_v7",
                project_root=tmp_path,
            )
    assert exc_info.value.exit_code == EXIT_BROKEN


def test_an_unexpected_crash_is_BROKEN_not_a_WARN(tmp_path):
    """An unhandled exception exits 1 — which the runner's `case` reads as WARN.

    So a crashed instrument would have paged as ":warning: WARN <tag>": a band
    verdict invented by a traceback, on the surface an operator reads. The Typer
    wrapper converts anything unexpected to BROKEN.
    """
    from sibyl.cli.equities_revalidate import revalidate_cmd

    with patch(
        "sibyl.cli.equities_revalidate.revalidate_impl",
        side_effect=RuntimeError("lightgbm segfaulted"),
    ):
        with pytest.raises(SystemExit) as exc_info:
            revalidate_cmd(tag="testcrash", use_existing=True, model_dir="models/equities_v7")
    assert exc_info.value.code == EXIT_BROKEN
    assert exc_info.value.code != 1, "a crash must not be reported as WARN"


def test_the_wrapper_passes_a_real_band_code_through_unchanged(tmp_path):
    """The crash guard must not swallow the verdicts it wraps.

    A blanket try/except that turned every exit into BROKEN would be the
    opposite bug — so pin that each band code and a deliberate typer.Exit both
    survive the wrapper untouched.
    """
    from sibyl.cli.equities_revalidate import revalidate_cmd

    for code in (EXIT_PASS, 1, EXIT_HALT_ADVISORY, EXIT_BROKEN):
        with patch("sibyl.cli.equities_revalidate.revalidate_impl", return_value=code):
            with pytest.raises(SystemExit) as exc_info:
                revalidate_cmd(tag="t", use_existing=True, model_dir="models/equities_v7")
        assert exc_info.value.code == code

    import typer

    with patch(
        "sibyl.cli.equities_revalidate.revalidate_impl",
        side_effect=typer.Exit(EXIT_BROKEN),
    ):
        with pytest.raises(SystemExit) as exc_info:
            revalidate_cmd(tag="t", use_existing=True, model_dir="models/equities_v7")
    assert exc_info.value.code == EXIT_BROKEN


def test_the_actuating_code_is_reserved_for_an_actuated_verdict():
    """Nothing but a HALT-with-sentinel may emit EXIT_HALT.

    While HALT_AUTHORITY is False, `classify_verdict` cannot produce it for ANY
    input — so if the CLI ever exits 2 today, something borrowed the code. Pin
    that the module's non-verdict paths do not.
    """
    from sibyl.cli import equities_revalidate as mod

    assert mod.EXIT_HALT == 2 and mod.EXIT_BROKEN == 10
    assert mod.EXIT_BROKEN not in (
        mod.EXIT_PASS,
        mod.EXIT_WARN,
        mod.EXIT_HALT,
        mod.EXIT_HALT_ADVISORY,
    )
    # The repaired paths, by source inspection: no instrument failure may RAISE
    # the actuating code again without this going red. Docstrings and comments
    # are stripped first — both helpers now NAME EXIT_HALT to explain why they
    # do not use it, and forbidding the mention rather than the use would go red
    # against the very prose that documents the fix.
    import ast
    import inspect
    import textwrap

    for fn in (mod._load_metadata, mod._retrain):
        src = inspect.getsource(fn)
        body = _executable_source(src)
        assert "EXIT_HALT" not in body, f"{fn.__name__} still raises the actuating code"
        assert "EXIT_BROKEN" in body, f"{fn.__name__} does not exit BROKEN"
        # And the docstring survives as the record of WHY.
        doc = ast.get_docstring(ast.parse(textwrap.dedent(src)).body[0]) or ""
        assert doc, f"{fn.__name__} lost the docstring that explains the code choice"

    # The `_extract_ic` failure branch lives in revalidate_impl, not in a helper.
    impl = _executable_source(inspect.getsource(mod.revalidate_impl))
    assert "return EXIT_HALT" not in impl, "the IC-extraction failure still returns HALT"
    assert "return EXIT_BROKEN" in impl
