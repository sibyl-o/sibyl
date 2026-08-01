"""`ValidatorOutcomeRecorder` must not retain the decisions ledger in memory.

It previously held a `contract_id -> list[parsed row]` dict rebuilt from the
whole file. On 2026-07-31 that file was 2.34 GB / 4,710,699 lines and a gc census
of the live crypto paper daemon found 4,710,699 dicts of the decision key-shape —
98% of every dict in the process — holding it at 13 GB RSS, which OOMed an
unrelated 24 GB retrain job.

The retention test below is the one that matters: it fails on the old
implementation and passes on the new one, which is what makes it a regression
test rather than a description.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.trading.validator_outcome_ledger import ValidatorOutcomeRecorder


def _decision(cid: str, *, side: str = "yes", prob: float = 0.7) -> dict:
    return {
        "timestamp": "2026-07-31T12:00:00+00:00",
        "contract_id": cid,
        "decision": "approve",
        "confidence": 1.0,
        "reasoning": "x" * 200,  # decisions carry prose; keep rows realistic
        "suggested_quantity": None,
        "api_latency_ms": 12,
        "from_cache": False,
        "signal": {"side": side, "quantity": 10, "model_prob": prob, "model_id": "m"},
    }


def _settlement(cid: str, *, outcome: bool = True) -> SettlementEvent:
    return SettlementEvent(
        contract_id=cid,
        predicted_prob=0.7,
        outcome=outcome,
        realized_pnl_cents=100,
        side="yes",
        domain="crypto",
        settled_at=datetime.now(UTC),
    )


def _write(path, rows) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _recorder(tmp_path):
    d = tmp_path / "decisions.jsonl"
    o = tmp_path / "outcomes.jsonl"
    return ValidatorOutcomeRecorder(decisions_path=d, outcomes_path=o), d, o


class TestRetention:
    def test_recorder_retains_no_parsed_rows(self, tmp_path):
        """THE regression test: no attribute may hold the file's rows.

        The old implementation stored every parsed row in `self._index`, so a
        2.34 GB file became ~13 GB of resident dicts. Scanning on demand means
        the only rows alive are the ones being returned.
        """
        rec, d, _ = _recorder(tmp_path)
        _write(d, [_decision(f"KX-{i}") for i in range(500)])

        rec.on_settlement(_settlement("KX-7"))

        for name, value in vars(rec).items():
            assert not isinstance(value, (dict, list, set)) or not value, (
                f"{name} retains {type(value).__name__} of len "
                f"{len(value)} after a settlement — the recorder must hold no "
                "part of the decisions ledger between calls, or a large file "
                "becomes resident memory"
            )

    def test_repeated_settlements_do_not_accumulate(self, tmp_path):
        """Memory must not grow with the NUMBER of settlements handled."""
        rec, d, _ = _recorder(tmp_path)
        _write(d, [_decision(f"KX-{i}") for i in range(200)])
        for i in range(25):
            rec.on_settlement(_settlement(f"KX-{i}"))
        held = sum(len(v) for v in vars(rec).values() if isinstance(v, (dict, list, set)))
        assert held == 0, f"recorder accumulated {held} retained items across settlements"


class TestScanCorrectness:
    def test_finds_all_rows_for_a_contract_in_file_order(self, tmp_path):
        rec, d, o = _recorder(tmp_path)
        _write(
            d,
            [
                _decision("KX-A", prob=0.1),
                _decision("KX-B", prob=0.2),
                _decision("KX-A", prob=0.3),
            ],
        )
        rec.on_settlement(_settlement("KX-A"))
        rows = [json.loads(x) for x in o.read_text().splitlines()]
        assert len(rows) == 2, "both KX-A decisions must produce an outcome row"
        assert [r["signal_predicted_prob"] for r in rows] == [0.1, 0.3], "file order"

    def test_substring_contract_ids_do_not_cross_match(self, tmp_path):
        """The byte prefilter is a SUBSTRING test, so the exact re-check matters.

        `KX-A` is a substring of `KX-AB`; without the post-parse equality check
        a settlement for one would emit outcome rows for the other.
        """
        rec, d, o = _recorder(tmp_path)
        _write(d, [_decision("KX-AB"), _decision("KX-A")])
        rec.on_settlement(_settlement("KX-A"))
        rows = [json.loads(x) for x in o.read_text().splitlines()]
        assert len(rows) == 1, "matched a contract whose id merely CONTAINS the needle"
        assert rows[0]["contract_id"] == "KX-A"

    def test_no_match_writes_nothing(self, tmp_path):
        rec, d, o = _recorder(tmp_path)
        _write(d, [_decision("KX-A")])
        rec.on_settlement(_settlement("KX-ZZZ"))
        assert not o.exists() or o.read_text() == ""

    def test_missing_decisions_file_is_not_fatal(self, tmp_path):
        rec, _, o = _recorder(tmp_path)
        rec.on_settlement(_settlement("KX-A"))  # must not raise
        assert not o.exists() or o.read_text() == ""


class TestTornWrites:
    """Several daemons append to this file; a reader can catch one mid-line."""

    def test_truncated_line_is_skipped_not_fatal(self, tmp_path):
        rec, d, o = _recorder(tmp_path)
        good = json.dumps(_decision("KX-A"))
        torn = json.dumps(_decision("KX-A"))[:80]  # no newline, no closing brace
        d.write_text(good + "\n" + torn + "\n" + good + "\n")
        rec.on_settlement(_settlement("KX-A"))
        rows = o.read_text().splitlines()
        assert len(rows) == 2, "a torn line must be skipped, and must not lose good rows"

    def test_invalid_utf8_is_skipped_not_fatal(self, tmp_path):
        rec, d, o = _recorder(tmp_path)
        payload = json.dumps(_decision("KX-A")).encode()
        d.write_bytes(payload + b"\n" + b'{"contract_id": "KX-A", "x": "\xff\xfe"}\n')
        rec.on_settlement(_settlement("KX-A"))  # must not raise
        assert len(o.read_text().splitlines()) == 1

    def test_blank_lines_are_skipped(self, tmp_path):
        rec, d, o = _recorder(tmp_path)
        d.write_text("\n\n" + json.dumps(_decision("KX-A")) + "\n\n")
        rec.on_settlement(_settlement("KX-A"))
        assert len(o.read_text().splitlines()) == 1


class TestCapacityTripwire:
    def test_warns_once_when_the_ledger_outgrows_the_design(self, tmp_path, caplog):
        """The old docstring named a threshold and nothing ever checked it."""
        rec, d, _ = _recorder(tmp_path)
        _write(d, [_decision("KX-A")])
        rec._WARN_DECISIONS_BYTES = 1  # any real file trips it

        with caplog.at_level("WARNING"):
            rec.on_settlement(_settlement("KX-A"))
            rec.on_settlement(_settlement("KX-A"))

        hits = [r for r in caplog.records if "decisions ledger is" in r.message]
        assert len(hits) == 1, "must warn exactly once, not once per settlement"

    def test_does_not_warn_below_the_threshold(self, tmp_path, caplog):
        rec, d, _ = _recorder(tmp_path)
        _write(d, [_decision("KX-A")])
        with caplog.at_level("WARNING"):
            rec.on_settlement(_settlement("KX-A"))
        assert not [r for r in caplog.records if "decisions ledger is" in r.message]


@pytest.mark.parametrize("n", [1, 2, 50])
def test_scan_returns_exactly_the_matching_rows(tmp_path, n):
    rec, d, _ = _recorder(tmp_path)
    rows = [_decision("KX-OTHER") for _ in range(100)] + [_decision("KX-T") for _ in range(n)]
    _write(d, rows)
    assert len(rec._decisions_for("KX-T")) == n
