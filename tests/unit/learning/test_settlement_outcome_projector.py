"""Tests for the per-domain settlement → validator_outcomes poller.

The end-to-end test is the load-bearing one: it proves that projecting a
domain's settlements lets ``score_round_for_binary_challenger`` produce a
SCORED round (``ic`` not None, ``n_obs > 0``) instead of the DEGEN rounds the
binary tournaments record today.
"""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.learning.settlement_outcome_projector import (
    _PRODUCTION_MODEL_ID,
    BINARY_DOMAINS,
    project_domain_settlements,
)
from sibyl.research.tournament import score_round_for_binary_challenger


def _write_settlements(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _settlement(
    *,
    contract_id: str,
    domain: str = "economics",
    ts: str = "2026-06-05T12:00:00+00:00",
    predicted_prob: float | None = 0.7,
    outcome_yes: bool = True,
    side: str = "yes",
    model_id: str | None = None,
    realized_pnl_cents: int = 100,
) -> dict:
    row = {
        "timestamp": ts,
        "contract_id": contract_id,
        "outcome_yes": outcome_yes,
        "realized_pnl_cents": realized_pnl_cents,
        "predicted_prob": predicted_prob,
        "side": side,
        "entry_price_cents": 50,
        "quantity": 10,
        "edge_cents": 20,
        "strategy": "directional",
        "domain": domain,
        "confidence": 0.6,
    }
    if model_id is not None:
        row["model_id"] = model_id
    return row


def _read_outcomes(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_projects_settlement_to_outcome_row(tmp_path: Path):
    settlements = tmp_path / "settlements.jsonl"
    outcomes = tmp_path / "validator_outcomes.jsonl"
    _write_settlements(
        settlements,
        [
            _settlement(contract_id="KXPAYROLLS-26MAR-T150", predicted_prob=0.8, outcome_yes=True),
            _settlement(contract_id="KXPAYROLLS-26APR-T200", predicted_prob=0.3, outcome_yes=False),
        ],
    )
    counts = project_domain_settlements(
        domain="economics", settlements_path=settlements, outcomes_path=outcomes
    )
    assert counts["domain_rows"] == 2
    assert counts["written"] == 2

    rows = _read_outcomes(outcomes)
    assert len(rows) == 2
    r0 = rows[0]
    assert r0["domain"] == "economics"
    assert r0["contract_id"] == "KXPAYROLLS-26MAR-T150"
    assert r0["signal_predicted_prob"] == 0.8
    assert r0["actual_outcome_yes"] is True
    # settled_at preserves the settlement timestamp (NOT now) for honest windows.
    assert r0["settled_at"] == "2026-06-05T12:00:00+00:00"
    # Default model_id is the domain's production model.
    assert r0["model_id"] == _PRODUCTION_MODEL_ID["economics"]


def test_idempotent_rerun_writes_nothing(tmp_path: Path):
    settlements = tmp_path / "settlements.jsonl"
    outcomes = tmp_path / "validator_outcomes.jsonl"
    _write_settlements(settlements, [_settlement(contract_id="KXNHL-26-VGK")])

    first = project_domain_settlements(
        domain="economics", settlements_path=settlements, outcomes_path=outcomes
    )
    assert first["written"] == 1
    second = project_domain_settlements(
        domain="economics", settlements_path=settlements, outcomes_path=outcomes
    )
    assert second["written"] == 0
    assert second["already_projected"] == 1
    # The outcomes file was not duplicated.
    assert len(_read_outcomes(outcomes)) == 1


def test_domain_filter_excludes_other_domains(tmp_path: Path):
    settlements = tmp_path / "settlements.jsonl"
    outcomes = tmp_path / "validator_outcomes.jsonl"
    _write_settlements(
        settlements,
        [
            _settlement(contract_id="KXNHL-26-VGK", domain="nhl"),
            _settlement(contract_id="KXBTC-26JUN", domain="crypto"),
            _settlement(contract_id="KXHIGHNY-26JUN06", domain="weather"),
        ],
    )
    counts = project_domain_settlements(
        domain="nhl", settlements_path=settlements, outcomes_path=outcomes
    )
    assert counts["domain_rows"] == 1
    rows = _read_outcomes(outcomes)
    assert len(rows) == 1
    assert rows[0]["domain"] == "nhl"


def test_unscoreable_row_skipped_but_checkpointed(tmp_path: Path):
    """A null predicted_prob can't be Brier-scored — not written, but the key is
    checkpointed so it is never retried (settlements.jsonl rows are immutable)."""
    settlements = tmp_path / "settlements.jsonl"
    outcomes = tmp_path / "validator_outcomes.jsonl"
    _write_settlements(
        settlements,
        [
            _settlement(contract_id="KXNHL-26-A", predicted_prob=None),
            _settlement(contract_id="KXNHL-26-B", predicted_prob=0.6),
        ],
    )
    counts = project_domain_settlements(
        domain="economics", settlements_path=settlements, outcomes_path=outcomes
    )
    assert counts["unscoreable"] == 1
    assert counts["written"] == 1
    # Re-run: both seen → nothing new, including the unscoreable one.
    rerun = project_domain_settlements(
        domain="economics", settlements_path=settlements, outcomes_path=outcomes
    )
    assert rerun["written"] == 0
    assert rerun["already_projected"] == 2


def test_model_id_resolution_precedence(tmp_path: Path):
    settlements = tmp_path / "settlements.jsonl"
    outcomes = tmp_path / "validator_outcomes.jsonl"
    _write_settlements(
        settlements,
        [
            _settlement(contract_id="A", domain="nhl", model_id="row_model"),  # row's own
            _settlement(contract_id="B", domain="nhl"),  # falls to domain default
        ],
    )
    # No explicit override → row model wins for A, domain default for B.
    project_domain_settlements(domain="nhl", settlements_path=settlements, outcomes_path=outcomes)
    rows = {r["contract_id"]: r for r in _read_outcomes(outcomes)}
    assert rows["A"]["model_id"] == "row_model"
    assert rows["B"]["model_id"] == _PRODUCTION_MODEL_ID["nhl"]

    # Explicit override beats everything (fresh files).
    out2 = tmp_path / "out2.jsonl"
    project_domain_settlements(
        domain="nhl",
        settlements_path=settlements,
        outcomes_path=out2,
        checkpoint_path=tmp_path / "ck2.json",
        model_id="forced",
    )
    assert all(r["model_id"] == "forced" for r in _read_outcomes(out2))


def test_outcome_correct_side_logic(tmp_path: Path):
    settlements = tmp_path / "settlements.jsonl"
    outcomes = tmp_path / "validator_outcomes.jsonl"
    _write_settlements(
        settlements,
        [
            _settlement(contract_id="yes_win", side="yes", outcome_yes=True),
            _settlement(contract_id="no_win", side="no", outcome_yes=False),
            _settlement(contract_id="yes_lose", side="yes", outcome_yes=False),
        ],
    )
    project_domain_settlements(
        domain="economics", settlements_path=settlements, outcomes_path=outcomes
    )
    rows = {r["contract_id"]: r for r in _read_outcomes(outcomes)}
    assert rows["yes_win"]["outcome_correct"] is True
    assert rows["no_win"]["outcome_correct"] is True
    assert rows["yes_lose"]["outcome_correct"] is False


def test_missing_settlements_file_is_noop(tmp_path: Path):
    counts = project_domain_settlements(
        domain="nhl",
        settlements_path=tmp_path / "does_not_exist.jsonl",
        outcomes_path=tmp_path / "out.jsonl",
    )
    assert counts["domain_rows"] == 0
    assert counts["written"] == 0
    assert not (tmp_path / "out.jsonl").exists()


def test_binary_domains_excludes_crypto():
    assert "crypto" not in BINARY_DOMAINS
    assert BINARY_DOMAINS == {"nfl", "mlb", "nhl", "weather", "economics"}


def test_end_to_end_projected_outcomes_score_a_round(tmp_path: Path):
    """THE fix, proven: project economics settlements → the binary scorer
    produces a SCORED round (ic not None, n_obs > 0), not a DEGEN one."""
    settlements = tmp_path / "settlements.jsonl"
    outcomes = tmp_path / "validator_outcomes.jsonl"
    # Varied predicted_prob so n>=2 and pred_std>0 (a non-degenerate round).
    _write_settlements(
        settlements,
        [
            _settlement(
                contract_id="C1",
                ts="2026-06-05T10:00:00+00:00",
                predicted_prob=0.9,
                outcome_yes=True,
            ),
            _settlement(
                contract_id="C2",
                ts="2026-06-05T11:00:00+00:00",
                predicted_prob=0.2,
                outcome_yes=False,
            ),
            _settlement(
                contract_id="C3",
                ts="2026-06-05T12:00:00+00:00",
                predicted_prob=0.6,
                outcome_yes=True,
            ),
        ],
    )
    counts = project_domain_settlements(
        domain="economics", settlements_path=settlements, outcomes_path=outcomes
    )
    assert counts["written"] == 3

    # Baseline challenger (model_id_filter=None) consumes all economics rows.
    result = score_round_for_binary_challenger(
        challenger_name="economics_bayesian_v3_baseline",
        as_of="2026-06-06T00:00:00+00:00",
        domain="economics",
        window_days=7,
        outcomes_path=str(outcomes),
    )
    assert result.n_observations == 3
    assert result.ic is not None  # a real Brier-skill score, NOT a DEGEN round
    # Brier = mean((p - y)^2) over the 3 obs; ic = 1 - brier.
    expected_brier = ((0.9 - 1) ** 2 + (0.2 - 0) ** 2 + (0.6 - 1) ** 2) / 3
    assert abs(result.ic - (1.0 - expected_brier)) < 1e-9


# ── flywheel audit #4: contract-grained dedup + .gz + legacy checkpoint ──


def test_restart_resettlement_deduped_to_one_row(tmp_path: Path):
    """A contract re-settled across restarts carries a fresh timestamp each
    time; contract-grained dedup must collapse them to ONE outcome row instead
    of inflating the Brier sample (the 11x economics duplication)."""
    settlements = tmp_path / "settlements.jsonl"
    outcomes = tmp_path / "validator_outcomes.jsonl"
    _write_settlements(
        settlements,
        [
            _settlement(contract_id="KXCPI-26MAR-T3.3", ts="2026-06-09T20:05:00+00:00"),
            _settlement(contract_id="KXCPI-26MAR-T3.3", ts="2026-06-09T20:14:00+00:00"),
            _settlement(contract_id="KXCPI-26MAR-T3.3", ts="2026-06-09T20:39:00+00:00"),
        ],
    )
    counts = project_domain_settlements(
        domain="economics", settlements_path=settlements, outcomes_path=outcomes
    )
    assert counts["domain_rows"] == 3
    assert counts["written"] == 1  # not 3
    assert counts["already_projected"] == 2
    assert len(_read_outcomes(outcomes)) == 1


def test_legacy_ts_pipe_cid_checkpoint_not_reprojected(tmp_path: Path):
    """A checkpoint written under the legacy ``ts|cid`` grain must dedup against
    the new contract-grained keys — no re-projection flood on changeover."""
    settlements = tmp_path / "settlements.jsonl"
    outcomes = tmp_path / "validator_outcomes.jsonl"
    ckpt = tmp_path / "settlement_outcomes_ckpt_economics.json"
    _write_settlements(
        settlements,
        [_settlement(contract_id="KXCPI-26MAR-T3.3", ts="2026-06-09T20:05:00+00:00")],
    )
    # Seed a legacy-format checkpoint key for this contract.
    ckpt.write_text(json.dumps({"projected": ["2026-06-09T20:05:00+00:00|KXCPI-26MAR-T3.3"]}))
    counts = project_domain_settlements(
        domain="economics",
        settlements_path=settlements,
        outcomes_path=outcomes,
        checkpoint_path=ckpt,
    )
    assert counts["written"] == 0
    assert counts["already_projected"] == 1
    assert not outcomes.exists() or len(_read_outcomes(outcomes)) == 0


def test_reads_rotated_gz_archive(tmp_path: Path):
    """Rows rotated into a .gz sibling must still be projected (MLB's 30 rows
    were lost to rotation before the poller shipped)."""
    import gzip

    settlements = tmp_path / "settlements.jsonl"
    outcomes = tmp_path / "validator_outcomes.jsonl"
    # Live file has one fresh row; the archive holds an older one.
    _write_settlements(settlements, [_settlement(contract_id="KXNHL-26-LIVE")])
    gz = tmp_path / "settlements.jsonl.1.gz"
    with gzip.open(gz, "wt") as fh:
        fh.write(json.dumps(_settlement(contract_id="KXNHL-26-ROTATED")) + "\n")

    counts = project_domain_settlements(
        domain="economics", settlements_path=settlements, outcomes_path=outcomes
    )
    cids = {r["contract_id"] for r in _read_outcomes(outcomes)}
    assert cids == {"KXNHL-26-LIVE", "KXNHL-26-ROTATED"}
    assert counts["written"] == 2


def test_settlement_key_is_contract_grained():
    from sibyl.learning.settlement_outcome_projector import _normalize_key, _settlement_key

    assert _settlement_key({"contract_id": "X", "timestamp": "t1"}) == "X"
    assert _settlement_key({"contract_id": "X", "timestamp": "t2"}) == "X"  # ts-independent
    assert _settlement_key({"timestamp": "t1"}) is None  # no contract
    # Legacy ts|cid keys normalize to the bare contract id.
    assert _normalize_key("2026-06-09T20:05:00+00:00|KXCPI-26MAR-T3.3") == "KXCPI-26MAR-T3.3"
    assert _normalize_key("KXCPI-26MAR-T3.3") == "KXCPI-26MAR-T3.3"
    # Defensive: a contract_id containing '|' (none today) must NOT be
    # truncated — the head isn't a timestamp, so the whole key is kept.
    # A naive rsplit('|', 1)[-1] would alias "WEIRD|CID" → "CID".
    assert _normalize_key("WEIRD|CID") == "WEIRD|CID"
    # And a legacy prefix in front of a pipe-bearing cid keeps the full cid.
    assert _normalize_key("2026-06-09T20:05:00+00:00|WEIRD|CID") == "WEIRD|CID"
