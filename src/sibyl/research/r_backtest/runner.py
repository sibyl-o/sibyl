"""Offline orchestration for strict, research-only R reference backtests."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from importlib.resources import files
from pathlib import Path
from typing import Any, Never
from zoneinfo import TZPATH

import numpy as np
import pyarrow

from sibyl.atomic_io import atomic_write_text
from sibyl.research.r_backtest.accounting import (
    CostSpec,
    ReplayResult,
    TargetDecision,
    _arithmetic_context,
    replay_target_book,
)
from sibyl.research.r_backtest.data import (
    BacktestValidationError,
    CorporateAction,
    PriceBar,
    StrictDataset,
    load_dataset,
)
from sibyl.research.r_backtest.evidence import (
    append_evidence,
    experiment_id,
    paired_summary,
)

_PROTOCOL_FIELDS = frozenset(
    {
        "schema_version",
        "strategy",
        "evaluation_start",
        "seed",
        "min_names",
        "capital_base_cents",
        "book",
        "max_gross",
        "costs",
        "block_length",
    }
)
_COST_FIELDS = frozenset(
    {
        "per_side_bps",
        "slippage_bps",
        "annual_borrow_bps",
        "annual_financing_bps",
        "max_participation",
        "adv_lookback",
    }
)
_STRATEGIES = frozenset({"reference_xsec_reversal", "reference_equal_weight"})


def _fail(message: str) -> Never:
    raise BacktestValidationError(message)


def _reject_constant(value: str) -> Never:
    _fail(f"non-finite JSON number {value!r} is not allowed")


def _reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _fail(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _read_json(path: str | Path, *, label: str) -> dict[str, object]:
    try:
        value = json.loads(
            Path(path).read_text(),
            object_pairs_hook=_reject_duplicates,
            parse_constant=_reject_constant,
        )
    except BacktestValidationError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        _fail(f"cannot read {label}: {exc}")
    if not isinstance(value, dict):
        _fail(f"{label} must be a JSON object")
    return value


def _date(value: object, *, label: str) -> date:
    if not isinstance(value, str):
        _fail(f"{label} must be an ISO date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        _fail(f"{label} must be an ISO date: {exc}")
    if parsed.isoformat() != value:
        _fail(f"{label} must be a canonical ISO date")
    return parsed


def _decimal(value: object, *, label: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        _fail(f"{label} must be numeric and non-boolean")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        _fail(f"{label} must be numeric: {exc}")
    if not result.is_finite():
        _fail(f"{label} must be finite")
    return result


@dataclass(frozen=True)
class _Protocol:
    raw: dict[str, object]
    strategy: str
    evaluation_start: date
    seed: int
    min_names: int
    capital_base_cents: int
    book: str
    max_gross: Decimal
    costs: CostSpec
    block_length: int


def _positive_int(value: object, *, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        _fail(f"{label} must be a positive integer")
    return value


def _load_protocol(path: str | Path) -> _Protocol:
    raw = _read_json(path, label="protocol")
    if set(raw) != _PROTOCOL_FIELDS:
        _fail("protocol fields do not match schema version 1")
    if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
        _fail("protocol schema_version must be integer 1")
    strategy = raw["strategy"]
    if not isinstance(strategy, str) or strategy not in _STRATEGIES:
        _fail("protocol strategy is not a supported strict reference")
    seed = raw["seed"]
    if isinstance(seed, bool) or not isinstance(seed, int):
        _fail("protocol seed must be an integer")
    book = raw["book"]
    if book not in {"neutral", "long_only"}:
        _fail("protocol book must be 'neutral' or 'long_only'")
    expected_book = "long_only" if strategy == "reference_equal_weight" else "neutral"
    if book != expected_book:
        _fail(f"{strategy} requires book={expected_book!r}")
    costs_raw = raw["costs"]
    if not isinstance(costs_raw, dict) or set(costs_raw) != _COST_FIELDS:
        _fail("protocol costs fields do not match CostSpec")
    costs = CostSpec(
        per_side_bps=_decimal(costs_raw["per_side_bps"], label="per_side_bps"),
        slippage_bps=_decimal(costs_raw["slippage_bps"], label="slippage_bps"),
        annual_borrow_bps=_decimal(costs_raw["annual_borrow_bps"], label="annual_borrow_bps"),
        annual_financing_bps=_decimal(
            costs_raw["annual_financing_bps"], label="annual_financing_bps"
        ),
        max_participation=_decimal(costs_raw["max_participation"], label="max_participation"),
        adv_lookback=_positive_int(costs_raw["adv_lookback"], label="adv_lookback"),
    )
    return _Protocol(
        raw=raw,
        strategy=strategy,
        evaluation_start=_date(raw["evaluation_start"], label="evaluation_start"),
        seed=seed,
        min_names=_positive_int(raw["min_names"], label="min_names"),
        capital_base_cents=_positive_int(raw["capital_base_cents"], label="capital_base_cents"),
        book=book,
        max_gross=_decimal(raw["max_gross"], label="max_gross"),
        costs=costs,
        block_length=_positive_int(raw["block_length"], label="block_length"),
    )


def _required_bar(dataset: StrictDataset, security_id: str, day: date) -> PriceBar:
    bar = dataset.prices.get(security_id, {}).get(day)
    if bar is None:
        _fail(f"missing required feature bar for {security_id!r} on {day}")
    return bar


def _known_terminal(
    actions: tuple[CorporateAction, ...], security_id: str, decision_day: date, next_day: date
) -> bool:
    return any(
        action.security_id == security_id
        and action.kind == "terminal"
        and action.day <= next_day
        and action.known_from <= decision_day
        for action in actions
    )


def _known_departure(
    dataset: StrictDataset, security_id: str, decision_day: date, next_day: date
) -> bool:
    return any(
        row.security_id == security_id
        and row.effective_from <= decision_day
        and row.known_from <= decision_day
        and row.effective_to is not None
        and decision_day < row.effective_to <= next_day
        and row.effective_to_known_from is not None
        and row.effective_to_known_from <= decision_day
        for row in dataset.membership
    )


def _total_return(dataset: StrictDataset, security_id: str, previous_day: date, day: date) -> float:
    previous = _required_bar(dataset, security_id, previous_day)
    if previous.close_cents is None or previous.close_cents <= 0:
        _fail(f"missing required prior close for {security_id!r} on {previous_day}")
    actions = [
        action
        for action in dataset.actions
        if action.security_id == security_id and action.day == day
    ]
    late = next((action for action in actions if action.known_from > day), None)
    if late is not None:
        _fail(f"{late.kind} for {security_id!r} on {day} is not knowable at that close")
    with localcontext(_arithmetic_context()):
        ratio = Decimal(1)
        cash = Decimal(0)
        terminal: CorporateAction | None = None
        for action in actions:
            if action.kind == "split":
                assert action.ratio is not None
                ratio *= action.ratio
            elif action.kind == "terminal":
                terminal = action
            elif action.kind == "dividend":
                assert action.amount_cents is not None
                cash += action.amount_cents
        if terminal is not None:
            assert terminal.amount_cents is not None
            end_value = ratio * (terminal.amount_cents + cash)
        else:
            current = _required_bar(dataset, security_id, day)
            if current.close_cents is None or current.close_cents <= 0:
                _fail(f"missing required current close for {security_id!r} on {day}")
            end_value = ratio * (current.close_cents + cash)
        result = end_value / previous.close_cents - 1
    return float(result)


def _require_adv_history(
    dataset: StrictDataset,
    security_id: str,
    *,
    decision_index: int,
    lookback: int,
) -> None:
    first = decision_index - lookback + 1
    if first < 0:
        _fail(
            f"insufficient ADV warm-up for {security_id!r} at "
            f"{dataset.sessions[decision_index].day}"
        )
    for session in dataset.sessions[first : decision_index + 1]:
        bar = _required_bar(dataset, security_id, session.day)
        if bar.close_cents is None or bar.close_cents <= 0 or bar.volume is None:
            _fail(f"incomplete ADV history for {security_id!r} on {session.day}")
        if bar.volume < 0:
            _fail(f"negative ADV volume for {security_id!r} on {session.day}")


def _prepare_panel(
    dataset: StrictDataset, protocol: _Protocol, as_of: date
) -> tuple[dict[str, object], list[date]]:
    session_index = {session.day: index for index, session in enumerate(dataset.sessions)}
    if protocol.evaluation_start not in session_index:
        _fail("evaluation_start is not a supplied canonical session")
    if as_of not in session_index:
        _fail("as_of is not a supplied canonical session")
    start_index = session_index[protocol.evaluation_start]
    as_of_index = session_index[as_of]
    if start_index > as_of_index:
        _fail("as_of precedes evaluation_start")
    if start_index < 2:
        _fail("evaluation_start lacks prior-close feature warm-up")
    if as_of_index + 1 >= len(dataset.sessions):
        _fail("as_of requires a supplied next canonical session for its pending target")
    decision_indices = list(range(start_index - 1, as_of_index + 1))
    rows: list[dict[str, object]] = []
    for index in decision_indices:
        decision_day = dataset.sessions[index].day
        previous_day = dataset.sessions[index - 1].day
        next_day = dataset.sessions[index + 1].day
        members = sorted(dataset.members_on(decision_day, known_on=decision_day))
        eligible = [
            security_id
            for security_id in members
            if not _known_departure(dataset, security_id, decision_day, next_day)
            and not _known_terminal(dataset.actions, security_id, decision_day, next_day)
        ]
        if len(eligible) < protocol.min_names:
            _fail(
                f"decision {decision_day} has {len(eligible)} eligible names; "
                f"min_names={protocol.min_names}"
            )
        returns: list[float] = []
        for security_id in eligible:
            _require_adv_history(
                dataset,
                security_id,
                decision_index=index,
                lookback=protocol.costs.adv_lookback,
            )
            value = _total_return(dataset, security_id, previous_day, decision_day)
            if not math.isfinite(value):
                _fail(f"non-finite feature return for {security_id!r} on {decision_day}")
            returns.append(value)
        rows.append(
            {
                "date": decision_day.isoformat(),
                "eligible_ids": eligible,
                "returns": returns,
            }
        )
    expected_evidence_days = [
        session.day for session in dataset.sessions[start_index : as_of_index + 1]
    ]
    return (
        {
            "schema_version": 1,
            "strategy": protocol.strategy,
            "seed": str(protocol.seed),
            "rows": rows,
        },
        expected_evidence_days,
    )


def _run_reference_r(
    panel: dict[str, object], *, rscript: str, script_path: Path, work_dir: Path
) -> dict[str, object]:
    if shutil.which(rscript) is None and not Path(rscript).is_file():
        _fail(f"Rscript binary {rscript!r} not found")
    panel_path = work_dir / "panel.json"
    output_path = work_dir / "targets.json"
    panel_path.write_text(json.dumps(panel, sort_keys=True, separators=(",", ":")))
    try:
        process = subprocess.run(
            [
                rscript,
                "--vanilla",
                str(script_path),
                "--panel",
                str(panel_path),
                "--out",
                str(output_path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _fail(f"R reference execution failed: {exc}")
    if process.returncode != 0:
        detail = "\n".join(process.stderr.strip().splitlines()[-5:])
        _fail(f"R reference exited {process.returncode}: {detail}")
    return _read_json(output_path, label="R target output")


def _parse_target_book(value: object, *, label: str) -> dict[str, float]:
    if not isinstance(value, dict):
        _fail(f"{label} must be a JSON object")
    parsed: dict[str, float] = {}
    for security_id, raw_weight in value.items():
        if not isinstance(security_id, str) or not security_id:
            _fail(f"{label} security IDs must be nonempty strings")
        if isinstance(raw_weight, bool) or not isinstance(raw_weight, (int, float)):
            _fail(f"{label} weights must be numeric and non-boolean")
        weight = float(raw_weight)
        if not math.isfinite(weight):
            _fail(f"{label} weights must be finite")
        parsed[security_id] = weight
    return parsed


def _parse_decisions(
    output: dict[str, object], panel: dict[str, object]
) -> tuple[list[TargetDecision], list[TargetDecision], dict[str, str]]:
    if set(output) != {"schema_version", "runtime_versions", "decisions"}:
        _fail("R target output fields do not match schema version 1")
    if type(output["schema_version"]) is not int or output["schema_version"] != 1:
        _fail("R target output schema_version must be integer 1")
    runtime = output["runtime_versions"]
    if not isinstance(runtime, dict) or set(runtime) != {"R", "jsonlite", "rng"}:
        _fail("R target output runtime_versions are incomplete")
    runtime_versions: dict[str, str] = {}
    for name, value in runtime.items():
        if not isinstance(name, str) or not isinstance(value, str) or not value:
            _fail("R runtime versions must be nonempty strings")
        runtime_versions[f"r_{name.lower()}"] = value
    raw_decisions = output["decisions"]
    panel_rows = panel["rows"]
    if not isinstance(raw_decisions, list) or not isinstance(panel_rows, list):
        _fail("R decisions must be an array")
    if len(raw_decisions) != len(panel_rows):
        _fail("R output omitted or added decision dates")
    strategy: list[TargetDecision] = []
    control: list[TargetDecision] = []
    for expected, raw in zip(panel_rows, raw_decisions, strict=True):
        assert isinstance(expected, dict)
        if not isinstance(raw, dict) or set(raw) != {"date", "strategy", "control"}:
            _fail("R decision row fields are invalid")
        if raw["date"] != expected["date"]:
            _fail("R decision dates do not match the prepared canonical panel")
        day = _date(raw["date"], label="R decision date")
        eligible = expected["eligible_ids"]
        assert isinstance(eligible, list)
        strategy_book = _parse_target_book(raw["strategy"], label=f"strategy {day}")
        control_book = _parse_target_book(raw["control"], label=f"control {day}")
        eligible_set = set(eligible)
        for name, book in (("strategy", strategy_book), ("control", control_book)):
            if book and set(book) != eligible_set:
                _fail(f"{name} {day} must target the complete eligible cross-section")
        if bool(strategy_book) != bool(control_book):
            _fail(f"strategy/control cash status differs on {day}")
        strategy.append(TargetDecision.from_r_floats(day, strategy_book))
        control.append(TargetDecision.from_r_floats(day, control_book))
    return strategy, control, runtime_versions


def _pending(result: ReplayResult) -> list[dict[str, object]]:
    return [
        {
            "date": decision.day.isoformat(),
            "weights": {key: str(value) for key, value in sorted(decision.weights.items())},
        }
        for decision in result.pending_decisions
    ]


def _result_state(result: ReplayResult) -> dict[str, object]:
    return {
        "ending_holdings": result.ending_holdings,
        "ending_receivables_cents": result.rows[-1]["receivables_cents"],
        "pending_decisions": _pending(result),
        "marked_not_liquidated": True,
    }


def _canonical_hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _definition(
    protocol: _Protocol, *, runtime_versions: Mapping[str, str], script_path: Path
) -> dict[str, object]:
    root = Path(__file__).resolve().parents[4]
    code_paths = (
        Path("r_strategies/strict/reference_strategies.R"),
        Path("src/sibyl/research/r_backtest/runner.py"),
        Path("src/sibyl/research/r_backtest/data.py"),
        Path("src/sibyl/research/r_backtest/accounting.py"),
        Path("src/sibyl/research/r_backtest/evidence.py"),
        Path("src/sibyl/atomic_io.py"),
        Path("src/sibyl/civil.py"),
        Path("src/sibyl/monitoring/scoreboard_metrics.py"),
    )
    hashes = {
        path.as_posix(): _file_hash(script_path if path.parts[0] == "r_strategies" else root / path)
        for path in code_paths
    }
    # Match ZoneInfo's ordered system lookup, then its optional tzdata fallback.
    # Only the selected NYSE rules are identity-bearing, never host path names.
    timezone_key = "America/New_York"
    timezone_path = next(
        (Path(base) / timezone_key for base in TZPATH if (Path(base) / timezone_key).is_file()),
        None,
    )
    timezone_bytes = (
        timezone_path.read_bytes()
        if timezone_path is not None
        else files("tzdata.zoneinfo").joinpath(timezone_key).read_bytes()
    )
    versions = {
        "python": sys.version.split()[0],
        "python_implementation": sys.implementation.name,
        "pyarrow": pyarrow.__version__,
        "numpy": np.__version__,
        "nyse_tzif_sha256": hashlib.sha256(timezone_bytes).hexdigest(),
        **dict(runtime_versions),
    }
    return {
        "schema_version": 1,
        "protocol": protocol.raw,
        "strategy": {
            "name": protocol.strategy,
            "input": "causal_one_session_total_return",
        },
        "control": {
            "name": "weight_permutation",
            "seed_key": "protocol_seed_plus_decision_date",
        },
        "code_hashes": hashes,
        "runtime_versions": versions,
    }


def _paired_rows(
    strategy: ReplayResult, benchmark: ReplayResult, expected_days: list[date]
) -> list[dict[str, object]]:
    expected = [day.isoformat() for day in expected_days]
    strategy_days = [row["date"] for row in strategy.rows]
    benchmark_days = [row["date"] for row in benchmark.rows]
    if strategy_days != expected or benchmark_days != expected:
        _fail("replay rows do not cover every requested canonical evaluation session")
    return [
        {"date": day, "strategy": strategy_row, "benchmark": benchmark_row}
        for day, strategy_row, benchmark_row in zip(
            expected, strategy.rows, benchmark.rows, strict=True
        )
    ]


def _accepted_report(
    *,
    ledger: dict[str, object],
    receipt: dict[str, object],
    requested: dict[str, object],
    protocol: _Protocol,
) -> dict[str, Any]:
    observations = ledger["observations"]
    runs = ledger["runs"]
    assert isinstance(observations, list) and isinstance(runs, list) and runs
    accepted_n = len(observations)
    tip = next(
        run
        for run in reversed(runs)
        if isinstance(run, dict) and run["ledger_n_observations_after"] == accepted_n
    )
    parameters = tip["parameters"]
    assert isinstance(parameters, dict)
    summary = paired_summary(observations, block_length=protocol.block_length, seed=protocol.seed)
    summary["local_distinct_experiment_trials_lower_bound"] = receipt[
        "local_distinct_experiment_trials_lower_bound"
    ]
    return {
        "schema_version": 1,
        "experiment_id": ledger["experiment_id"],
        "claim": "descriptive",
        "accounting_status": "accounting_validated",
        "promotion_eligible": False,
        "historical_human_attempts_census": False,
        "ledger_path": receipt["ledger_path"],
        "report_path": str(Path(str(receipt["ledger_path"])).with_name("report.json")),
        "evidence": receipt,
        "requested_run": requested,
        "accepted_evidence": {
            "as_of": tip["as_of"],
            "dataset_hash": tip["dataset_hash"],
            "output_hash": tip["output_hash"],
            "evidence_through": observations[-1]["date"],
            "n_observations": accepted_n,
        },
        "dataset_provenance": parameters["dataset_provenance"],
        "strategy_end_state": parameters["strategy_end_state"],
        "benchmark_end_state": parameters["benchmark_end_state"],
        "summary": summary,
        "limitations": [
            "source declarations are not independent vendor verification",
            "accounting validation is not investment or promotion evidence",
            "historical human experiments outside local ledgers are not censused",
        ],
    }


def run_strict_backtest(
    *,
    dataset_manifest: str | Path,
    protocol_path: str | Path,
    as_of: str,
    out_dir: str | Path,
    rscript: str = "Rscript",
) -> dict[str, Any]:
    """Run one strict reference experiment and publish its derived report."""

    protocol = _load_protocol(protocol_path)
    as_of_day = _date(as_of, label="as_of")
    dataset = load_dataset(dataset_manifest)
    if as_of_day < dataset.coverage_start or as_of_day > dataset.coverage_end:
        _fail("as_of is outside dataset combined coverage")
    panel, expected_days = _prepare_panel(dataset, protocol, as_of_day)
    root = Path(__file__).resolve().parents[4]
    script_path = root / "r_strategies/strict/reference_strategies.R"
    output_root = Path(out_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="r-backtest-", dir=output_root) as temporary:
        r_output = _run_reference_r(
            panel, rscript=rscript, script_path=script_path, work_dir=Path(temporary)
        )
    strategy_decisions, benchmark_decisions, r_versions = _parse_decisions(r_output, panel)
    strategy_result = replay_target_book(
        dataset,
        strategy_decisions,
        start=protocol.evaluation_start,
        end=as_of_day,
        capital_base_cents=protocol.capital_base_cents,
        book=protocol.book,
        max_gross=protocol.max_gross,
        costs=protocol.costs,
    )
    benchmark_result = replay_target_book(
        dataset,
        benchmark_decisions,
        start=protocol.evaluation_start,
        end=as_of_day,
        capital_base_cents=protocol.capital_base_cents,
        book=protocol.book,
        max_gross=protocol.max_gross,
        costs=protocol.costs,
    )
    rows = _paired_rows(strategy_result, benchmark_result, expected_days)
    # Validate every failure-prone statistical prerequisite before the evidence
    # ledger's single commit point. The accepted report recomputes from its
    # authoritative tip because a historical retry may request an older prefix.
    paired_summary(rows, block_length=protocol.block_length, seed=protocol.seed)
    parameters = {
        "schema_version": 1,
        "dataset_provenance": dataset.provenance,
        "strategy_end_state": _result_state(strategy_result),
        "benchmark_end_state": _result_state(benchmark_result),
    }
    output_hash = _canonical_hash(
        {
            "rows": rows,
            "parameters": parameters,
            "decision_panel": panel,
        }
    )
    definition = _definition(protocol, runtime_versions=r_versions, script_path=script_path)
    experiment = experiment_id(definition)
    publication_dir = output_root / "experiments" / experiment
    publication_dir.mkdir(parents=True, exist_ok=True)
    publication_lock = publication_dir / "publication.lock"
    with publication_lock.open("a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            receipt = append_evidence(
                output_root,
                definition=definition,
                run={
                    "as_of": as_of,
                    "dataset_hash": dataset.manifest_hash,
                    "output_hash": output_hash,
                    "parameters": parameters,
                },
                rows=rows,
            )
            try:
                ledger = _read_json(str(receipt["ledger_path"]), label="accepted evidence ledger")
                requested = {
                    "as_of": as_of,
                    "dataset_hash": dataset.manifest_hash,
                    "output_hash": output_hash,
                    "run_id": receipt["run_id"],
                    "run_status": receipt["run_status"],
                    "n_input_observations": receipt["n_input_observations"],
                }
                report = _accepted_report(
                    ledger=ledger,
                    receipt=receipt,
                    requested=requested,
                    protocol=protocol,
                )
                report_path = Path(str(report["report_path"]))
                rendered_report = (
                    json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n"
                )
            except Exception as exc:  # noqa: BLE001 — classify any post-commit build fault
                _fail(f"evidence ledger committed but derived report build failed: {exc}")
            try:
                atomic_write_text(
                    report_path,
                    rendered_report,
                )
            except OSError as exc:
                _fail(f"evidence ledger committed but derived report publication failed: {exc}")
            return report
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


__all__ = ["run_strict_backtest"]
