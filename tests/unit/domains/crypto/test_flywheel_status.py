"""Tests for the crypto bracket flywheel funnel reporter."""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.domains.crypto.flywheel_status import compute_flywheel_status

AS_OF = "2026-06-02T00:00:00+00:00"
SETTLED = "2026-06-01T12:00:00+00:00"


def _decision(cid: str, model_id: str) -> dict:
    return {
        "contract_id": cid,
        "timestamp": "2026-06-01T10:00:00+00:00",
        "signal": {"model_id": model_id, "model_prob": 0.4},
    }


def _outcome(cid: str, model_id: str, prob: float, yes: bool) -> dict:
    return {
        "contract_id": cid,
        "domain": "crypto",
        "model_id": model_id,
        "settled_at": SETTLED,
        "signal_predicted_prob": prob,
        "actual_outcome_yes": yes,
    }


def _write(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_funnel_counts_and_pending(tmp_path):
    dec = tmp_path / "decisions.jsonl"
    out = tmp_path / "outcomes.jsonl"
    models = ["crypto_tft_v17", "crypto_mamba_v17"]
    # 3 contracts decided by both challengers; only 2 settled.
    drows = []
    for cid in ("KXBTC-26MAY2917-B73500", "KXBTC-26MAY2917-B74500", "KXETH-26MAY2917-B2080"):
        for m in models:
            drows.append(_decision(cid, m))
    _write(dec, drows)
    orows = []
    for cid in ("KXBTC-26MAY2917-B73500", "KXBTC-26MAY2917-B74500"):
        for m in models:
            orows.append(_outcome(cid, m, 0.6, True))
    _write(out, orows)

    status = compute_flywheel_status(
        model_ids=models, as_of=AS_OF, decisions_path=str(dec), outcomes_path=str(out)
    )
    assert status.distinct_contracts_decided == 3
    assert status.distinct_contracts_settled == 2
    assert status.pending_settlement == 1  # KXETH not settled
    assert status.total_decisions == 6  # 3 contracts × 2 challengers
    assert status.total_outcomes == 4

    by_model = {c.model_id: c for c in status.challengers}
    assert by_model["crypto_tft_v17"].decisions == 3
    assert by_model["crypto_tft_v17"].settled_outcomes == 2
    assert by_model["crypto_tft_v17"].last_settled_at == SETTLED


def test_ignores_non_crypto_rows(tmp_path):
    dec = tmp_path / "d.jsonl"
    out = tmp_path / "o.jsonl"
    _write(
        dec,
        [
            _decision("KXBTC-26MAY2917-B73500", "crypto_tft_v17"),
            _decision("KXNHLGAME-26MAY29-TOR", "nhl_v1"),
        ],
    )
    _write(out, [])
    status = compute_flywheel_status(
        model_ids=["crypto_tft_v17"], as_of=AS_OF, decisions_path=str(dec), outcomes_path=str(out)
    )
    assert status.distinct_contracts_decided == 1  # NHL ignored
    assert status.pending_settlement == 1


def test_missing_files_empty_status(tmp_path):
    status = compute_flywheel_status(
        model_ids=["crypto_tft_v17"],
        as_of=AS_OF,
        decisions_path=str(tmp_path / "none.jsonl"),
        outcomes_path=str(tmp_path / "none2.jsonl"),
    )
    assert status.total_decisions == 0
    assert status.pending_settlement == 0
    assert status.challengers[0].ic is None


def test_to_dict_serializable(tmp_path):
    status = compute_flywheel_status(
        model_ids=["crypto_tft_v17"],
        as_of=AS_OF,
        decisions_path=str(tmp_path / "n.jsonl"),
        outcomes_path=str(tmp_path / "n2.jsonl"),
    )
    d = status.to_dict()
    json.dumps(d)  # must be JSON-serializable for the dashboard endpoint
    assert d["domain"] == "crypto"
    assert isinstance(d["challengers"], list)
