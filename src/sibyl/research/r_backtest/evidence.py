"""Append-only paired evidence for strict, research-only R backtests.

One file is the commit point for each stable experiment.  Runs may extend that
file only with an exact suffix; retries never turn already accepted dates into
new evidence.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Never

import numpy as np

from sibyl.atomic_io import atomic_write_text
from sibyl.monitoring.scoreboard_metrics import circular_block_bootstrap_means
from sibyl.research.r_backtest.data import BacktestValidationError

_DEFINITION_FIELDS = frozenset(
    {
        "schema_version",
        "protocol",
        "strategy",
        "control",
        "code_hashes",
        "runtime_versions",
    }
)
_RUN_REQUIRED_FIELDS = frozenset({"as_of", "dataset_hash", "output_hash"})
_RUN_OPTIONAL_FIELDS = frozenset({"parameters"})
_PAIR_FIELDS = frozenset({"date", "strategy", "benchmark"})
_REPLAY_FIELDS = frozenset(
    {
        "date",
        "gross_return",
        "net_return",
        "nav_cents",
        "cash_cents",
        "receivables_cents",
        "transaction_cost_cents",
        "borrow_cost_cents",
        "financing_cost_cents",
        "trades",
        "holdings",
        "decision",
        "status",
    }
)
_RUN_RECORD_FIELDS = frozenset(
    {
        "run_id",
        "as_of",
        "dataset_hash",
        "output_hash",
        "parameters",
        "rows_hash",
        "input_first_date",
        "input_last_date",
        "input_n_observations",
        "first_appended_index",
        "n_appended_observations",
        "ledger_n_observations_after",
    }
)
_MONETARY_FIELDS = (
    "nav_cents",
    "cash_cents",
    "receivables_cents",
    "transaction_cost_cents",
    "borrow_cost_cents",
    "financing_cost_cents",
)
_COST_FIELDS = (
    "transaction_cost_cents",
    "borrow_cost_cents",
    "financing_cost_cents",
)
_UNSTABLE_IDENTITY_KEYS = frozenset(
    {
        "as_of",
        "dataset_hash",
        "dataset_manifest",
        "manifest_hash",
        "output_hash",
        "source_snapshot",
        "worktree",
        "worktree_path",
    }
)
_HEX = frozenset("0123456789abcdef")
_BOOTSTRAP_N = 1000


def _fail(message: str) -> Never:
    raise BacktestValidationError(message)


def _strict_json(value: object, *, label: str) -> object:
    """Return a JSON-only deep copy while rejecting lossy/non-finite values."""

    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail(f"{label} contains a non-finite float")
        return value
    if isinstance(value, list):
        return [_strict_json(item, label=f"{label}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                _fail(f"{label} contains a non-string object key")
            result[key] = _strict_json(item, label=f"{label}.{key}")
        return result
    _fail(f"{label} contains a non-JSON value of type {type(value).__name__}")


def _canonical_bytes(value: object) -> bytes:
    try:
        return json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:  # defensive after _strict_json
        raise BacktestValidationError("value is not strict JSON") from exc


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _exact_fields(value: Mapping[str, object], expected: frozenset[str], label: str) -> None:
    fields = frozenset(value)
    if fields != expected:
        _fail(
            f"{label} schema mismatch: missing={sorted(expected - fields)}, "
            f"extra={sorted(fields - expected)}"
        )


def _iso_date(value: object, *, label: str) -> str:
    if not isinstance(value, str):
        _fail(f"{label} must be an ISO date string")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise BacktestValidationError(f"{label} must be an ISO date string") from exc
    if parsed.isoformat() != value:
        _fail(f"{label} must be a canonical ISO date string")
    return value


def _sha256(value: object, *, label: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in _HEX for character in value)
    ):
        _fail(f"{label} must be a lowercase SHA-256 digest")
    return value


def _decimal(value: object, *, label: str) -> Decimal:
    if not isinstance(value, str) or not value or value.strip() != value:
        _fail(f"{label} must be a Decimal string")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise BacktestValidationError(f"{label} must be a Decimal string") from exc
    if not result.is_finite():
        _fail(f"{label} must be a finite Decimal string")
    return result


def _finite_return(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, float) or not math.isfinite(value):
        _fail(f"{label} must be a finite float")
    return value


def _nonempty_id(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"{label} must be a nonempty string")
    return value


def _reject_unstable_identity_fields(value: object, *, label: str) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in _UNSTABLE_IDENTITY_KEYS:
                _fail(f"{label} must not contain run-specific field {key!r}")
            _reject_unstable_identity_fields(item, label=f"{label}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_unstable_identity_fields(item, label=f"{label}[{index}]")
    elif isinstance(value, str) and value.startswith("/"):
        _fail(f"{label} must not contain an absolute filesystem path")


def _validated_definition(definition: object) -> dict[str, object]:
    clean = _strict_json(definition, label="definition")
    if not isinstance(clean, dict):
        _fail("definition must be an object")
    _exact_fields(clean, _DEFINITION_FIELDS, "definition")
    if clean["schema_version"] != 1:
        _fail("definition schema_version must be 1")
    for field in ("protocol", "strategy", "control"):
        if not isinstance(clean[field], dict) or not clean[field]:
            _fail(f"definition {field} must be a nonempty object")
    protocol = clean["protocol"]
    assert isinstance(protocol, dict)
    if "evaluation_start" not in protocol:
        _fail("definition protocol must contain evaluation_start")
    _iso_date(
        protocol["evaluation_start"],
        label="definition protocol evaluation_start",
    )
    code_hashes = clean["code_hashes"]
    if not isinstance(code_hashes, dict) or not code_hashes:
        _fail("definition code_hashes must be a nonempty object")
    for logical_path, digest in code_hashes.items():
        path = PurePosixPath(logical_path)
        if path.is_absolute() or ".." in path.parts or logical_path in {"", "."}:
            _fail("definition code_hashes keys must be logical relative paths")
        _sha256(digest, label=f"definition code_hashes[{logical_path!r}]")
    versions = clean["runtime_versions"]
    if not isinstance(versions, dict) or not versions:
        _fail("definition runtime_versions must be a nonempty object")
    for runtime, version in versions.items():
        _nonempty_id(runtime, label="runtime name")
        _nonempty_id(version, label=f"runtime version for {runtime!r}")
    _reject_unstable_identity_fields(clean, label="definition")
    return clean


def experiment_id(definition: object) -> str:
    """Hash one complete, stable protocol/implementation definition."""

    return _digest(_validated_definition(definition))


def _validated_run(run: object) -> dict[str, object]:
    clean = _strict_json(run, label="run")
    if not isinstance(clean, dict):
        _fail("run must be an object")
    fields = frozenset(clean)
    if not _RUN_REQUIRED_FIELDS <= fields or fields - (_RUN_REQUIRED_FIELDS | _RUN_OPTIONAL_FIELDS):
        _fail(
            "run schema mismatch: required=['as_of', 'dataset_hash', 'output_hash']; "
            "optional=['parameters']"
        )
    normalized = {
        "as_of": _iso_date(clean["as_of"], label="run as_of"),
        "dataset_hash": _sha256(clean["dataset_hash"], label="run dataset_hash"),
        "output_hash": _sha256(clean["output_hash"], label="run output_hash"),
        "parameters": clean.get("parameters", {}),
    }
    if not isinstance(normalized["parameters"], dict):
        _fail("run parameters must be an object")
    return normalized


def _validated_decimal_mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        _fail(f"{label} must be an object")
    result: dict[str, object] = {}
    for security_id, raw in value.items():
        _nonempty_id(security_id, label=f"{label} security ID")
        _decimal(raw, label=f"{label}[{security_id!r}]")
        result[security_id] = raw
    return result


def _validated_replay_row(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        _fail(f"{label} must be an object")
    row = dict(value)
    _exact_fields(row, _REPLAY_FIELDS, f"{label} replay-row")
    _iso_date(row["date"], label=f"{label}.date")
    _finite_return(row["gross_return"], label=f"{label}.gross_return")
    _finite_return(row["net_return"], label=f"{label}.net_return")
    amounts = {field: _decimal(row[field], label=f"{label}.{field}") for field in _MONETARY_FIELDS}
    if amounts["nav_cents"] <= 0:
        _fail(f"{label}.nav_cents must be positive")
    for field in _COST_FIELDS:
        if amounts[field] < 0:
            _fail(f"{label}.{field} must be nonnegative")

    trades = row["trades"]
    if not isinstance(trades, Mapping):
        _fail(f"{label}.trades must be an object")
    for security_id, raw_trade in trades.items():
        _nonempty_id(security_id, label=f"{label}.trades security ID")
        if not isinstance(raw_trade, Mapping):
            _fail(f"{label}.trades[{security_id!r}] must be an object")
        trade = dict(raw_trade)
        _exact_fields(trade, frozenset({"shares", "notional_cents"}), f"{label}.trades entry")
        _decimal(trade["shares"], label=f"{label}.trades[{security_id!r}].shares")
        _decimal(
            trade["notional_cents"],
            label=f"{label}.trades[{security_id!r}].notional_cents",
        )

    holdings = row["holdings"]
    if not isinstance(holdings, Mapping):
        _fail(f"{label}.holdings must be an object")
    for security_id, raw_holding in holdings.items():
        _nonempty_id(security_id, label=f"{label}.holdings security ID")
        if not isinstance(raw_holding, Mapping):
            _fail(f"{label}.holdings[{security_id!r}] must be an object")
        holding = dict(raw_holding)
        _exact_fields(
            holding,
            frozenset({"shares", "close_price_cents", "market_value_cents"}),
            f"{label}.holdings entry",
        )
        _decimal(holding["shares"], label=f"{label}.holdings[{security_id!r}].shares")
        close = _decimal(
            holding["close_price_cents"],
            label=f"{label}.holdings[{security_id!r}].close_price_cents",
        )
        if close <= 0:
            _fail(f"{label}.holdings close_price_cents must be positive")
        _decimal(
            holding["market_value_cents"],
            label=f"{label}.holdings[{security_id!r}].market_value_cents",
        )

    decision = row["decision"]
    status = row["status"]
    if status not in {"hold", "target"}:
        _fail(f"{label}.status must be 'hold' or 'target'")
    if decision is None:
        if status != "hold":
            _fail(f"{label}.status must be 'hold' when decision is null")
    else:
        _validated_decimal_mapping(decision, label=f"{label}.decision")
        if status != "target":
            _fail(f"{label}.status must be 'target' when decision is an object")
    return row


def _validated_rows(rows: object, *, require_nonempty: bool) -> list[dict[str, object]]:
    if not isinstance(rows, list):
        _fail("rows must be a JSON array")
    if require_nonempty and not rows:
        _fail("rows must contain at least one paired observation")
    result: list[dict[str, object]] = []
    previous: str | None = None
    for index, value in enumerate(rows):
        if not isinstance(value, Mapping):
            _fail(f"rows[{index}] must be an object")
        pair = dict(value)
        _exact_fields(pair, _PAIR_FIELDS, f"rows[{index}]")
        outer_date = _iso_date(pair["date"], label=f"rows[{index}].date")
        strategy = _validated_replay_row(pair["strategy"], label=f"rows[{index}].strategy")
        benchmark = _validated_replay_row(pair["benchmark"], label=f"rows[{index}].benchmark")
        if strategy["date"] != outer_date or benchmark["date"] != outer_date:
            _fail(f"rows[{index}] strategy, benchmark and outer dates must match")
        if previous is not None and outer_date <= previous:
            _fail("paired observation dates must be strictly increasing")
        result.append({"date": outer_date, "strategy": strategy, "benchmark": benchmark})
        previous = outer_date
    return result


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _fail(f"ledger contains duplicate JSON key {key!r}")
        result[key] = value
    return result


def _read_ledger(
    path: Path, *, expected_id: str, definition: dict[str, object]
) -> dict[str, object]:
    try:
        loaded = json.loads(path.read_text(), object_pairs_hook=_reject_duplicate_keys)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BacktestValidationError(f"cannot read evidence ledger {path}") from exc
    if not isinstance(loaded, dict):
        _fail("evidence ledger must be an object")
    _exact_fields(
        loaded,
        frozenset({"schema_version", "experiment_id", "definition", "observations", "runs"}),
        "evidence ledger",
    )
    if loaded["schema_version"] != 1 or loaded["experiment_id"] != expected_id:
        _fail("evidence ledger identity does not match its experiment path")
    if loaded["definition"] != definition:
        _fail("evidence ledger definition does not match its experiment identity")
    observations = _validated_rows(loaded["observations"], require_nonempty=True)
    if not isinstance(loaded["runs"], list) or not loaded["runs"]:
        _fail("evidence ledger runs must be a nonempty list")
    run_ids: set[str] = set()
    for item in loaded["runs"]:
        if not isinstance(item, dict):
            _fail("evidence ledger contains a malformed run receipt")
        _exact_fields(item, _RUN_RECORD_FIELDS, "evidence ledger run receipt")
        try:
            clean_run = _validated_run(
                {
                    "as_of": item["as_of"],
                    "dataset_hash": item["dataset_hash"],
                    "output_hash": item["output_hash"],
                    "parameters": item["parameters"],
                }
            )
            rows_hash = _sha256(item["rows_hash"], label="evidence ledger run receipt rows_hash")
            input_n = item["input_n_observations"]
            first_appended = item["first_appended_index"]
            appended_n = item["n_appended_observations"]
            ledger_n_after = item["ledger_n_observations_after"]
            counts = (input_n, first_appended, appended_n, ledger_n_after)
            if any(
                isinstance(count, bool) or not isinstance(count, int) or count < 0
                for count in counts
            ):
                _fail("evidence ledger run receipt counts must be nonnegative integers")
            assert isinstance(input_n, int)
            assert isinstance(first_appended, int)
            assert isinstance(appended_n, int)
            assert isinstance(ledger_n_after, int)
            if input_n < 1 or input_n > len(observations):
                _fail("evidence ledger run receipt observation count is invalid")
            if first_appended + appended_n != input_n or ledger_n_after != input_n:
                _fail("evidence ledger run receipt append counts are inconsistent")
            first_date = _iso_date(
                item["input_first_date"],
                label="evidence ledger run receipt input_first_date",
            )
            last_date = _iso_date(
                item["input_last_date"],
                label="evidence ledger run receipt input_last_date",
            )
            if (
                first_date != observations[0]["date"]
                or last_date != observations[input_n - 1]["date"]
                or rows_hash != _digest(observations[:input_n])
            ):
                _fail("evidence ledger run receipt does not bind its observation prefix")
            expected_run_id = _digest({"run": clean_run, "rows_hash": rows_hash})
            if item["run_id"] != expected_run_id:
                _fail("evidence ledger run receipt identity is invalid")
        except BacktestValidationError as exc:
            raise BacktestValidationError(
                f"evidence ledger contains a malformed run receipt: {exc}"
            ) from exc
        if expected_run_id in run_ids:
            _fail("evidence ledger contains a duplicate run receipt")
        run_ids.add(expected_run_id)
    loaded["observations"] = observations
    return loaded


def _count_persisted_experiments(root: Path) -> int:
    count = 0
    for path in (root / "experiments").glob("*/evidence.json"):
        experiment = path.parent.name
        if len(experiment) != 64 or any(character not in _HEX for character in experiment):
            continue
        try:
            candidate = json.loads(path.read_text(), object_pairs_hook=_reject_duplicate_keys)
            if not isinstance(candidate, dict):
                continue
            definition = _validated_definition(candidate.get("definition"))
            if _digest(definition) != experiment:
                continue
            _read_ledger(path, expected_id=experiment, definition=definition)
        except (BacktestValidationError, OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        count += 1
    return count


def _run_record(
    run: dict[str, object],
    *,
    run_id: str,
    rows_hash: str,
    rows: Sequence[dict[str, object]],
    first_appended_index: int,
    n_appended: int,
    ledger_n_after: int,
) -> dict[str, object]:
    return {
        "run_id": run_id,
        "as_of": run["as_of"],
        "dataset_hash": run["dataset_hash"],
        "output_hash": run["output_hash"],
        "parameters": run["parameters"],
        "rows_hash": rows_hash,
        "input_first_date": rows[0]["date"],
        "input_last_date": rows[-1]["date"],
        "input_n_observations": len(rows),
        "first_appended_index": first_appended_index,
        "n_appended_observations": n_appended,
        "ledger_n_observations_after": ledger_n_after,
    }


def _receipt(
    *,
    experiment: str,
    run_id: str,
    ledger_path: Path,
    run_status: str,
    committed: bool,
    previously_recorded: bool,
    input_n: int,
    appended_n: int,
    observations: Sequence[dict[str, object]],
    root: Path,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "experiment_id": experiment,
        "run_id": run_id,
        "ledger_path": str(ledger_path),
        "run_status": run_status,
        "ledger_committed": committed,
        "run_previously_recorded": previously_recorded,
        "n_input_observations": input_n,
        "n_appended_observations": appended_n,
        "n_observations": len(observations),
        "ledger_last_date": observations[-1]["date"] if observations else None,
        "local_distinct_experiment_trials_lower_bound": _count_persisted_experiments(root),
    }


def append_evidence(
    root: str | Path,
    *,
    definition: object,
    run: object,
    rows: object,
) -> dict[str, object]:
    """Atomically append a validated suffix to one experiment's evidence."""

    clean_definition = _validated_definition(definition)
    experiment = _digest(clean_definition)
    clean_run = _validated_run(run)
    clean_rows = _validated_rows(rows, require_nonempty=True)
    protocol = clean_definition["protocol"]
    assert isinstance(protocol, dict)
    if clean_rows[0]["date"] != protocol["evaluation_start"]:
        _fail("first paired observation must match protocol evaluation_start")
    final_date = clean_rows[-1]["date"]
    run_as_of = clean_run["as_of"]
    assert isinstance(final_date, str)
    assert isinstance(run_as_of, str)
    if final_date > run_as_of:
        _fail("run as_of must not precede its final paired observation")
    rows_hash = _digest(clean_rows)
    run_id = _digest({"run": clean_run, "rows_hash": rows_hash})

    root_path = Path(root)
    experiment_dir = root_path / "experiments" / experiment
    experiment_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = experiment_dir / "evidence.json"
    lock_path = experiment_dir / "evidence.lock"

    with lock_path.open("a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if ledger_path.exists():
                ledger = _read_ledger(
                    ledger_path,
                    expected_id=experiment,
                    definition=clean_definition,
                )
            else:
                ledger = {
                    "schema_version": 1,
                    "experiment_id": experiment,
                    "definition": clean_definition,
                    "observations": [],
                    "runs": [],
                }

            accepted = ledger["observations"]
            recorded_runs = ledger["runs"]
            assert isinstance(accepted, list)
            assert isinstance(recorded_runs, list)
            common = min(len(accepted), len(clean_rows))
            if _canonical_bytes(accepted[:common]) != _canonical_bytes(clean_rows[:common]):
                _fail("run rows do not match the accepted evidence prefix")

            matching_run = next(
                (
                    item
                    for item in recorded_runs
                    if isinstance(item, dict) and item.get("run_id") == run_id
                ),
                None,
            )
            if len(clean_rows) < len(accepted):
                if matching_run is None:
                    _fail("run is missing already accepted evidence rows")
                return _receipt(
                    experiment=experiment,
                    run_id=run_id,
                    ledger_path=ledger_path,
                    run_status="historical_retry",
                    committed=False,
                    previously_recorded=True,
                    input_n=len(clean_rows),
                    appended_n=0,
                    observations=accepted,
                    root=root_path,
                )
            if matching_run is not None:
                return _receipt(
                    experiment=experiment,
                    run_id=run_id,
                    ledger_path=ledger_path,
                    run_status="exact_retry",
                    committed=False,
                    previously_recorded=True,
                    input_n=len(clean_rows),
                    appended_n=0,
                    observations=accepted,
                    root=root_path,
                )

            old_n = len(accepted)
            suffix = clean_rows[old_n:]
            accepted.extend(suffix)
            recorded_runs.append(
                _run_record(
                    clean_run,
                    run_id=run_id,
                    rows_hash=rows_hash,
                    rows=clean_rows,
                    first_appended_index=old_n,
                    n_appended=len(suffix),
                    ledger_n_after=len(accepted),
                )
            )
            atomic_write_text(ledger_path, _canonical_bytes(ledger).decode("utf-8") + "\n")
            return _receipt(
                experiment=experiment,
                run_id=run_id,
                ledger_path=ledger_path,
                run_status=("appended" if suffix else "accepted_no_new_observations"),
                committed=True,
                previously_recorded=False,
                input_n=len(clean_rows),
                appended_n=len(suffix),
                observations=accepted,
                root=root_path,
            )
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def paired_summary(rows: object, *, block_length: int, seed: int) -> dict[str, object]:
    """Describe same-date daily strategy-minus-benchmark net returns."""

    if isinstance(block_length, bool) or not isinstance(block_length, int) or block_length < 1:
        _fail("block_length must be a positive integer")
    if isinstance(seed, bool) or not isinstance(seed, int):
        _fail("seed must be an integer")
    bootstrap_seed = seed % (2**32)
    clean_rows = _validated_rows(rows, require_nonempty=False)
    excess_values: list[float] = []
    for row in clean_rows:
        strategy = row["strategy"]
        benchmark = row["benchmark"]
        assert isinstance(strategy, dict)
        assert isinstance(benchmark, dict)
        strategy_return = strategy["net_return"]
        benchmark_return = benchmark["net_return"]
        assert isinstance(strategy_return, float)
        assert isinstance(benchmark_return, float)
        derived_excess = strategy_return - benchmark_return
        if not math.isfinite(derived_excess):
            _fail("derived net excess must be finite")
        excess_values.append(derived_excess)
    excess = np.array(excess_values, dtype=np.float64)
    mean_daily_net_excess: float | None = None
    if excess.size:
        with np.errstate(over="ignore", invalid="ignore"):
            mean_daily_net_excess = float(excess.mean())
        if not math.isfinite(mean_daily_net_excess):
            _fail("mean daily net excess must be finite")
    minimum = max(30, 2 * block_length)
    sufficient = len(clean_rows) >= minimum
    ci_low: float | None = None
    ci_high: float | None = None
    if sufficient:
        with np.errstate(over="ignore", invalid="ignore"):
            draws = circular_block_bootstrap_means(
                excess,
                block_len=block_length,
                bootstrap_n=_BOOTSTRAP_N,
                seed=bootstrap_seed,
            )
        if draws is None:  # impossible after the count gate; fail closed if changed
            _fail("block bootstrap could not summarize validated paired returns")
        if not bool(np.isfinite(draws).all()):
            _fail("block bootstrap means must all be finite")
        with np.errstate(over="ignore", invalid="ignore"):
            ci_low = float(np.percentile(draws, 2.5))
            ci_high = float(np.percentile(draws, 97.5))
        if not math.isfinite(ci_low) or not math.isfinite(ci_high):
            _fail("block bootstrap interval must be finite")
    return {
        "schema_version": 1,
        "status": "descriptive" if sufficient else "insufficient_sample",
        "n_observations": len(clean_rows),
        "n_paired_observations": len(clean_rows),
        "minimum_observations": minimum,
        "block_length": block_length,
        "bootstrap_n": _BOOTSTRAP_N,
        "seed": seed,
        "bootstrap_seed": bootstrap_seed,
        "mean_daily_net_excess": mean_daily_net_excess,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "claim": "descriptive",
        "accounting_status": "accounting_validated",
        "promotion_eligible": False,
        "local_distinct_experiment_trials_lower_bound": 1,
        "historical_human_attempts_census": False,
    }


__all__ = ["append_evidence", "experiment_id", "paired_summary"]
