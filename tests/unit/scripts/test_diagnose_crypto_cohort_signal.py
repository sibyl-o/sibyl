import importlib.util
import json
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "diag", Path("scripts/diagnose_crypto_cohort_signal.py")
)
diag = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(diag)


def _row(model_id, cid, p, y):
    return {
        "domain": "crypto",
        "model_id": model_id,
        "contract_id": cid,
        "signal_predicted_prob": p,
        "actual_outcome_yes": y,
        "settled_at": "2026-07-01T00:00:00+00:00",
    }


def test_load_outcomes_filters_non_crypto_and_bad_probs(tmp_path):
    f = tmp_path / "o.jsonl"
    lines = [
        _row("crypto_tft_v17", "KXBTC-1", 0.5, 1),
        {**_row("crypto_tft_v17", "KXBTC-2", None, 0), "signal_predicted_prob": None},
        {**_row("nfl_v4", "KXNFL-1", 0.5, 1), "domain": "nfl"},
    ]
    f.write_text("\n".join(json.dumps(r) for r in lines))
    rows = diag.load_outcomes(str(f))
    assert len(rows) == 1
    assert rows[0]["contract_id"] == "KXBTC-1"


def test_diagnose_reports_no_signal_on_near_constant(tmp_path):
    # every member predicts ~0.5 on a balanced outcome stream => no signal
    rows = []
    for m in ["crypto_tft_v17", "crypto_mamba_v17"]:
        for i in range(60):
            rows.append(_row(m, f"KXBTC-{i}", 0.5 + 0.001 * (i % 2), i % 2))
    out = diag.diagnose(
        rows,
        members=["crypto_tft_v17", "crypto_mamba_v17"],
        block=5,
        n_boot=100,
        seed=1,
    )
    assert out["verdict"] == "NO_SIGNAL"
    assert out["members"]["crypto_tft_v17"]["distribution"]["near_constant"] is True


def test_load_outcomes_rejects_bool_probs(tmp_path):
    # bool is an int subclass — a legacy True/False prob row (ADR-021 #24) must
    # be dropped, not coerced to 1.0/0.0.
    f = tmp_path / "o.jsonl"
    lines = [
        _row("crypto_tft_v17", "KXBTC-1", 0.5, 1),
        {**_row("crypto_tft_v17", "KXBTC-2", 0.6, 0), "signal_predicted_prob": True},
        {**_row("crypto_tft_v17", "KXBTC-3", 0.6, 0), "signal_predicted_prob": 1.5},  # out of range
    ]
    f.write_text("\n".join(json.dumps(r) for r in lines))
    rows = diag.load_outcomes(str(f))
    assert [r["contract_id"] for r in rows] == ["KXBTC-1"]


def test_diagnose_mixed_when_one_member_skilled_and_another_inverted():
    # member A genuinely skilled; member B confidently backwards (polarity
    # inverted). Verdict must surface BOTH, not hide the broken member.
    rows = []
    for i in range(80):
        y = i % 2
        rows.append(_row("crypto_tft_v17", f"KXBTC-A{i}", 0.85 if y else 0.15, y))  # skilled
        rows.append(_row("crypto_mamba_v17", f"KXBTC-B{i}", 0.15 if y else 0.85, y))  # inverted
    out = diag.diagnose(
        rows,
        members=["crypto_tft_v17", "crypto_mamba_v17"],
        block=5,
        n_boot=300,
        seed=2,
    )
    assert out["any_polarity_inverted"] is True
    assert out["verdict"] == "MIXED_SIGNAL_REVIEW_BROKEN"


def test_diagnose_recalibratable_when_ranked_but_miscalibrated():
    # A member that RANKS contracts well but predicts on a compressed near-zero
    # scale (bad Brier, positive rank-IC) — the real crypto v17 case. The
    # verdict must be RECALIBRATABLE_SIGNAL, not NO_SIGNAL / BROKEN_CALIBRATION.
    rows = []
    for i in range(120):
        y = 1 if (i % 4 == 0) else 0  # base rate 0.25
        p = 0.02 + 0.06 * y + 0.0001 * i  # ranks y, but severely under-predicts
        rows.append(_row("crypto_tft_v17", f"KXBTC-{i}", p, y))
    out = diag.diagnose(rows, members=["crypto_tft_v17"], block=10, n_boot=400, seed=4)
    assert out["any_rank_signal"] is True
    assert out["members"]["crypto_tft_v17"]["brier_skill"] < 0  # Brier says "broken"
    assert out["verdict"] == "RECALIBRATABLE_SIGNAL"
