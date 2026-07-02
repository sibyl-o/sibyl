"""Tests for the validator decision/outcome SSL ledger."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.markets.base import Side
from sibyl.trading.claude_signal_validator import (
    ClaudeSignalValidator,
    ClaudeValidationResult,
    ClaudeValidatorConfig,
    ValidationDecision,
)
from sibyl.trading.signal import Signal
from sibyl.trading.validator_outcome_ledger import (
    ValidatorOutcomeRecorder,
    compute_yes_prob,
    load_outcomes,
    record_decision,
    summarize,
)


def _signal(contract_id: str = "KXNFL-26-KC", side: Side = Side.YES) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=side,
        quantity=10,
        price_cents=55,
        edge_cents=7,
        model_prob=0.62,
        confidence=0.85,
        strategy="directional",
    )


def _result(
    decision: ValidationDecision = ValidationDecision.APPROVE,
    *,
    reasoning: str = "looks good",
    suggested_quantity: int | None = None,
    from_cache: bool = False,
) -> ClaudeValidationResult:
    return ClaudeValidationResult(
        decision=decision,
        confidence=0.7,
        reasoning=reasoning,
        suggested_quantity=suggested_quantity,
        from_cache=from_cache,
        api_latency_ms=12.3,
    )


def _settlement(
    contract_id: str = "KXNFL-26-KC",
    *,
    outcome: bool = True,
    pnl: int = 350,
    domain: str = "nfl",
) -> SettlementEvent:
    return SettlementEvent(
        contract_id=contract_id,
        predicted_prob=0.62,
        outcome=outcome,
        realized_pnl_cents=pnl,
        side="yes",
        domain=domain,
        settled_at=datetime.now(UTC),
    )


class TestRecordDecision:
    def test_writes_one_row(self, tmp_path: Path):
        ledger = tmp_path / "decisions.jsonl"
        record_decision(_signal(), _result(), decisions_path=ledger)
        rows = [json.loads(line) for line in ledger.read_text().strip().splitlines()]
        assert len(rows) == 1
        row = rows[0]
        assert row["contract_id"] == "KXNFL-26-KC"
        assert row["decision"] == "approve"
        assert row["confidence"] == 0.7
        assert row["signal"]["quantity"] == 10
        assert row["signal"]["model_prob"] == 0.62

    def test_appends_multiple(self, tmp_path: Path):
        ledger = tmp_path / "decisions.jsonl"
        record_decision(_signal(), _result(), decisions_path=ledger)
        record_decision(_signal(), _result(ValidationDecision.REJECT), decisions_path=ledger)
        rows = [json.loads(line) for line in ledger.read_text().strip().splitlines()]
        assert [r["decision"] for r in rows] == ["approve", "reject"]

    def test_reduce_with_suggested_quantity(self, tmp_path: Path):
        ledger = tmp_path / "decisions.jsonl"
        record_decision(
            _signal(),
            _result(ValidationDecision.REDUCE, suggested_quantity=5),
            decisions_path=ledger,
        )
        row = json.loads(ledger.read_text().strip().splitlines()[0])
        assert row["decision"] == "reduce"
        assert row["suggested_quantity"] == 5

    def test_creates_parent_dir(self, tmp_path: Path):
        ledger = tmp_path / "deep" / "nested" / "decisions.jsonl"
        record_decision(_signal(), _result(), decisions_path=ledger)
        assert ledger.exists()

    def test_model_id_from_signal_metadata(self, tmp_path: Path):
        # Plan item #2: signals that set metadata["model_id"] surface it
        # in the decision-row snapshot so the eventual outcome row carries
        # the tag for the tournament's per-challenger filter.
        ledger = tmp_path / "decisions.jsonl"
        sig = _signal()
        sig.metadata["model_id"] = "crypto_tft_v17"
        record_decision(sig, _result(), decisions_path=ledger)
        row = json.loads(ledger.read_text().strip())
        assert row["signal"]["model_id"] == "crypto_tft_v17"

    def test_model_id_absent_yields_none(self, tmp_path: Path):
        # Legacy strategies (no model_id in metadata) leave the snapshot
        # field as None so downstream consumers can skip cleanly.
        ledger = tmp_path / "decisions.jsonl"
        record_decision(_signal(), _result(), decisions_path=ledger)
        row = json.loads(ledger.read_text().strip())
        assert row["signal"]["model_id"] is None

    def test_snapshot_captures_calibrated_prob(self, tmp_path: Path):
        # When the crypto rolling recal is APPLIED, metadata carries the
        # pre-rolling (static-calibrated) prob; persisting it lets the rolling
        # refit bucket on the static prob instead of its own emitted output.
        ledger = tmp_path / "decisions.jsonl"
        sig = _signal()
        sig.metadata["calibrated_prob"] = 0.41
        record_decision(sig, _result(), decisions_path=ledger)
        row = json.loads(ledger.read_text().strip())
        assert row["signal"]["calibrated_prob"] == 0.41

    def test_snapshot_omits_calibrated_prob_when_absent(self, tmp_path: Path):
        # Non-rolling signals (every other domain, shadow-mode crypto) don't
        # carry it → the field is simply absent, not None-noise.
        ledger = tmp_path / "decisions.jsonl"
        record_decision(_signal(), _result(), decisions_path=ledger)
        row = json.loads(ledger.read_text().strip())
        assert "calibrated_prob" not in row["signal"]

    def test_snapshot_captures_rolling_recal_fields(self, tmp_path: Path):
        # Forward-shadow: the predictor records the rolling-adjusted prob + whether it
        # was applied; the snapshot must persist both so a forward shadow comparison
        # (rolling vs static vs outcome) is measurable from the ledger.
        ledger = tmp_path / "decisions.jsonl"
        sig = _signal()
        sig.metadata["rolling_adjusted_prob"] = 0.18
        sig.metadata["rolling_recal_applied"] = False
        record_decision(sig, _result(), decisions_path=ledger)
        row = json.loads(ledger.read_text().strip())["signal"]
        assert row["rolling_adjusted_prob"] == 0.18
        assert row["rolling_recal_applied"] is False

    def test_snapshot_omits_rolling_fields_when_absent(self, tmp_path: Path):
        ledger = tmp_path / "decisions.jsonl"
        record_decision(_signal(), _result(), decisions_path=ledger)
        row = json.loads(ledger.read_text().strip())["signal"]
        assert "rolling_adjusted_prob" not in row
        assert "rolling_recal_applied" not in row


class TestValidatorOutcomeRecorder:
    def test_emits_outcome_on_settlement_match(self, tmp_path: Path):
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        record_decision(_signal(), _result(), decisions_path=decisions)

        recorder = ValidatorOutcomeRecorder(
            decisions_path=decisions,
            outcomes_path=outcomes,
        )
        recorder.on_settlement(_settlement())

        rows = load_outcomes(outcomes)
        assert len(rows) == 1
        row = rows[0]
        assert row["contract_id"] == "KXNFL-26-KC"
        assert row["decision"] == "approve"
        assert row["outcome_correct"] is True  # side=yes + outcome=True
        assert row["realized_pnl_cents"] == 350
        assert row["domain"] == "nfl"

    def test_outcome_row_carries_model_id(self, tmp_path: Path):
        # Plan item #2: outcome rows expose model_id at the top level so
        # tournament scorers can filter cheaply without nested access.
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        sig = _signal()
        sig.metadata["model_id"] = "crypto_kan_v17"
        record_decision(sig, _result(), decisions_path=decisions)

        recorder = ValidatorOutcomeRecorder(
            decisions_path=decisions,
            outcomes_path=outcomes,
        )
        recorder.on_settlement(_settlement())

        rows = load_outcomes(outcomes)
        assert len(rows) == 1
        assert rows[0]["model_id"] == "crypto_kan_v17"

    def test_outcome_row_carries_rolling_recal_fields(self, tmp_path: Path):
        # Persistence-gap fix: the rolling shadow value + loop-safety pre-rolling prob
        # must reach validator_outcomes (flattened), or forward shadow validation and
        # loop-safe refit can't read them (the outcome ledger is what they consume).
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        sig = _signal()
        sig.metadata["model_id"] = "crypto_kan_v17"
        sig.metadata["rolling_adjusted_prob"] = 0.18
        sig.metadata["rolling_recal_applied"] = True
        sig.metadata["calibrated_prob"] = 0.46
        record_decision(sig, _result(), decisions_path=decisions)
        recorder = ValidatorOutcomeRecorder(decisions_path=decisions, outcomes_path=outcomes)
        recorder.on_settlement(_settlement())
        row = load_outcomes(outcomes)[0]
        assert row["rolling_adjusted_prob"] == 0.18
        assert row["rolling_recal_applied"] is True
        assert row["calibrated_prob"] == 0.46

    def test_outcome_row_omits_rolling_fields_for_non_cohort(self, tmp_path: Path):
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        record_decision(_signal(), _result(), decisions_path=decisions)
        recorder = ValidatorOutcomeRecorder(decisions_path=decisions, outcomes_path=outcomes)
        recorder.on_settlement(_settlement())
        row = load_outcomes(outcomes)[0]
        assert "rolling_adjusted_prob" not in row
        assert "rolling_recal_applied" not in row
        assert "calibrated_prob" not in row

    def test_outcome_row_model_id_none_for_legacy(self, tmp_path: Path):
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        record_decision(_signal(), _result(), decisions_path=decisions)

        recorder = ValidatorOutcomeRecorder(
            decisions_path=decisions,
            outcomes_path=outcomes,
        )
        recorder.on_settlement(_settlement())

        rows = load_outcomes(outcomes)
        assert len(rows) == 1
        assert rows[0]["model_id"] is None

    def test_no_match_no_write(self, tmp_path: Path):
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        record_decision(_signal("KXOTHER-1"), _result(), decisions_path=decisions)

        recorder = ValidatorOutcomeRecorder(
            decisions_path=decisions,
            outcomes_path=outcomes,
        )
        recorder.on_settlement(_settlement("KXNFL-26-KC"))

        assert load_outcomes(outcomes) == []

    def test_outcome_correct_yes_wrong(self, tmp_path: Path):
        # YES bet but contract settled NO → outcome_correct should be False.
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        record_decision(_signal(), _result(), decisions_path=decisions)

        recorder = ValidatorOutcomeRecorder(
            decisions_path=decisions,
            outcomes_path=outcomes,
        )
        recorder.on_settlement(_settlement(outcome=False, pnl=-300))

        row = load_outcomes(outcomes)[0]
        assert row["outcome_correct"] is False
        assert row["realized_pnl_cents"] == -300

    def test_multiple_decisions_for_same_contract_all_emit(self, tmp_path: Path):
        # Same contract validated twice (e.g. signal updated mid-game) →
        # both decisions get an outcome row.
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        record_decision(_signal(), _result(ValidationDecision.APPROVE), decisions_path=decisions)
        record_decision(_signal(), _result(ValidationDecision.REJECT), decisions_path=decisions)

        recorder = ValidatorOutcomeRecorder(
            decisions_path=decisions,
            outcomes_path=outcomes,
        )
        recorder.on_settlement(_settlement())

        rows = load_outcomes(outcomes)
        assert [r["decision"] for r in rows] == ["approve", "reject"]

    def test_index_refresh_on_append(self, tmp_path: Path):
        # Record one decision, settle, record another decision, settle.
        # The recorder watches (mtime, size) so even appends within the
        # filesystem's mtime resolution are picked up via size delta.
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        record_decision(_signal(), _result(), decisions_path=decisions)

        recorder = ValidatorOutcomeRecorder(
            decisions_path=decisions,
            outcomes_path=outcomes,
        )
        recorder.on_settlement(_settlement())  # 1 outcome row (approve)
        record_decision(_signal(), _result(ValidationDecision.REDUCE), decisions_path=decisions)
        recorder.on_settlement(_settlement())  # 2 more rows (approve + reduce)

        rows = load_outcomes(outcomes)
        assert len(rows) == 3
        assert sorted(r["decision"] for r in rows) == ["approve", "approve", "reduce"]


class TestSummarize:
    def test_per_decision_aggregation(self, tmp_path: Path):
        outcomes = tmp_path / "outcomes.jsonl"
        rows = [
            {
                "decision": "approve",
                "outcome_correct": True,
                "realized_pnl_cents": 200,
                "from_cache": False,
            },
            {
                "decision": "approve",
                "outcome_correct": True,
                "realized_pnl_cents": 100,
                "from_cache": True,
            },
            {
                "decision": "approve",
                "outcome_correct": False,
                "realized_pnl_cents": -300,
                "from_cache": False,
            },
            {
                "decision": "reject",
                "outcome_correct": True,
                "realized_pnl_cents": 0,
                "from_cache": False,
            },
            {
                "decision": "reject",
                "outcome_correct": False,
                "realized_pnl_cents": 0,
                "from_cache": False,
            },
        ]
        outcomes.write_text("\n".join(json.dumps(r) for r in rows))
        s = summarize(load_outcomes(outcomes))

        assert s["approve"]["n"] == 3
        assert s["approve"]["correct"] == 2
        assert s["approve"]["incorrect"] == 1
        assert s["approve"]["win_rate"] == 2 / 3
        assert s["approve"]["total_pnl_cents"] == 0  # +200 +100 -300
        assert s["approve"]["from_cache_pct"] == 1 / 3

        assert s["reject"]["n"] == 2
        assert s["reject"]["win_rate"] == 0.5

    def test_empty(self):
        assert summarize([]) == {}


class TestValidatorIntegrationLedgerWrite:
    """Validator.validate() should write a ledger row on every code path."""

    def test_disabled_passthrough_writes_ledger(self, tmp_path: Path):
        ledger = tmp_path / "decisions.jsonl"
        config = ClaudeValidatorConfig(enabled=False, api_key="")
        v = ClaudeSignalValidator(config, ledger_path=str(ledger))
        result = v.validate(_signal())
        assert result.decision == ValidationDecision.APPROVE
        rows = load_outcomes(ledger)
        assert len(rows) == 1
        assert rows[0]["decision"] == "approve"
        assert rows[0]["reasoning"] == "validator_disabled"

    def test_ledger_disabled_no_write(self, tmp_path: Path):
        ledger = tmp_path / "decisions.jsonl"
        config = ClaudeValidatorConfig(enabled=False, api_key="")
        v = ClaudeSignalValidator(config, ledger_enabled=False, ledger_path=str(ledger))
        v.validate(_signal())
        assert not ledger.exists()

    def test_api_error_path_writes_ledger(self, tmp_path: Path):
        ledger = tmp_path / "decisions.jsonl"
        config = ClaudeValidatorConfig(enabled=True, api_key="sk-ant-test")
        # Stub the client so messages.create raises.
        v = ClaudeSignalValidator(config, ledger_path=str(ledger))
        v._client = MagicMock()
        v._client.messages.create.side_effect = TimeoutError("boom")

        result = v.validate(_signal())
        assert result.decision == ValidationDecision.APPROVE
        assert "api_error" in result.reasoning
        rows = load_outcomes(ledger)
        assert len(rows) == 1
        assert "api_error" in rows[0]["reasoning"]


class TestLoadOutcomesBounded:
    """Bounded ledger read: domain / settled-window filters applied during parse.

    The crypto gate + dashboard paths read the ~10^5-row ledger on every call; the
    window params keep those reads bounded. The unfiltered call stays byte-identical
    for legacy callers (CLI summary, portal fallback).
    """

    @staticmethod
    def _write(tmp_path: Path, rows: list[dict]) -> Path:
        p = tmp_path / "outcomes.jsonl"
        p.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return p

    @staticmethod
    def _row(cid: str, *, domain: str = "crypto", settled_at: str | None = None) -> dict:
        row = {"contract_id": cid, "domain": domain, "signal_predicted_prob": 0.7}
        if settled_at is not None:
            row["settled_at"] = settled_at
        return row

    def test_unfiltered_read_returns_everything(self, tmp_path: Path):
        rows = [
            self._row("A", settled_at="2026-06-01T00:00:00+00:00"),
            self._row("B", domain="nfl", settled_at="2026-06-02T00:00:00+00:00"),
            self._row("C"),  # no settled_at at all
        ]
        assert len(load_outcomes(self._write(tmp_path, rows))) == 3

    def test_domain_filter(self, tmp_path: Path):
        rows = [
            self._row("A", settled_at="2026-06-01T00:00:00+00:00"),
            self._row("B", domain="nfl", settled_at="2026-06-01T00:00:00+00:00"),
        ]
        out = load_outcomes(self._write(tmp_path, rows), domain="crypto")
        assert [r["contract_id"] for r in out] == ["A"]

    def test_settled_window_bounds(self, tmp_path: Path):
        rows = [
            self._row("OLD", settled_at="2026-05-01T00:00:00+00:00"),
            self._row("IN", settled_at="2026-06-15T00:00:00+00:00"),
            self._row("NEW", settled_at="2026-07-15T00:00:00+00:00"),
        ]
        out = load_outcomes(
            self._write(tmp_path, rows),
            settled_since=datetime(2026, 6, 1, tzinfo=UTC),
            settled_until=datetime(2026, 7, 1, tzinfo=UTC),
        )
        assert [r["contract_id"] for r in out] == ["IN"]

    def test_window_bounds_are_inclusive(self, tmp_path: Path):
        rows = [self._row("EDGE", settled_at="2026-06-01T00:00:00+00:00")]
        out = load_outcomes(
            self._write(tmp_path, rows),
            settled_since=datetime(2026, 6, 1, tzinfo=UTC),
            settled_until=datetime(2026, 6, 1, tzinfo=UTC),
        )
        assert len(out) == 1

    def test_missing_or_bad_settled_at_excluded_when_window_active(self, tmp_path: Path):
        # Fail-closed: a row that cannot prove it is in-window never enters one.
        rows = [
            self._row("NOTS"),  # missing settled_at
            self._row("BADTS", settled_at="not-a-date"),
            self._row("OK", settled_at="2026-06-15T00:00:00+00:00"),
        ]
        out = load_outcomes(
            self._write(tmp_path, rows), settled_since=datetime(2026, 6, 1, tzinfo=UTC)
        )
        assert [r["contract_id"] for r in out] == ["OK"]

    def test_naive_row_timestamp_treated_as_utc(self, tmp_path: Path):
        rows = [self._row("NAIVE", settled_at="2026-06-15T00:00:00")]
        out = load_outcomes(
            self._write(tmp_path, rows), settled_since=datetime(2026, 6, 1, tzinfo=UTC)
        )
        assert len(out) == 1

    def test_naive_bound_treated_as_utc(self, tmp_path: Path):
        rows = [self._row("A", settled_at="2026-06-15T00:00:00+00:00")]
        out = load_outcomes(self._write(tmp_path, rows), settled_since=datetime(2026, 6, 1))
        assert len(out) == 1


class TestYesProbCoherence:
    """ADR-021 #24: decision snapshots + outcome rows carry side and yes_prob.

    ``model_prob`` is SIDE-RELATIVE (the bet-side confidence after the NO-side
    flip); the scorers read the calibrated P(YES) fail-closed, so the ledger
    must persist it. Forward-only — historical rows are never rewritten.
    """

    def test_snapshot_yes_prob_from_stamped_forecast_prob(self, tmp_path: Path):
        ledger = tmp_path / "decisions.jsonl"
        sig = _signal(side=Side.NO)
        sig.model_prob = 0.7  # P(NO) — the bet-side confidence
        sig.metadata["forecast_prob"] = 0.3  # the calibrated P(YES), stamped at emit
        record_decision(sig, _result(), decisions_path=ledger)
        row = json.loads(ledger.read_text().strip().splitlines()[0])
        assert row["signal"]["yes_prob"] == pytest.approx(0.3)
        assert row["signal"]["model_prob"] == pytest.approx(0.7)

    def test_snapshot_yes_prob_side_converted_without_stamp(self, tmp_path: Path):
        ledger = tmp_path / "decisions.jsonl"
        sig = _signal(side=Side.NO)
        sig.model_prob = 0.7
        record_decision(sig, _result(), decisions_path=ledger)
        row = json.loads(ledger.read_text().strip().splitlines()[0])
        assert row["signal"]["yes_prob"] == pytest.approx(0.3)  # 1 - P(NO)

    def test_snapshot_yes_prob_yes_side_equals_model_prob(self, tmp_path: Path):
        ledger = tmp_path / "decisions.jsonl"
        record_decision(_signal(side=Side.YES), _result(), decisions_path=ledger)
        row = json.loads(ledger.read_text().strip().splitlines()[0])
        assert row["signal"]["yes_prob"] == pytest.approx(0.62)

    def test_outcome_row_carries_side_and_yes_prob(self, tmp_path: Path):
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        sig = _signal(side=Side.NO)
        sig.model_prob = 0.8
        sig.metadata["forecast_prob"] = 0.2
        record_decision(sig, _result(), decisions_path=decisions)
        rec = ValidatorOutcomeRecorder(decisions_path=decisions, outcomes_path=outcomes)
        rec.on_settlement(_settlement(outcome=False, pnl=200))
        row = json.loads(outcomes.read_text().strip().splitlines()[0])
        assert row["side"] == "no"
        assert row["yes_prob"] == pytest.approx(0.2)
        # The legacy field is preserved unchanged (side-relative, for back-compat).
        assert row["signal_predicted_prob"] == pytest.approx(0.8)

    def test_outcome_row_side_converts_legacy_decision_snapshot(self, tmp_path: Path):
        # A PRE-FIX decision row (no yes_prob in the snapshot) settled after
        # deploy: the snapshot's side is authoritative, so side-conversion of
        # the side-relative model_prob is honest — not a guess.
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        legacy_decision = {
            "timestamp": datetime.now(UTC).isoformat(),
            "contract_id": "KXNFL-26-KC",
            "decision": "approve",
            "confidence": 0.7,
            "reasoning": "legacy",
            "suggested_quantity": None,
            "from_cache": False,
            "signal": {
                "side": "no",
                "quantity": 10,
                "price_cents": 45,
                "edge_cents": 7,
                "model_prob": 0.7,
                "confidence": 0.85,
                "strategy": "signal_ensemble",
            },
        }
        decisions.write_text(json.dumps(legacy_decision) + "\n")
        rec = ValidatorOutcomeRecorder(decisions_path=decisions, outcomes_path=outcomes)
        rec.on_settlement(_settlement(outcome=False, pnl=200))
        row = json.loads(outcomes.read_text().strip().splitlines()[0])
        assert row["side"] == "no"
        assert row["yes_prob"] == pytest.approx(0.3)

    def test_outcome_row_omits_yes_prob_for_unknown_side(self, tmp_path: Path):
        # A snapshot with a non-binary side cannot prove a convention: no
        # yes_prob is fabricated — the scorers will exclude + count the row.
        decisions = tmp_path / "decisions.jsonl"
        outcomes = tmp_path / "outcomes.jsonl"
        weird_decision = {
            "timestamp": datetime.now(UTC).isoformat(),
            "contract_id": "KXNFL-26-KC",
            "decision": "approve",
            "confidence": 0.7,
            "reasoning": "legacy",
            "suggested_quantity": None,
            "from_cache": False,
            "signal": {"side": "buy", "model_prob": 0.7},
        }
        decisions.write_text(json.dumps(weird_decision) + "\n")
        rec = ValidatorOutcomeRecorder(decisions_path=decisions, outcomes_path=outcomes)
        rec.on_settlement(_settlement(outcome=False, pnl=200))
        row = json.loads(outcomes.read_text().strip().splitlines()[0])
        assert "yes_prob" not in row
        assert row["side"] is None


class TestComputeYesProb:
    def test_stamped_forecast_prob_wins(self):
        assert compute_yes_prob(0.7, "no", 0.25) == pytest.approx(0.25)

    def test_no_side_conversion(self):
        assert compute_yes_prob(0.7, "no") == pytest.approx(0.3)
        assert compute_yes_prob(0.7, "Side.NO") == pytest.approx(0.3)
        assert compute_yes_prob(0.7, Side.NO) == pytest.approx(0.3)

    def test_yes_side_passthrough(self):
        assert compute_yes_prob(0.7, "yes") == pytest.approx(0.7)
        assert compute_yes_prob(0.7, Side.YES) == pytest.approx(0.7)

    def test_unknown_side_fails_closed(self):
        assert compute_yes_prob(0.7, "buy") is None
        assert compute_yes_prob(0.7, "") is None
        assert compute_yes_prob(0.7, None) is None

    def test_non_numeric_prob_fails_closed(self):
        assert compute_yes_prob(None, "no") is None
        assert compute_yes_prob("0.7", "no") is None
        assert compute_yes_prob(True, "no") is None

    def test_bool_forecast_prob_ignored(self):
        # bool is an int subclass — must not be treated as a probability.
        assert compute_yes_prob(0.7, "no", True) == pytest.approx(0.3)
