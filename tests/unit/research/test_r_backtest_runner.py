"""End-to-end tests for the strict, offline R reference runner."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Inexact, Rounded, localcontext
from pathlib import Path
from threading import Event, local
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sibyl.research.r_backtest.data import BacktestValidationError
from sibyl.research.r_backtest.runner import run_strict_backtest

RSCRIPT = shutil.which("Rscript")
pytestmark = pytest.mark.skipif(RSCRIPT is None, reason="Rscript is not installed")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(f"{json.dumps(row)}\n" for row in rows))


def _write_prices(path: Path, rows: list[dict[str, Any]]) -> None:
    schema = pa.schema(
        [
            ("date", pa.date32()),
            ("open", pa.float64()),
            ("high", pa.float64()),
            ("low", pa.float64()),
            ("close", pa.float64()),
            ("volume", pa.float64()),
        ]
    )
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)


def _fixture(
    root: Path,
    *,
    strategy: str = "reference_equal_weight",
    future_close: float = 99.0,
) -> tuple[Path, Path, list[date]]:
    root.mkdir()
    days = [date(2026, 3, 2) + timedelta(days=offset) for offset in (0, 1, 2, 3, 4, 7, 8)]
    sessions = root / "sessions.jsonl"
    membership = root / "membership.jsonl"
    actions = root / "actions.jsonl"
    _write_jsonl(
        sessions,
        [
            {
                "date": day.isoformat(),
                "open_at": f"{day.isoformat()}T09:30:00-05:00",
                "close_at": f"{day.isoformat()}T16:00:00-05:00",
            }
            for day in days
        ],
    )
    _write_jsonl(
        membership,
        [
            {
                "security_id": security_id,
                "ticker": security_id,
                "effective_from": days[0].isoformat(),
                "effective_to": None,
                "known_from": days[0].isoformat(),
                "effective_to_known_from": None,
            }
            for security_id in ("sec-a", "sec-b", "sec-c")
        ],
    )
    _write_jsonl(actions, [])
    prices: dict[str, dict[str, str]] = {}
    closes = {
        "sec-a": [10.0, 11.0, 10.0, 12.0, 11.0, 13.0, future_close],
        "sec-b": [20.0, 18.0, 21.0, 19.0, 22.0, 20.0, future_close + 1],
        "sec-c": [30.0, 33.0, 31.0, 35.0, 32.0, 36.0, future_close + 2],
    }
    for security_id, values in closes.items():
        price_path = root / f"{security_id}.parquet"
        rows = []
        for day, close in zip(days, values, strict=True):
            rows.append(
                {
                    "date": day,
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "volume": 1_000_000.0,
                }
            )
        _write_prices(price_path, rows)
        prices[security_id] = {"path": price_path.name, "sha256": _sha256(price_path)}

    manifest = {
        "schema_version": 1,
        "universe_id": "three-name-reference-fixture",
        "provider": "synthetic unit fixture",
        "price_basis": "raw",
        "generated_at": "2026-03-11T00:00:00+00:00",
        "sessions": {
            "path": sessions.name,
            "sha256": _sha256(sessions),
            "source": "synthetic canonical sessions",
            "coverage_start": days[0].isoformat(),
            "coverage_end": days[-1].isoformat(),
        },
        "membership": {
            "path": membership.name,
            "sha256": _sha256(membership),
            "source": "synthetic point-in-time membership",
        },
        "corporate_actions": {
            "path": actions.name,
            "sha256": _sha256(actions),
            "source": "synthetic complete action ledger",
            "complete_from": days[0].isoformat(),
            "complete_through": days[-1].isoformat(),
        },
        "prices": prices,
    }
    manifest_path = root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    protocol = {
        "schema_version": 1,
        "strategy": strategy,
        "evaluation_start": days[2].isoformat(),
        "seed": 1729,
        "min_names": 3,
        "capital_base_cents": 1_000_000,
        "book": "long_only" if strategy == "reference_equal_weight" else "neutral",
        "max_gross": 1,
        "costs": {
            "per_side_bps": 0,
            "slippage_bps": 0,
            "annual_borrow_bps": 0,
            "annual_financing_bps": 0,
            "max_participation": 1,
            "adv_lookback": 2,
        },
        "block_length": 2,
    }
    protocol_path = root / "protocol.json"
    protocol_path.write_text(json.dumps(protocol))
    return manifest_path, protocol_path, days


def _long_fixture(root: Path, *, seed: int) -> tuple[Path, Path, list[date]]:
    """A 33-session real-R fixture spanning the 29/30-row summary boundary."""

    root.mkdir()
    days: list[date] = []
    cursor = date(2026, 1, 5)
    while len(days) < 33:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    sessions = root / "sessions.jsonl"
    membership = root / "membership.jsonl"
    actions = root / "actions.jsonl"
    _write_jsonl(
        sessions,
        [
            {
                "date": day.isoformat(),
                "open_at": f"{day.isoformat()}T09:30:00-05:00",
                "close_at": f"{day.isoformat()}T16:00:00-05:00",
            }
            for day in days
        ],
    )
    _write_jsonl(
        membership,
        [
            {
                "security_id": security_id,
                "ticker": security_id,
                "effective_from": days[0].isoformat(),
                "effective_to": None,
                "known_from": days[0].isoformat(),
                "effective_to_known_from": None,
            }
            for security_id in ("sec-a", "sec-b", "sec-c")
        ],
    )
    _write_jsonl(actions, [])
    prices: dict[str, dict[str, str]] = {}
    for security_id, base, stride, modulus in (
        ("sec-a", 100.0, 1, 5),
        ("sec-b", 200.0, 3, 7),
        ("sec-c", 300.0, 5, 11),
    ):
        price_path = root / f"{security_id}.parquet"
        values = [base + (index * stride) % modulus for index in range(len(days))]
        _write_prices(
            price_path,
            [
                {
                    "date": day,
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "volume": 1_000_000.0,
                }
                for day, close in zip(days, values, strict=True)
            ],
        )
        prices[security_id] = {"path": price_path.name, "sha256": _sha256(price_path)}
    manifest = {
        "schema_version": 1,
        "universe_id": "long-three-name-reference-fixture",
        "provider": "synthetic unit fixture",
        "price_basis": "raw",
        "generated_at": "2026-02-20T00:00:00+00:00",
        "sessions": {
            "path": sessions.name,
            "sha256": _sha256(sessions),
            "source": "synthetic canonical sessions",
            "coverage_start": days[0].isoformat(),
            "coverage_end": days[-1].isoformat(),
        },
        "membership": {
            "path": membership.name,
            "sha256": _sha256(membership),
            "source": "synthetic point-in-time membership",
        },
        "corporate_actions": {
            "path": actions.name,
            "sha256": _sha256(actions),
            "source": "synthetic complete action ledger",
            "complete_from": days[0].isoformat(),
            "complete_through": days[-1].isoformat(),
        },
        "prices": prices,
    }
    manifest_path = root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    protocol_path = root / "protocol.json"
    protocol_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "strategy": "reference_xsec_reversal",
                "evaluation_start": days[2].isoformat(),
                "seed": seed,
                "min_names": 3,
                "capital_base_cents": 1_000_000,
                "book": "neutral",
                "max_gross": 1,
                "costs": {
                    "per_side_bps": 0,
                    "slippage_bps": 0,
                    "annual_borrow_bps": 0,
                    "annual_financing_bps": 0,
                    "max_participation": 1,
                    "adv_lookback": 2,
                },
                "block_length": 2,
            }
        )
    )
    return manifest_path, protocol_path, days


def _rehash_descriptor(manifest_path: Path, key: str) -> None:
    manifest = json.loads(manifest_path.read_text())
    descriptor = manifest[key]
    descriptor["sha256"] = _sha256(manifest_path.parent / descriptor["path"])
    manifest_path.write_text(json.dumps(manifest))


def _set_actions(manifest_path: Path, rows: list[dict[str, Any]]) -> None:
    actions = manifest_path.parent / "actions.jsonl"
    _write_jsonl(actions, rows)
    _rehash_descriptor(manifest_path, "corporate_actions")


def _set_protocol(protocol_path: Path, **changes: object) -> None:
    protocol = json.loads(protocol_path.read_text())
    protocol.update(changes)
    protocol_path.write_text(json.dumps(protocol))


def _observations(report: dict[str, Any]) -> list[dict[str, Any]]:
    ledger = json.loads(Path(report["ledger_path"]).read_text())
    assert set(ledger["definition"]["code_hashes"]) >= {
        "r_strategies/strict/reference_strategies.R",
        "src/sibyl/research/r_backtest/runner.py",
        "src/sibyl/research/r_backtest/data.py",
        "src/sibyl/research/r_backtest/accounting.py",
        "src/sibyl/civil.py",
        "src/sibyl/research/r_backtest/evidence.py",
        "src/sibyl/atomic_io.py",
        "src/sibyl/monitoring/scoreboard_metrics.py",
    }
    assert set(ledger["definition"]["runtime_versions"]) >= {
        "python",
        "pyarrow",
        "numpy",
        "r_r",
        "r_jsonlite",
        "r_rng",
    }
    observations: list[dict[str, Any]] = ledger["observations"]
    return observations


def test_real_r_equal_weight_replays_three_name_one_thirds_from_prior_close(
    tmp_path: Path,
) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input")

    report = run_strict_backtest(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[5].isoformat(),
        out_dir=tmp_path / "output",
        rscript=RSCRIPT or "Rscript",
    )

    assert report["promotion_eligible"] is False
    assert report["claim"] == "descriptive"
    assert report["accounting_status"] == "accounting_validated"
    assert report["summary"]["mean_daily_net_excess"] == 0.0
    assert report["evidence"]["n_observations"] == 4
    assert report["evidence"]["n_appended_observations"] == 4
    ledger = json.loads(Path(report["ledger_path"]).read_text())
    first = ledger["observations"][0]
    assert first["date"] == days[2].isoformat()
    assert first["strategy"]["trades"]  # prior close decision filled at measured open
    assert first["strategy"]["decision"] == {
        "sec-a": "0.3333333333333333",
        "sec-b": "0.3333333333333333",
        "sec-c": "0.3333333333333333",
    }
    assert first["strategy"] == first["benchmark"]
    assert ledger["observations"][-1]["strategy"]["status"] == "target"
    assert report["strategy_end_state"]["pending_decisions"] == [
        {
            "date": days[5].isoformat(),
            "weights": {
                "sec-a": "0.3333333333333333",
                "sec-b": "0.3333333333333333",
                "sec-c": "0.3333333333333333",
            },
        }
    ]


def test_real_r_reversal_preserves_nonsymmetric_fractional_weights(tmp_path: Path) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input", strategy="reference_xsec_reversal")

    report = run_strict_backtest(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[4].isoformat(),
        out_dir=tmp_path / "output",
        rscript=RSCRIPT or "Rscript",
    )

    first = _observations(report)[0]["strategy"]["decision"]
    values = [float(first[key]) for key in ("sec-a", "sec-b", "sec-c")]
    assert len(set(values)) == 3
    assert sum(values) == pytest.approx(0.0, abs=1e-12)
    assert sum(abs(value) for value in values) == pytest.approx(1.0)
    assert all(not isinstance(value, int) for value in values)


def test_reversal_panel_and_real_r_replay_ignore_ambient_decimal_precision(
    tmp_path: Path,
) -> None:
    from sibyl.research.r_backtest import runner
    from sibyl.research.r_backtest.data import load_dataset

    manifest, protocol, days = _fixture(tmp_path / "input", strategy="reference_xsec_reversal")
    for security_id, first_close in (
        ("sec-a", 10.01),
        ("sec-b", 10.005),
        ("sec-c", 30.03),
    ):
        price_path = manifest.parent / f"{security_id}.parquet"
        rows = pq.read_table(price_path).to_pylist()
        if security_id == "sec-b":
            for row in rows[1:]:
                for field in ("open", "high", "low", "close"):
                    row[field] /= 2
        for field in ("open", "high", "low", "close"):
            rows[1][field] = first_close
        _write_prices(price_path, rows)
        manifest_data = json.loads(manifest.read_text())
        manifest_data["prices"][security_id]["sha256"] = _sha256(price_path)
        manifest.write_text(json.dumps(manifest_data))
    _set_actions(
        manifest,
        [
            {
                "security_id": "sec-b",
                "date": days[1].isoformat(),
                "kind": "split",
                "known_from": days[1].isoformat(),
                "ratio": 2,
            },
            {
                "security_id": "sec-b",
                "date": days[1].isoformat(),
                "kind": "dividend",
                "known_from": days[1].isoformat(),
                "amount_cents": 0.25,
                "payment_date": days[2].isoformat(),
            },
        ],
    )

    panels: list[dict[str, object]] = []
    reports: list[dict[str, Any]] = []
    for precision in (2, 50):
        with localcontext() as context:
            context.prec = precision
            panel, _ = runner._prepare_panel(
                load_dataset(manifest),
                runner._load_protocol(protocol),
                days[4],
            )
            panels.append(panel)
            reports.append(
                run_strict_backtest(
                    dataset_manifest=manifest,
                    protocol_path=protocol,
                    as_of=days[4].isoformat(),
                    out_dir=tmp_path / f"output-{precision}",
                    rscript=RSCRIPT or "Rscript",
                )
            )

    assert panels[0] == panels[1]
    low_rows = _observations(reports[0])
    high_rows = _observations(reports[1])
    assert low_rows == high_rows
    assert low_rows[0]["strategy"]["decision"]


@pytest.mark.parametrize("strategy", ["reference_equal_weight", "reference_xsec_reversal"])
@pytest.mark.parametrize("hostile", [False, True])
def test_real_r_exact_retry_ignores_caller_decimal_settings(
    tmp_path: Path, strategy: str, hostile: bool
) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input", strategy=strategy)
    raw = json.loads(protocol.read_text())
    raw["costs"]["per_side_bps"] = 10
    protocol.write_text(json.dumps(raw))
    kwargs: dict[str, Any] = dict(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[4].isoformat(),
        out_dir=tmp_path / "output",
        rscript=RSCRIPT or "Rscript",
    )
    accepted = run_strict_backtest(**kwargs)
    expected = _observations(accepted)
    for rounding in (ROUND_DOWN, ROUND_UP):
        with localcontext() as context:
            context.rounding = rounding
            if hostile:
                context.prec = 3
                context.Emin, context.Emax = -2, 2
                context.clamp, context.capitals = 1, 0
                context.traps[Inexact] = True
                context.traps[Rounded] = True
            context.flags[Rounded] = True
            before = repr(context)
            try:
                retry = run_strict_backtest(**kwargs)
            finally:
                assert repr(context) == before
        assert retry["evidence"]["run_status"] == "exact_retry"
        assert retry["experiment_id"] == accepted["experiment_id"]
        assert _observations(retry) == expected


def test_nonfinite_reversal_normalization_cannot_replace_accepted_evidence(tmp_path: Path) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input", strategy="reference_xsec_reversal")
    kwargs: dict[str, Any] = dict(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[2].isoformat(),
        out_dir=tmp_path / "output",
        rscript=RSCRIPT or "Rscript",
    )
    accepted = run_strict_backtest(**kwargs)
    ledger, report = Path(accepted["ledger_path"]), Path(accepted["report_path"])
    before_ledger, before_report = ledger.read_bytes(), report.read_bytes()
    manifest_data = json.loads(manifest.read_text())
    for security_id in ("sec-a", "sec-b", "sec-c"):
        path = manifest.parent / f"{security_id}.parquet"
        rows = pq.read_table(path).to_pylist()
        for index, row in enumerate(rows):
            value = 30.0 if security_id == "sec-c" else (1e-307 if index == 0 else 15.0)
            for field in ("open", "high", "low", "close"):
                row[field] = value
        _write_prices(path, rows)
        manifest_data["prices"][security_id]["sha256"] = _sha256(path)
    manifest.write_text(json.dumps(manifest_data))
    with pytest.raises(BacktestValidationError, match="R reference exited.*nonfinite"):
        run_strict_backtest(**kwargs)
    assert ledger.read_bytes() == before_ledger
    assert report.read_bytes() == before_report


def test_r_generator_emits_full_precision_and_explicit_flat_cash(tmp_path: Path) -> None:
    panel: dict[str, Any] = {
        "schema_version": 1,
        "strategy": "reference_equal_weight",
        "seed": 17,
        "rows": [
            {
                "date": "2026-03-03",
                "eligible_ids": ["sec-z", "sec-a", "sec-m"],
                "returns": [0.1, -0.2, 0.3],
            }
        ],
    }
    panel_path = tmp_path / "panel.json"
    output_path = tmp_path / "output.json"
    panel_path.write_text(json.dumps(panel))
    script = Path(__file__).parents[3] / "r_strategies/strict/reference_strategies.R"
    process = subprocess.run(
        [
            RSCRIPT or "Rscript",
            "--vanilla",
            str(script),
            "--panel",
            str(panel_path),
            "--out",
            str(output_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert process.returncode == 0, process.stderr
    raw = output_path.read_text()
    assert raw.count("0.33333333333333331") == 6
    assert raw.index('"sec-z"') < raw.index('"sec-a"') < raw.index('"sec-m"')

    panel["strategy"] = "reference_xsec_reversal"
    panel["rows"][0]["returns"] = [0.1, 0.1, 0.1]
    panel_path.write_text(json.dumps(panel))
    subprocess.run(
        [
            RSCRIPT or "Rscript",
            "--vanilla",
            str(script),
            "--panel",
            str(panel_path),
            "--out",
            str(output_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    decision = json.loads(output_path.read_text())["decisions"][0]
    assert decision["strategy"] == {}
    assert decision["control"] == {}


@pytest.mark.parametrize("strategy", ["reference_equal_weight", "reference_xsec_reversal"])
def test_future_price_changes_leave_decisions_and_evidence_prefix_unchanged(
    tmp_path: Path,
    strategy: str,
) -> None:
    manifest_a, protocol_a, days = _fixture(
        tmp_path / "first", strategy=strategy, future_close=90.0
    )
    manifest_b, protocol_b, _ = _fixture(tmp_path / "second", strategy=strategy, future_close=900.0)
    out = tmp_path / "output"

    first = run_strict_backtest(
        dataset_manifest=manifest_a,
        protocol_path=protocol_a,
        as_of=days[5].isoformat(),
        out_dir=out,
        rscript=RSCRIPT or "Rscript",
    )
    accepted_prefix = _observations(first)
    second = run_strict_backtest(
        dataset_manifest=manifest_b,
        protocol_path=protocol_b,
        as_of=days[5].isoformat(),
        out_dir=out,
        rscript=RSCRIPT or "Rscript",
    )

    assert second["experiment_id"] == first["experiment_id"]
    assert second["evidence"]["run_status"] == "accepted_no_new_observations"
    assert second["evidence"]["n_appended_observations"] == 0
    assert _observations(second) == accepted_prefix
    for book in ("strategy", "benchmark"):
        assert [row[book]["decision"] for row in _observations(second)] == [
            row[book]["decision"] for row in accepted_prefix
        ]
        if strategy == "reference_xsec_reversal":
            assert len(set(accepted_prefix[0][book]["decision"].values())) > 1
    assert second["strategy_end_state"] == first["strategy_end_state"]
    assert second["benchmark_end_state"] == first["benchmark_end_state"]


def test_same_asof_retry_is_idempotent(tmp_path: Path) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input")
    kwargs: dict[str, Any] = {
        "dataset_manifest": manifest,
        "protocol_path": protocol,
        "as_of": days[4].isoformat(),
        "out_dir": tmp_path / "output",
        "rscript": RSCRIPT or "Rscript",
    }
    first = run_strict_backtest(**kwargs)
    second = run_strict_backtest(**kwargs)

    assert first["evidence"]["run_status"] == "appended"
    assert second["evidence"]["run_status"] == "exact_retry"
    assert second["evidence"]["n_appended_observations"] == 0
    assert len(_observations(second)) == 3
    definition = json.loads(Path(second["ledger_path"]).read_text())["definition"]
    timezone_hash = definition["runtime_versions"]["nyse_tzif_sha256"]
    assert len(timezone_hash) == 64
    assert set(timezone_hash) <= set("0123456789abcdef")


@pytest.mark.parametrize("seed", [-1, 2**32])
def test_real_r_seed_crosses_29_to_30_rows_and_exact_retry(tmp_path: Path, seed: int) -> None:
    manifest, protocol, days = _long_fixture(tmp_path / "input", seed=seed)
    kwargs: dict[str, Any] = {
        "dataset_manifest": manifest,
        "protocol_path": protocol,
        "out_dir": tmp_path / "output",
        "rscript": RSCRIPT or "Rscript",
    }

    first = run_strict_backtest(**kwargs, as_of=days[30].isoformat())
    extended = run_strict_backtest(**kwargs, as_of=days[31].isoformat())
    retry = run_strict_backtest(**kwargs, as_of=days[31].isoformat())

    assert first["summary"]["n_observations"] == 29
    assert first["summary"]["status"] == "insufficient_sample"
    assert extended["summary"]["n_observations"] == 30
    assert extended["summary"]["status"] == "descriptive"
    assert extended["summary"]["seed"] == seed
    assert extended["summary"]["bootstrap_seed"] == seed % (2**32)
    assert retry["evidence"]["run_status"] == "exact_retry"
    assert retry["summary"] == extended["summary"]


def test_summary_prerequisite_failure_cannot_commit_thirtieth_row(
    tmp_path: Path, monkeypatch
) -> None:
    from sibyl.research.r_backtest import runner

    manifest, protocol, days = _long_fixture(tmp_path / "input", seed=-1)
    out = tmp_path / "output"
    first = run_strict_backtest(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[30].isoformat(),
        out_dir=out,
        rscript=RSCRIPT or "Rscript",
    )
    ledger_path = Path(first["ledger_path"])
    report_path = Path(first["report_path"])
    old_ledger = ledger_path.read_bytes()
    old_report = report_path.read_bytes()

    def fail_summary(*args: object, **kwargs: object) -> dict[str, object]:
        raise BacktestValidationError("injected summary prerequisite failure")

    monkeypatch.setattr(runner, "paired_summary", fail_summary)
    with pytest.raises(BacktestValidationError, match="summary prerequisite"):
        run_strict_backtest(
            dataset_manifest=manifest,
            protocol_path=protocol,
            as_of=days[31].isoformat(),
            out_dir=out,
            rscript=RSCRIPT or "Rscript",
        )
    assert ledger_path.read_bytes() == old_ledger
    assert report_path.read_bytes() == old_report


def test_announced_exit_is_filtered_but_late_exit_fails_at_execution(tmp_path: Path) -> None:
    known_manifest, known_protocol, days = _fixture(tmp_path / "known")
    _set_protocol(known_protocol, min_names=2)
    known_membership = known_manifest.parent / "membership.jsonl"
    rows = [json.loads(line) for line in known_membership.read_text().splitlines()]
    rows[0]["effective_to"] = days[2].isoformat()
    rows[0]["effective_to_known_from"] = days[1].isoformat()
    _write_jsonl(known_membership, rows)
    _rehash_descriptor(known_manifest, "membership")

    report = run_strict_backtest(
        dataset_manifest=known_manifest,
        protocol_path=known_protocol,
        as_of=days[4].isoformat(),
        out_dir=tmp_path / "known-output",
        rscript=RSCRIPT or "Rscript",
    )
    first_trades = _observations(report)[0]["strategy"]["trades"]
    assert "sec-a" not in first_trades

    late_manifest, late_protocol, _ = _fixture(tmp_path / "late")
    _set_protocol(late_protocol, min_names=2)
    late_membership = late_manifest.parent / "membership.jsonl"
    rows = [json.loads(line) for line in late_membership.read_text().splitlines()]
    rows[0]["effective_to"] = days[2].isoformat()
    rows[0]["effective_to_known_from"] = days[3].isoformat()
    _write_jsonl(late_membership, rows)
    _rehash_descriptor(late_manifest, "membership")

    with pytest.raises(BacktestValidationError, match="actual effective membership"):
        run_strict_backtest(
            dataset_manifest=late_manifest,
            protocol_path=late_protocol,
            as_of=days[4].isoformat(),
            out_dir=tmp_path / "late-output",
            rscript=RSCRIPT or "Rscript",
        )


def test_missing_membership_rejects_before_r_scoring(tmp_path: Path, monkeypatch) -> None:
    from sibyl.research.r_backtest import runner

    manifest, protocol, days = _fixture(tmp_path / "input")
    membership = manifest.parent / "membership.jsonl"
    membership.write_text("")
    _rehash_descriptor(manifest, "membership")
    invoked = False

    def must_not_run(*args: object, **kwargs: object) -> dict[str, object]:
        nonlocal invoked
        invoked = True
        raise AssertionError("R scoring must not run")

    monkeypatch.setattr(runner, "_run_reference_r", must_not_run)
    with pytest.raises(BacktestValidationError, match="membership must contain"):
        run_strict_backtest(
            dataset_manifest=manifest,
            protocol_path=protocol,
            as_of=days[4].isoformat(),
            out_dir=tmp_path / "output",
        )
    assert invoked is False


def test_precommit_failure_preserves_prior_evidence_and_report(tmp_path: Path) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input")
    out = tmp_path / "output"
    good = run_strict_backtest(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[4].isoformat(),
        out_dir=out,
        rscript=RSCRIPT or "Rscript",
    )
    ledger_path = Path(good["ledger_path"])
    report_path = Path(good["report_path"])
    old_ledger = ledger_path.read_bytes()
    old_report = report_path.read_bytes()
    manifest_data = json.loads(manifest.read_text())
    manifest_data["prices"]["sec-a"]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(manifest_data))

    with pytest.raises(BacktestValidationError, match="hash mismatch"):
        run_strict_backtest(
            dataset_manifest=manifest,
            protocol_path=protocol,
            as_of=days[5].isoformat(),
            out_dir=out,
            rscript=RSCRIPT or "Rscript",
        )
    assert ledger_path.read_bytes() == old_ledger
    assert report_path.read_bytes() == old_report


def test_postcommit_report_failure_preserves_old_view_and_retry_recovers(
    tmp_path: Path, monkeypatch
) -> None:
    from sibyl.research.r_backtest import runner

    manifest, protocol, days = _fixture(tmp_path / "input")
    out = tmp_path / "output"
    old = run_strict_backtest(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[4].isoformat(),
        out_dir=out,
        rscript=RSCRIPT or "Rscript",
    )
    ledger_path = Path(old["ledger_path"])
    report_path = Path(old["report_path"])
    old_report = report_path.read_bytes()
    real_write = runner.atomic_write_text

    def fail_report(path: Path, text: str) -> None:
        if path.name == "report.json":
            raise OSError("injected report replacement failure")
        real_write(path, text)

    monkeypatch.setattr(runner, "atomic_write_text", fail_report)
    with pytest.raises(BacktestValidationError, match="ledger committed.*report publication"):
        run_strict_backtest(
            dataset_manifest=manifest,
            protocol_path=protocol,
            as_of=days[5].isoformat(),
            out_dir=out,
            rscript=RSCRIPT or "Rscript",
        )
    committed = json.loads(ledger_path.read_text())
    assert len(committed["observations"]) == 4
    assert report_path.read_bytes() == old_report

    monkeypatch.setattr(runner, "atomic_write_text", real_write)
    recovered = run_strict_backtest(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[5].isoformat(),
        out_dir=out,
        rscript=RSCRIPT or "Rscript",
    )
    assert recovered["evidence"]["run_status"] == "exact_retry"
    assert recovered["evidence"]["n_appended_observations"] == 0
    assert recovered["accepted_evidence"]["evidence_through"] == days[5].isoformat()


@pytest.mark.parametrize("kind", ["dividend", "terminal"])
def test_accepted_receivable_end_state_survives_historical_retry(tmp_path: Path, kind: str) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input")
    _set_protocol(protocol, min_names=2)
    action = {
        "security_id": "sec-a",
        "date": days[4].isoformat(),
        "kind": kind,
        "known_from": days[3].isoformat(),
        "amount_cents": 25 if kind == "dividend" else 1000,
        "payment_date": days[5].isoformat(),
    }
    _set_actions(manifest, [action])
    common: dict[str, Any] = {
        "dataset_manifest": manifest,
        "protocol_path": protocol,
        "out_dir": tmp_path / "output",
        "rscript": RSCRIPT or "Rscript",
    }

    early = run_strict_backtest(**common, as_of=days[3].isoformat())
    accepted = run_strict_backtest(**common, as_of=days[4].isoformat())
    historical_retry = run_strict_backtest(**common, as_of=days[3].isoformat())

    accepted_row = _observations(accepted)[-1]
    assert early["strategy_end_state"]["ending_receivables_cents"] == "0"
    for result_key, row_key in (
        ("strategy_end_state", "strategy"),
        ("benchmark_end_state", "benchmark"),
    ):
        amount = accepted_row[row_key]["receivables_cents"]
        assert amount != "0"
        assert accepted[result_key]["ending_receivables_cents"] == amount
        assert historical_retry[result_key]["ending_receivables_cents"] == amount
    assert historical_retry["evidence"]["run_status"] == "historical_retry"


def test_postcommit_report_build_failure_preserves_old_view_and_recovers_receivable(
    tmp_path: Path, monkeypatch
) -> None:
    from sibyl.research.r_backtest import runner

    manifest, protocol, days = _fixture(tmp_path / "input")
    _set_protocol(protocol, min_names=2, seed=2**32)
    _set_actions(
        manifest,
        [
            {
                "security_id": "sec-a",
                "date": days[4].isoformat(),
                "kind": "terminal",
                "known_from": days[3].isoformat(),
                "amount_cents": 1000,
                "payment_date": days[5].isoformat(),
            }
        ],
    )
    out = tmp_path / "output"
    old = run_strict_backtest(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[3].isoformat(),
        out_dir=out,
        rscript=RSCRIPT or "Rscript",
    )
    ledger_path = Path(old["ledger_path"])
    report_path = Path(old["report_path"])
    old_report = report_path.read_bytes()
    real_build = runner._accepted_report

    def fail_build(*args: object, **kwargs: object) -> dict[str, object]:
        raise RuntimeError("injected derived report build failure")

    monkeypatch.setattr(runner, "_accepted_report", fail_build)
    with pytest.raises(BacktestValidationError, match="ledger committed.*report build"):
        run_strict_backtest(
            dataset_manifest=manifest,
            protocol_path=protocol,
            as_of=days[4].isoformat(),
            out_dir=out,
            rscript=RSCRIPT or "Rscript",
        )
    committed = json.loads(ledger_path.read_text())
    assert len(committed["observations"]) == 3
    assert report_path.read_bytes() == old_report

    monkeypatch.setattr(runner, "_accepted_report", real_build)
    recovered = run_strict_backtest(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[4].isoformat(),
        out_dir=out,
        rscript=RSCRIPT or "Rscript",
    )
    assert recovered["evidence"]["run_status"] == "exact_retry"
    assert recovered["strategy_end_state"]["ending_receivables_cents"] != "0"


@pytest.mark.parametrize("strategy", ["reference_equal_weight", "reference_xsec_reversal"])
def test_historical_retry_keeps_newer_accepted_provenance_and_horizon(
    tmp_path: Path, strategy: str
) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input", strategy=strategy)
    out = tmp_path / "output"
    early_kwargs: dict[str, Any] = {
        "dataset_manifest": manifest,
        "protocol_path": protocol,
        "as_of": days[4].isoformat(),
        "out_dir": out,
        "rscript": RSCRIPT or "Rscript",
    }
    first = run_strict_backtest(**early_kwargs)
    prefix = _observations(first)
    later = run_strict_backtest(**{**early_kwargs, "as_of": days[5].isoformat()})
    extended = _observations(later)
    assert extended[: len(prefix)] == prefix
    for book in ("strategy", "benchmark"):
        assert [row[book]["decision"] for row in extended[: len(prefix)]] == [
            row[book]["decision"] for row in prefix
        ]
        if strategy == "reference_xsec_reversal":
            assert len(set(prefix[0][book]["decision"].values())) > 1
    retry = run_strict_backtest(**early_kwargs)

    assert retry["evidence"]["run_status"] == "historical_retry"
    assert retry["requested_run"]["as_of"] == days[4].isoformat()
    assert retry["accepted_evidence"]["as_of"] == days[5].isoformat()
    assert retry["accepted_evidence"]["dataset_hash"] == later["accepted_evidence"]["dataset_hash"]
    assert retry["accepted_evidence"]["evidence_through"] == days[5].isoformat()
    assert retry["summary"]["n_observations"] == 4
    assert _observations(retry) == extended
    assert retry["strategy_end_state"] == later["strategy_end_state"]
    assert retry["benchmark_end_state"] == later["benchmark_end_state"]


def test_concurrent_historical_retry_cannot_overwrite_newer_report(
    tmp_path: Path, monkeypatch
) -> None:
    from sibyl.research.r_backtest import runner

    manifest, protocol, days = _fixture(tmp_path / "input")
    newer_manifest, _, _ = _fixture(tmp_path / "newer-input")
    action = dict(
        security_id="sec-a",
        date=days[5].isoformat(),
        kind="dividend",
        known_from=days[5].isoformat(),
        amount_cents=100,
        payment_date=days[6].isoformat(),
    )
    for path in (manifest, newer_manifest):
        _set_actions(path, [action])
    newer_data = json.loads(newer_manifest.read_text())
    newer_data["generated_at"] = "2026-03-12T00:00:00Z"
    newer_manifest.write_text(json.dumps(newer_data))
    out = tmp_path / "output"
    common: dict[str, Any] = {
        "dataset_manifest": manifest,
        "protocol_path": protocol,
        "out_dir": out,
        "rscript": RSCRIPT or "Rscript",
    }
    previous = run_strict_backtest(**common, as_of=days[4].isoformat())
    old_ready, release_old = Event(), Event()
    request = local()
    real_definition = runner._definition

    def pause_before_publication(*args, **kwargs):
        definition = real_definition(*args, **kwargs)
        if getattr(request, "older", False):
            old_ready.set()
            assert release_old.wait(timeout=20), "newer publication did not finish"
        return definition

    def old_request():
        request.older = True
        return run_strict_backtest(**common, as_of=days[4].isoformat())

    monkeypatch.setattr(runner, "_definition", pause_before_publication)
    with ThreadPoolExecutor(max_workers=2) as pool:
        early = pool.submit(old_request)
        try:
            assert old_ready.wait(timeout=10), "older request never reached publication"
            late = pool.submit(
                run_strict_backtest,
                **{**common, "dataset_manifest": newer_manifest},
                as_of=days[5].isoformat(),
            )
            latest = late.result(timeout=15)
            accepted_ledger = Path(latest["ledger_path"]).read_bytes()
        finally:
            release_old.set()
        older_result = early.result(timeout=15)

    published = json.loads(Path(latest["report_path"]).read_text())
    assert published == older_result
    assert published["requested_run"]["as_of"] == days[4].isoformat()
    assert published["evidence"]["run_status"] == "historical_retry"
    assert published["accepted_evidence"]["evidence_through"] == days[5].isoformat()
    assert published["accepted_evidence"]["as_of"] == days[5].isoformat()
    assert published["summary"]["n_observations"] == 4
    assert published["accepted_evidence"] == latest["accepted_evidence"]
    assert published["dataset_provenance"] == latest["dataset_provenance"]
    assert published["dataset_provenance"] != previous["dataset_provenance"]
    assert published["summary"] == latest["summary"]
    for book in ("strategy", "benchmark"):
        state = f"{book}_end_state"
        assert published[state] == latest[state]
        assert published[state] != previous[state]
        assert published[state]["ending_receivables_cents"] != "0"
        assert published[state]["pending_decisions"][0]["date"] == days[5].isoformat()
    assert Path(latest["ledger_path"]).read_bytes() == accepted_ledger


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"schema_version": True}, "schema_version"),
        ({"evaluation_start": "2026-03-03"}, "warm-up"),
        ({"min_names": 4}, "min_names=4"),
    ],
)
def test_protocol_and_locked_warmup_fail_closed(
    tmp_path: Path, change: dict[str, object], message: str
) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input")
    _set_protocol(protocol, **change)

    with pytest.raises(BacktestValidationError, match=message):
        run_strict_backtest(
            dataset_manifest=manifest,
            protocol_path=protocol,
            as_of=days[4].isoformat(),
            out_dir=tmp_path / "output",
            rscript=RSCRIPT or "Rscript",
        )


def test_known_terminal_is_filtered_but_late_known_terminal_is_not(tmp_path: Path) -> None:
    from sibyl.research.r_backtest import runner
    from sibyl.research.r_backtest.data import load_dataset

    known_manifest, known_protocol_path, days = _fixture(tmp_path / "known")
    _set_protocol(known_protocol_path, min_names=2)
    known_action = {
        "security_id": "sec-a",
        "date": days[5].isoformat(),
        "kind": "terminal",
        "known_from": days[4].isoformat(),
        "amount_cents": 1000,
        "payment_date": days[5].isoformat(),
    }
    _set_actions(known_manifest, [known_action])
    known_panel, _ = runner._prepare_panel(
        load_dataset(known_manifest),
        runner._load_protocol(known_protocol_path),
        days[4],
    )
    known_rows = known_panel["rows"]
    assert isinstance(known_rows, list)
    assert "sec-a" not in known_rows[-1]["eligible_ids"]

    late_manifest, late_protocol_path, _ = _fixture(tmp_path / "late")
    _set_protocol(late_protocol_path, min_names=2)
    _set_actions(late_manifest, [{**known_action, "known_from": days[5].isoformat()}])
    late_panel, _ = runner._prepare_panel(
        load_dataset(late_manifest),
        runner._load_protocol(late_protocol_path),
        days[4],
    )
    late_rows = late_panel["rows"]
    assert isinstance(late_rows, list)
    assert "sec-a" in late_rows[-1]["eligible_ids"]


def test_strict_replay_debits_transaction_cost_exactly_once(tmp_path: Path) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input")
    protocol_data = json.loads(protocol.read_text())
    protocol_data["costs"]["per_side_bps"] = 10
    protocol.write_text(json.dumps(protocol_data))

    report = run_strict_backtest(
        dataset_manifest=manifest,
        protocol_path=protocol,
        as_of=days[4].isoformat(),
        out_dir=tmp_path / "output",
        rscript=RSCRIPT or "Rscript",
    )
    first = _observations(report)[0]["strategy"]
    cost = float(first["transaction_cost_cents"])
    assert cost > 0
    assert first["gross_return"] - first["net_return"] == pytest.approx(cost / 1_000_000)


def test_missing_adjacent_feature_price_fails_instead_of_pruning_name(tmp_path: Path) -> None:
    manifest, protocol, days = _fixture(tmp_path / "input")
    price_path = manifest.parent / "sec-a.parquet"
    rows = pq.read_table(price_path).to_pylist()
    rows[1]["close"] = None
    _write_prices(price_path, rows)
    manifest_data = json.loads(manifest.read_text())
    manifest_data["prices"]["sec-a"]["sha256"] = _sha256(price_path)
    manifest.write_text(json.dumps(manifest_data))

    with pytest.raises(BacktestValidationError, match="ADV history.*sec-a|sec-a.*ADV history"):
        run_strict_backtest(
            dataset_manifest=manifest,
            protocol_path=protocol,
            as_of=days[4].isoformat(),
            out_dir=tmp_path / "output",
            rscript=RSCRIPT or "Rscript",
        )
