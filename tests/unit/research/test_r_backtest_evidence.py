"""Behavioral tests for the strict paired-evidence commit point."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sibyl.research.r_backtest.accounting import (
    CostSpec,
    TargetDecision,
    replay_target_book,
)
from sibyl.research.r_backtest.data import (
    BacktestValidationError,
    MarketSession,
    Membership,
    PriceBar,
    StrictDataset,
)
from sibyl.research.r_backtest.evidence import (
    append_evidence,
    experiment_id,
    paired_summary,
)


def _definition(*, evaluation_start: str = "2026-01-02") -> dict[str, object]:
    return {
        "schema_version": 1,
        "protocol": {
            "schema_version": 1,
            "evaluation_start": evaluation_start,
            "block_length": 2,
        },
        "strategy": {
            "name": "reference_equal_weight",
            "parameters": {"minimum_names": 2},
        },
        "control": {
            "name": "weight_permutation",
            "parameters": {"seed": 17},
        },
        "code_hashes": {
            "r_strategies/strict/reference_strategies.R": "a" * 64,
            "src/sibyl/research/r_backtest/accounting.py": "b" * 64,
        },
        "runtime_versions": {"python": "3.13.7", "R": "4.5.1"},
    }


def _run(
    *,
    as_of: str = "2026-01-06",
    dataset_hash: str = "c" * 64,
    output_hash: str = "d" * 64,
) -> dict[str, object]:
    return {
        "as_of": as_of,
        "dataset_hash": dataset_hash,
        "output_hash": output_hash,
        "parameters": {"capital_base_cents": 100_000},
    }


def _replay_row(day: str, net_return: float, *, money: str = "100000.00") -> dict[str, object]:
    return {
        "date": day,
        "gross_return": net_return + 0.0001,
        "net_return": net_return,
        "nav_cents": money,
        "cash_cents": "-12.3400",
        "receivables_cents": "5.600",
        "transaction_cost_cents": "0.0100",
        "borrow_cost_cents": "0",
        "financing_cost_cents": "0.020",
        "trades": {"sec-a": {"shares": "1.2500", "notional_cents": "-1250.000"}},
        "holdings": {
            "sec-a": {
                "shares": "1.2500",
                "close_price_cents": "1000.00",
                "market_value_cents": "1250.000000",
            }
        },
        "decision": {"sec-a": "0.5000"},
        "status": "target",
    }


def _paired(day: str, strategy_return: float, benchmark_return: float) -> dict[str, object]:
    return {
        "date": day,
        "strategy": _replay_row(day, strategy_return),
        "benchmark": _replay_row(day, benchmark_return),
    }


def _rows(n: int = 3) -> list[dict[str, object]]:
    days = ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07"]
    return [_paired(days[index], 0.001 * (index + 1), 0.0005) for index in range(n)]


def _ledger_path(receipt: dict[str, object]) -> Path:
    value = receipt["ledger_path"]
    assert isinstance(value, str)
    return Path(value)


def test_first_append_creates_all_observations_and_preserves_decimal_strings(
    tmp_path: Path,
) -> None:
    result = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows())

    assert result == {
        "schema_version": 1,
        "experiment_id": experiment_id(_definition()),
        "run_id": result["run_id"],
        "ledger_path": str(
            tmp_path / "experiments" / experiment_id(_definition()) / "evidence.json"
        ),
        "run_status": "appended",
        "ledger_committed": True,
        "run_previously_recorded": False,
        "n_input_observations": 3,
        "n_appended_observations": 3,
        "n_observations": 3,
        "ledger_last_date": "2026-01-06",
        "local_distinct_experiment_trials_lower_bound": 1,
    }
    ledger = json.loads(_ledger_path(result).read_text())
    assert ledger["observations"][0]["strategy"]["cash_cents"] == "-12.3400"
    assert (
        ledger["observations"][0]["strategy"]["holdings"]["sec-a"]["market_value_cents"]
        == "1250.000000"
    )
    assert ledger["runs"][0]["input_n_observations"] == 3


def test_retry_does_not_add_evidence(tmp_path: Path) -> None:
    first = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows())
    before = _ledger_path(first).read_bytes()

    second = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows())

    assert second["run_status"] == "exact_retry"
    assert second["n_observations"] == first["n_observations"]
    assert second["n_appended_observations"] == 0
    assert second["ledger_committed"] is False
    assert _ledger_path(first).read_bytes() == before


def test_later_as_of_adds_only_a_new_suffix(tmp_path: Path) -> None:
    first = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows(2))
    original = json.loads(_ledger_path(first).read_text())["observations"]

    second = append_evidence(
        tmp_path,
        definition=_definition(),
        run=_run(as_of="2026-01-07", dataset_hash="e" * 64, output_hash="f" * 64),
        rows=_rows(4),
    )

    ledger = json.loads(_ledger_path(second).read_text())
    assert second["n_appended_observations"] == 2
    assert second["n_observations"] == 4
    assert ledger["observations"][:2] == original
    assert len(ledger["runs"]) == 2


def test_new_snapshot_with_no_new_dates_records_run_but_not_observations(
    tmp_path: Path,
) -> None:
    first = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows(3))
    later_run = _run(as_of="2026-01-07", dataset_hash="e" * 64, output_hash="f" * 64)

    second = append_evidence(tmp_path, definition=_definition(), run=later_run, rows=_rows(3))

    ledger = json.loads(_ledger_path(second).read_text())
    assert second["run_status"] == "accepted_no_new_observations"
    assert second["n_appended_observations"] == 0
    assert second["n_observations"] == first["n_observations"]
    assert second["ledger_committed"] is True
    assert len(ledger["runs"]) == 2
    before_retry = _ledger_path(second).read_bytes()
    retry = append_evidence(tmp_path, definition=_definition(), run=later_run, rows=_rows(3))
    assert retry["run_status"] == "exact_retry"
    assert _ledger_path(retry).read_bytes() == before_retry


def test_historical_exact_retry_after_extension_is_a_noop(tmp_path: Path) -> None:
    old_run = _run()
    append_evidence(tmp_path, definition=_definition(), run=old_run, rows=_rows(2))
    latest = append_evidence(
        tmp_path,
        definition=_definition(),
        run=_run(as_of="2026-01-07", dataset_hash="e" * 64, output_hash="f" * 64),
        rows=_rows(4),
    )
    before = _ledger_path(latest).read_bytes()

    retry = append_evidence(tmp_path, definition=_definition(), run=old_run, rows=_rows(2))

    assert retry["run_status"] == "historical_retry"
    assert retry["n_input_observations"] == 2
    assert retry["n_observations"] == 4
    assert retry["ledger_last_date"] == "2026-01-07"
    assert retry["ledger_committed"] is False
    assert _ledger_path(latest).read_bytes() == before


@pytest.mark.parametrize("changed_field", ["nav_cents", "status", "net_return"])
def test_changed_old_row_rejects_without_changing_ledger(
    tmp_path: Path, changed_field: str
) -> None:
    first = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows(3))
    before = _ledger_path(first).read_bytes()
    changed = deepcopy(_rows(4))
    strategy = changed[0]["strategy"]
    assert isinstance(strategy, dict)
    replacements: dict[str, object] = {
        "nav_cents": "99999.99",
        "status": "hold",
        "net_return": 0.7,
    }
    strategy[changed_field] = replacements[changed_field]
    if changed_field == "status":
        strategy["decision"] = None

    with pytest.raises(BacktestValidationError, match="prefix"):
        append_evidence(
            tmp_path,
            definition=_definition(),
            run=_run(as_of="2026-01-07", dataset_hash="e" * 64, output_hash="f" * 64),
            rows=changed,
        )

    assert _ledger_path(first).read_bytes() == before


def test_signed_zero_change_uses_canonical_prefix_semantics(tmp_path: Path) -> None:
    original = _rows(2)
    original_strategy = original[0]["strategy"]
    assert isinstance(original_strategy, dict)
    original_strategy["net_return"] = 0.0
    first = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=original)
    before = _ledger_path(first).read_bytes()
    changed = _rows(3)
    changed_strategy = changed[0]["strategy"]
    assert isinstance(changed_strategy, dict)
    changed_strategy["net_return"] = -0.0

    with pytest.raises(BacktestValidationError, match="prefix"):
        append_evidence(
            tmp_path,
            definition=_definition(),
            run=_run(dataset_hash="e" * 64, output_hash="f" * 64),
            rows=changed,
        )

    assert _ledger_path(first).read_bytes() == before


@pytest.mark.parametrize("mutation", ["missing", "inserted", "reordered"])
def test_nonappend_only_history_rejects_without_changing_ledger(
    tmp_path: Path, mutation: str
) -> None:
    first = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows(3))
    before = _ledger_path(first).read_bytes()
    incoming = _rows(4)
    if mutation == "missing":
        incoming.pop(1)
    elif mutation == "inserted":
        incoming.insert(1, _paired("2026-01-03", 0.2, 0.1))
    else:
        incoming[0], incoming[1] = incoming[1], incoming[0]

    with pytest.raises(BacktestValidationError, match="date|prefix"):
        append_evidence(
            tmp_path,
            definition=_definition(),
            run=_run(as_of="2026-01-07", dataset_hash="e" * 64, output_hash="f" * 64),
            rows=incoming,
        )

    assert _ledger_path(first).read_bytes() == before


def test_unrecorded_shorter_run_is_not_mistaken_for_a_historical_retry(
    tmp_path: Path,
) -> None:
    first = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows(3))
    before = _ledger_path(first).read_bytes()

    with pytest.raises(BacktestValidationError, match="missing"):
        append_evidence(
            tmp_path,
            definition=_definition(),
            run=_run(as_of="2026-01-05", dataset_hash="e" * 64, output_hash="f" * 64),
            rows=_rows(2),
        )

    assert _ledger_path(first).read_bytes() == before


def test_concurrent_identical_writers_commit_observations_once(tmp_path: Path) -> None:
    def write() -> dict[str, object]:
        return append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows(3))

    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(lambda _: write(), range(16)))

    ledger = json.loads(_ledger_path(receipts[0]).read_text())
    assert len(ledger["observations"]) == 3
    assert len(ledger["runs"]) == 1
    assert sum(receipt["ledger_committed"] is True for receipt in receipts) == 1


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("protocol", {"schema_version": 1, "evaluation_start": "2026-01-02"}),
        ("strategy", {"name": "another", "parameters": {}}),
        ("control", {"name": "another-control", "parameters": {}}),
        ("code_hashes", {"source.R": "9" * 64}),
        ("runtime_versions", {"python": "3.14", "R": "4.5.1"}),
    ],
)
def test_code_config_strategy_and_control_define_distinct_experiments(
    field: str, replacement: object
) -> None:
    changed = _definition()
    changed[field] = replacement

    assert experiment_id(changed) != experiment_id(_definition())


def test_append_receipt_counts_distinct_persisted_experiments(tmp_path: Path) -> None:
    append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows())
    changed = _definition()
    changed["control"] = {"name": "other-control", "parameters": {}}

    receipt = append_evidence(tmp_path, definition=changed, run=_run(), rows=_rows())

    assert receipt["local_distinct_experiment_trials_lower_bound"] == 2


def test_trial_lower_bound_ignores_a_malformed_hash_named_ledger(tmp_path: Path) -> None:
    bogus = tmp_path / "experiments" / ("9" * 64) / "evidence.json"
    bogus.parent.mkdir(parents=True)
    bogus.write_text("{}")

    receipt = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows())

    assert receipt["local_distinct_experiment_trials_lower_bound"] == 1


def test_malformed_persisted_run_receipt_rejects_before_any_rewrite(
    tmp_path: Path,
) -> None:
    first = append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows())
    ledger_path = _ledger_path(first)
    ledger = json.loads(ledger_path.read_text())
    ledger["runs"][0]["rows_hash"] = "0" * 64
    ledger_path.write_text(json.dumps(ledger))
    before = ledger_path.read_bytes()

    with pytest.raises(BacktestValidationError, match="run receipt"):
        append_evidence(tmp_path, definition=_definition(), run=_run(), rows=_rows())

    assert ledger_path.read_bytes() == before


def test_first_observation_must_match_locked_evaluation_start(tmp_path: Path) -> None:
    with pytest.raises(BacktestValidationError, match="evaluation_start"):
        append_evidence(
            tmp_path,
            definition=_definition(evaluation_start="2026-01-01"),
            run=_run(),
            rows=_rows(),
        )

    assert not list(tmp_path.glob("experiments/*/evidence.json"))


def test_canonical_identity_ignores_key_order_but_data_extension_uses_same_id() -> None:
    definition = _definition()
    reordered = dict(reversed(list(definition.items())))

    assert experiment_id(reordered) == experiment_id(definition)
    assert experiment_id(definition) == experiment_id(_definition())
    assert _run()["dataset_hash"] != _run(dataset_hash="e" * 64)["dataset_hash"]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), True])
def test_nonfinite_and_boolean_return_fields_are_rejected(bad: object) -> None:
    rows = _rows(1)
    strategy = rows[0]["strategy"]
    assert isinstance(strategy, dict)
    strategy["net_return"] = bad

    with pytest.raises(BacktestValidationError, match="net_return"):
        paired_summary(rows, block_length=2, seed=7)


def test_finite_source_returns_with_nonfinite_excess_are_rejected() -> None:
    rows = [_paired("2026-01-02", 1e308, -1e308)]

    with pytest.raises(BacktestValidationError, match="derived net excess"):
        paired_summary(rows, block_length=2, seed=7)


def test_finite_excesses_with_overflowing_mean_are_rejected() -> None:
    rows = [
        _paired((date(2026, 2, 1) + timedelta(days=offset)).isoformat(), 1e308, 0.0)
        for offset in range(30)
    ]

    with pytest.raises(BacktestValidationError, match="mean daily net excess"):
        paired_summary(rows, block_length=2, seed=7)


def test_nonfinite_block_bootstrap_outputs_are_rejected() -> None:
    excesses = [1e308, -1e308, 0.0] * 10
    rows = [
        _paired(
            (date(2026, 2, 1) + timedelta(days=offset)).isoformat(),
            excess,
            0.0,
        )
        for offset, excess in enumerate(excesses)
    ]

    with pytest.raises(BacktestValidationError, match="bootstrap means"):
        paired_summary(rows, block_length=1, seed=7)


def test_strategy_benchmark_and_outer_dates_must_match() -> None:
    rows = _rows(1)
    benchmark = rows[0]["benchmark"]
    assert isinstance(benchmark, dict)
    benchmark["date"] = "2026-01-03"

    with pytest.raises(BacktestValidationError, match="dates must match"):
        paired_summary(rows, block_length=2, seed=7)


def test_full_nested_row_schema_is_required() -> None:
    rows = _rows(1)
    strategy = rows[0]["strategy"]
    assert isinstance(strategy, dict)
    del strategy["borrow_cost_cents"]

    with pytest.raises(BacktestValidationError, match="schema"):
        paired_summary(rows, block_length=2, seed=7)


def test_rows_must_be_a_json_array_not_a_python_tuple() -> None:
    with pytest.raises(BacktestValidationError, match="JSON array"):
        paired_summary(tuple(_rows(1)), block_length=2, seed=7)


def test_small_sample_summary_is_explicitly_descriptive_and_ineligible() -> None:
    summary = paired_summary(_rows(3), block_length=2, seed=17)

    assert summary == {
        "schema_version": 1,
        "status": "insufficient_sample",
        "n_observations": 3,
        "n_paired_observations": 3,
        "minimum_observations": 30,
        "block_length": 2,
        "bootstrap_n": 1000,
        "seed": 17,
        "bootstrap_seed": 17,
        "mean_daily_net_excess": pytest.approx(0.0015),
        "ci_low": None,
        "ci_high": None,
        "claim": "descriptive",
        "accounting_status": "accounting_validated",
        "promotion_eligible": False,
        "local_distinct_experiment_trials_lower_bound": 1,
        "historical_human_attempts_census": False,
    }


def test_equal_control_excess_has_deterministic_zero_block_interval() -> None:
    rows = [
        _paired((date(2026, 2, 1) + timedelta(days=offset)).isoformat(), 0.001, 0.001)
        for offset in range(30)
    ]

    first = paired_summary(rows, block_length=10, seed=29)
    second = paired_summary(rows, block_length=10, seed=29)

    assert first == second
    assert first["status"] == "descriptive"
    assert first["mean_daily_net_excess"] == 0.0
    assert first["ci_low"] == 0.0
    assert first["ci_high"] == 0.0
    assert first["promotion_eligible"] is False


@pytest.mark.parametrize(
    ("seed", "bootstrap_seed"),
    [(-1, 2**32 - 1), (2**32, 0)],
)
def test_bootstrap_maps_arbitrary_signed_protocol_seed_without_losing_original(
    seed: int, bootstrap_seed: int
) -> None:
    rows = [
        _paired(
            (date(2026, 2, 1) + timedelta(days=offset)).isoformat(),
            0.001 + offset / 100_000,
            0.0005,
        )
        for offset in range(30)
    ]

    summary = paired_summary(rows, block_length=5, seed=seed)

    assert summary["status"] == "descriptive"
    assert summary["seed"] == seed
    assert summary["bootstrap_seed"] == bootstrap_seed
    assert summary["ci_low"] is not None
    assert summary["ci_high"] is not None


def test_minimum_sample_is_twice_a_long_block() -> None:
    summary = paired_summary(_rows(3), block_length=20, seed=1)

    assert summary["minimum_observations"] == 40
    assert summary["status"] == "insufficient_sample"


def test_actual_accounting_rows_are_accepted_without_shape_translation(
    tmp_path: Path,
) -> None:
    ny = ZoneInfo("America/New_York")
    prior = date(2026, 1, 2)
    evaluation = date(2026, 1, 5)
    dataset = StrictDataset(
        universe_id="real-accounting-fixture",
        sessions=tuple(
            MarketSession(
                day,
                datetime(day.year, day.month, day.day, 9, 30, tzinfo=ny),
                datetime(day.year, day.month, day.day, 16, 0, tzinfo=ny),
            )
            for day in (prior, evaluation)
        ),
        prices={
            "sec-a": {
                prior: PriceBar(
                    Decimal("1000"),
                    Decimal("1000"),
                    Decimal("1000"),
                    Decimal("1000"),
                    Decimal("1000000"),
                ),
                evaluation: PriceBar(
                    Decimal("1000"),
                    Decimal("1010"),
                    Decimal("990"),
                    Decimal("1005"),
                    Decimal("1000000"),
                ),
            }
        },
        membership=(Membership("sec-a", "A", prior, None, prior, None),),
        actions=(),
        manifest_hash="0" * 64,
        coverage_start=prior,
        coverage_end=evaluation,
        provenance={
            "schema_version": 1,
            "provider": "unit fixture",
            "price_basis": "raw",
            "generated_at": "2026-01-01T00:00:00+00:00",
            "sessions_source": "unit fixture",
            "membership_source": "unit fixture",
            "corporate_actions_source": "unit fixture",
        },
    )
    costs = CostSpec()
    strategy = replay_target_book(
        dataset,
        (TargetDecision(prior, {"sec-a": Decimal("1")}),),
        start=evaluation,
        end=evaluation,
        capital_base_cents=100_000,
        book="long_only",
        max_gross=1,
        costs=costs,
    )
    benchmark = replay_target_book(
        dataset,
        (TargetDecision(prior, {}),),
        start=evaluation,
        end=evaluation,
        capital_base_cents=100_000,
        book="long_only",
        max_gross=1,
        costs=costs,
    )
    paired = [
        {
            "date": evaluation.isoformat(),
            "strategy": strategy.rows[0],
            "benchmark": benchmark.rows[0],
        }
    ]

    result = append_evidence(
        tmp_path,
        definition=_definition(evaluation_start=evaluation.isoformat()),
        run=_run(),
        rows=paired,
    )

    stored = json.loads(_ledger_path(result).read_text())["observations"][0]
    assert stored == paired[0]
