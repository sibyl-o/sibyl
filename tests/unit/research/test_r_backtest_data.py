"""Behavioral tests for the strict R-backtest dataset boundary."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sibyl.research.r_backtest.data import (
    BacktestValidationError,
    CorporateAction,
    MarketSession,
    Membership,
    PriceBar,
    StrictDataset,
    load_dataset,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{json.dumps(row)}\n" for row in rows))


def _write_prices(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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


def _rehash(manifest_path: Path, key: str, *, security_id: str | None = None) -> None:
    manifest = json.loads(manifest_path.read_text())
    descriptor = manifest[key] if security_id is None else manifest[key][security_id]
    descriptor["sha256"] = _sha256(manifest_path.parent / descriptor["path"])
    manifest_path.write_text(json.dumps(manifest))


def _replace_jsonl(manifest_path: Path, key: str, rows: list[dict[str, Any]]) -> None:
    manifest = json.loads(manifest_path.read_text())
    path = manifest_path.parent / manifest[key]["path"]
    _write_jsonl(path, rows)
    _rehash(manifest_path, key)


def _replace_prices(manifest_path: Path, security_id: str, rows: list[dict[str, Any]]) -> None:
    manifest = json.loads(manifest_path.read_text())
    path = manifest_path.parent / manifest["prices"][security_id]["path"]
    _write_prices(path, rows)
    _rehash(manifest_path, "prices", security_id=security_id)


def make_dataset(tmp_path: Path) -> Path:
    sessions = tmp_path / "sessions.jsonl"
    membership = tmp_path / "membership.jsonl"
    actions = tmp_path / "actions.jsonl"
    price_path = tmp_path / "prices" / "A.parquet"
    _write_jsonl(
        sessions,
        [
            {
                "date": "2024-01-02",
                "open_at": "2024-01-02T09:30:00-05:00",
                "close_at": "2024-01-02T16:00:00-05:00",
            },
            {
                "date": "2024-01-03",
                "open_at": "2024-01-03T09:30:00-05:00",
                "close_at": "2024-01-03T16:00:00-05:00",
            },
            {
                "date": "2024-01-04",
                "open_at": "2024-01-04T09:30:00-05:00",
                "close_at": "2024-01-04T16:00:00-05:00",
            },
        ],
    )
    _write_jsonl(
        membership,
        [
            {
                "security_id": "sec-a",
                "ticker": "A",
                "effective_from": "2024-01-01",
                "effective_to": None,
                "known_from": "2023-12-15",
                "effective_to_known_from": None,
            }
        ],
    )
    _write_jsonl(actions, [])
    _write_prices(
        price_path,
        [
            {
                "date": date(2024, 1, 2),
                "open": 10.0,
                "high": 11.0,
                "low": 9.5,
                "close": 10.5,
                "volume": 1000.0,
            },
            {
                "date": date(2024, 1, 3),
                "open": 10.5,
                "high": 12.0,
                "low": 10.0,
                "close": None,
                "volume": None,
            },
        ],
    )
    manifest = {
        "schema_version": 1,
        "universe_id": "tiny-us-equities",
        "provider": "fixture-provider",
        "price_basis": "raw",
        "generated_at": "2024-01-04T12:00:00+00:00",
        "sessions": {
            "path": "sessions.jsonl",
            "sha256": _sha256(sessions),
            "source": "fixture exchange calendar",
            "coverage_start": "2024-01-01",
            "coverage_end": "2024-01-05",
        },
        "membership": {
            "path": "membership.jsonl",
            "sha256": _sha256(membership),
            "source": "fixture point-in-time membership",
        },
        "corporate_actions": {
            "path": "actions.jsonl",
            "sha256": _sha256(actions),
            "source": "fixture complete action ledger",
            "complete_from": "2024-01-01",
            "complete_through": "2024-01-05",
        },
        "prices": {"sec-a": {"path": "prices/A.parquet", "sha256": _sha256(price_path)}},
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    return manifest_path


def mutate_price_file(path: Path) -> None:
    path.write_bytes(path.read_bytes() + b"changed")


def test_valid_raw_price_manifest_loads_frozen_boundary(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)

    dataset = load_dataset(manifest)

    assert isinstance(dataset, StrictDataset)
    assert dataset.universe_id == "tiny-us-equities"
    assert dataset.coverage_start == date(2024, 1, 1)
    assert dataset.coverage_end == date(2024, 1, 5)
    assert dataset.sessions == (
        MarketSession(
            day=date(2024, 1, 2),
            open_at=datetime.fromisoformat("2024-01-02T09:30:00-05:00"),
            close_at=datetime.fromisoformat("2024-01-02T16:00:00-05:00"),
        ),
        MarketSession(
            day=date(2024, 1, 3),
            open_at=datetime.fromisoformat("2024-01-03T09:30:00-05:00"),
            close_at=datetime.fromisoformat("2024-01-03T16:00:00-05:00"),
        ),
        MarketSession(
            day=date(2024, 1, 4),
            open_at=datetime.fromisoformat("2024-01-04T09:30:00-05:00"),
            close_at=datetime.fromisoformat("2024-01-04T16:00:00-05:00"),
        ),
    )
    assert dataset.membership == (
        Membership(
            "sec-a",
            "A",
            date(2024, 1, 1),
            None,
            date(2023, 12, 15),
            None,
        ),
    )
    assert dataset.actions == ()
    assert dataset.prices["sec-a"][date(2024, 1, 2)] == PriceBar(
        Decimal("1000.0"),
        Decimal("1100.0"),
        Decimal("950.0"),
        Decimal("1050.0"),
        Decimal("1000.0"),
    )
    assert dataset.prices["sec-a"][date(2024, 1, 3)].close_cents is None
    assert dataset.prices["sec-a"][date(2024, 1, 3)].volume is None
    assert dataset.manifest_hash == _sha256(manifest)
    assert dataset.provenance == {
        "schema_version": 1,
        "provider": "fixture-provider",
        "price_basis": "raw",
        "generated_at": "2024-01-04T12:00:00+00:00",
        "sessions_source": "fixture exchange calendar",
        "membership_source": "fixture point-in-time membership",
        "corporate_actions_source": "fixture complete action ledger",
    }


@pytest.mark.parametrize("bad_version", [1.0, True])
def test_manifest_schema_version_requires_nonbool_integer_one(
    tmp_path: Path, bad_version: object
) -> None:
    manifest_path = make_dataset(tmp_path)
    manifest = json.loads(manifest_path.read_text())
    manifest["schema_version"] = bad_version
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(BacktestValidationError, match="schema_version must be 1"):
        load_dataset(manifest_path)


def test_loaded_same_day_split_then_dividend_composes_in_replay(tmp_path: Path) -> None:
    """Distinct same-day action kinds are valid and use post-split shares."""

    manifest_path = make_dataset(tmp_path)
    _replace_jsonl(
        manifest_path,
        "corporate_actions",
        [
            {
                "security_id": "sec-a",
                "date": "2024-01-04",
                "kind": "split",
                "known_from": "2024-01-04",
                "ratio": 2,
            },
            {
                "security_id": "sec-a",
                "date": "2024-01-04",
                "kind": "dividend",
                "known_from": "2024-01-04",
                "amount_cents": 100,
                "payment_date": "2024-01-04",
            },
        ],
    )
    _replace_prices(
        manifest_path,
        "sec-a",
        [
            {
                "date": date(2024, 1, 2),
                "open": 10.0,
                "high": 10.0,
                "low": 10.0,
                "close": 10.0,
                "volume": 1_000_000.0,
            },
            {
                "date": date(2024, 1, 3),
                "open": 10.0,
                "high": 10.0,
                "low": 10.0,
                "close": 10.0,
                "volume": 1_000_000.0,
            },
            {
                "date": date(2024, 1, 4),
                "open": 5.0,
                "high": 5.0,
                "low": 5.0,
                "close": 5.0,
                "volume": 1_000_000.0,
            },
        ],
    )
    dataset = load_dataset(manifest_path)

    from sibyl.research.r_backtest.accounting import (
        CostSpec,
        TargetDecision,
        replay_target_book,
    )

    result = replay_target_book(
        dataset,
        (TargetDecision(date(2024, 1, 2), {"sec-a": Decimal(1)}),),
        start=date(2024, 1, 3),
        end=date(2024, 1, 4),
        capital_base_cents=100_000,
        book="long_only",
        max_gross=1,
        costs=CostSpec(),
    )

    assert len(dataset.actions) == 2
    assert result.rows[-1]["cash_cents"] == "20000"
    assert result.rows[-1]["holdings"]["sec-a"]["shares"] == "200"
    assert result.rows[-1]["nav_cents"] == "120000"


def test_changed_price_bytes_are_rejected(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    mutate_price_file(tmp_path / "prices/A.parquet")

    with pytest.raises(BacktestValidationError, match="hash"):
        load_dataset(manifest)


def test_known_holiday_adjacency_is_allowed(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(
        manifest,
        "sessions",
        [
            {
                "date": "2024-01-12",
                "open_at": "2024-01-12T09:30:00-05:00",
                "close_at": "2024-01-12T16:00:00-05:00",
            },
            {
                "date": "2024-01-16",
                "open_at": "2024-01-16T09:30:00-05:00",
                "close_at": "2024-01-16T16:00:00-05:00",
            },
        ],
    )
    data = json.loads(manifest.read_text())
    data["sessions"]["coverage_start"] = "2024-01-12"
    data["sessions"]["coverage_end"] = "2024-01-16"
    data["corporate_actions"]["complete_from"] = "2024-01-12"
    data["corporate_actions"]["complete_through"] = "2024-01-16"
    manifest.write_text(json.dumps(data))
    _replace_prices(
        manifest,
        "sec-a",
        [
            {"date": date(2024, 1, 12), "open": 10, "high": 11, "low": 9, "close": 10, "volume": 1},
            {"date": date(2024, 1, 16), "open": 10, "high": 11, "low": 9, "close": 10, "volume": 1},
        ],
    )

    assert [session.day for session in load_dataset(manifest).sessions] == [
        date(2024, 1, 12),
        date(2024, 1, 16),
    ]


def test_price_date_absent_from_session_calendar_fails(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    _replace_prices(
        manifest,
        "sec-a",
        [{"date": date(2024, 1, 5), "open": 10, "high": 11, "low": 9, "close": 10, "volume": 1}],
    )

    with pytest.raises(BacktestValidationError, match="session calendar"):
        load_dataset(manifest)


def test_calendar_rows_outside_declared_bounds_fail(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    data = json.loads(manifest.read_text())
    data["sessions"]["coverage_start"] = "2024-01-03"
    manifest.write_text(json.dumps(data))

    with pytest.raises(BacktestValidationError, match="coverage"):
        load_dataset(manifest)


def test_membership_visibility_is_point_in_time_and_half_open(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(
        manifest,
        "membership",
        [
            {
                "security_id": "sec-a",
                "ticker": "A",
                "effective_from": "2024-01-01",
                "effective_to": "2024-01-04",
                "known_from": "2024-01-03",
                "effective_to_known_from": "2024-01-03",
            }
        ],
    )
    dataset = load_dataset(manifest)

    assert dataset.members_on(date(2024, 1, 2)) == frozenset()
    assert dataset.members_on(date(2024, 1, 2), known_on=date(2024, 1, 3)) == frozenset({"sec-a"})
    assert dataset.members_on(date(2024, 1, 3)) == frozenset({"sec-a"})
    assert dataset.members_on(date(2024, 1, 4)) == frozenset()
    with pytest.raises(BacktestValidationError, match="coverage"):
        dataset.members_on(date(2024, 1, 6))


def test_late_known_exit_does_not_leak_or_erase_history(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(
        manifest,
        "sessions",
        [
            {
                "date": "2021-06-01",
                "open_at": "2021-06-01T09:30:00-04:00",
                "close_at": "2021-06-01T16:00:00-04:00",
            },
            {
                "date": "2022-07-01",
                "open_at": "2022-07-01T09:30:00-04:00",
                "close_at": "2022-07-01T16:00:00-04:00",
            },
            {
                "date": "2022-07-05",
                "open_at": "2022-07-05T09:30:00-04:00",
                "close_at": "2022-07-05T16:00:00-04:00",
            },
        ],
    )
    data = json.loads(manifest.read_text())
    data["sessions"]["coverage_start"] = "2020-01-01"
    data["sessions"]["coverage_end"] = "2022-07-05"
    data["corporate_actions"]["complete_from"] = "2020-01-01"
    data["corporate_actions"]["complete_through"] = "2022-07-05"
    manifest.write_text(json.dumps(data))
    _replace_prices(manifest, "sec-a", [])
    _replace_jsonl(
        manifest,
        "membership",
        [
            {
                "security_id": "sec-a",
                "ticker": "A",
                "effective_from": "2020-01-02",
                "effective_to": "2022-06-30",
                "known_from": "2019-12-20",
                "effective_to_known_from": "2022-07-05",
            }
        ],
    )
    dataset = load_dataset(manifest)

    assert dataset.members_on(date(2021, 6, 1)) == frozenset({"sec-a"})
    assert dataset.members_on(date(2022, 7, 1), known_on=date(2022, 7, 1)) == frozenset({"sec-a"})
    assert dataset.members_on(date(2022, 7, 1), known_on=date(2022, 7, 5)) == frozenset()


@pytest.mark.parametrize("knowledge_field", ["known_from", "effective_to_known_from"])
def test_membership_knowledge_inside_coverage_must_be_a_session_label(
    tmp_path: Path, knowledge_field: str
) -> None:
    manifest = make_dataset(tmp_path)
    row = {
        "security_id": "sec-a",
        "ticker": "A",
        "effective_from": "2024-01-01",
        "effective_to": "2024-01-05",
        "known_from": "2024-01-02",
        "effective_to_known_from": "2024-01-03",
    }
    row[knowledge_field] = "2024-01-05"
    _replace_jsonl(manifest, "membership", [row])

    with pytest.raises(BacktestValidationError, match="decision-session"):
        load_dataset(manifest)


@pytest.mark.parametrize(
    ("effective_to", "effective_to_known_from"),
    [(None, "2024-01-03"), ("2024-01-04", None)],
)
def test_exit_and_exit_knowledge_must_be_present_together(
    tmp_path: Path,
    effective_to: str | None,
    effective_to_known_from: str | None,
) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(
        manifest,
        "membership",
        [
            {
                "security_id": "sec-a",
                "ticker": "A",
                "effective_from": "2024-01-01",
                "effective_to": effective_to,
                "known_from": "2023-12-15",
                "effective_to_known_from": effective_to_known_from,
            }
        ],
    )

    with pytest.raises(BacktestValidationError, match="effective_to"):
        load_dataset(manifest)


def test_as_known_multiple_visible_rows_for_one_security_fail(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    sessions = json.loads((tmp_path / "sessions.jsonl").read_text().splitlines()[0])
    sessions.update(
        {
            "date": "2024-01-05",
            "open_at": "2024-01-05T09:30:00-05:00",
            "close_at": "2024-01-05T16:00:00-05:00",
        }
    )
    existing_sessions = [
        json.loads(line) for line in (tmp_path / "sessions.jsonl").read_text().splitlines()
    ]
    _replace_jsonl(manifest, "sessions", [*existing_sessions, sessions])
    _replace_jsonl(
        manifest,
        "membership",
        [
            {
                "security_id": "sec-a",
                "ticker": "OLD",
                "effective_from": "2024-01-01",
                "effective_to": "2024-01-03",
                "known_from": "2023-12-15",
                "effective_to_known_from": "2024-01-05",
            },
            {
                "security_id": "sec-a",
                "ticker": "NEW",
                "effective_from": "2024-01-03",
                "effective_to": None,
                "known_from": "2024-01-03",
                "effective_to_known_from": None,
            },
        ],
    )
    dataset = load_dataset(manifest)

    with pytest.raises(BacktestValidationError, match="multiple visible"):
        dataset.members_on(date(2024, 1, 3), known_on=date(2024, 1, 3))


def test_as_known_visible_ticker_collision_between_security_ids_fails(
    tmp_path: Path,
) -> None:
    manifest = make_dataset(tmp_path)
    second_price_path = tmp_path / "prices" / "B.parquet"
    _write_prices(second_price_path, [])
    data = json.loads(manifest.read_text())
    data["prices"]["sec-b"] = {
        "path": "prices/B.parquet",
        "sha256": _sha256(second_price_path),
    }
    manifest.write_text(json.dumps(data))
    existing_sessions = [
        json.loads(line) for line in (tmp_path / "sessions.jsonl").read_text().splitlines()
    ]
    _replace_jsonl(
        manifest,
        "sessions",
        [
            *existing_sessions,
            {
                "date": "2024-01-05",
                "open_at": "2024-01-05T09:30:00-05:00",
                "close_at": "2024-01-05T16:00:00-05:00",
            },
        ],
    )
    _replace_jsonl(
        manifest,
        "membership",
        [
            {
                "security_id": "sec-a",
                "ticker": "SAME",
                "effective_from": "2024-01-01",
                "effective_to": "2024-01-03",
                "known_from": "2023-12-15",
                "effective_to_known_from": "2024-01-05",
            },
            {
                "security_id": "sec-b",
                "ticker": "SAME",
                "effective_from": "2024-01-03",
                "effective_to": None,
                "known_from": "2024-01-03",
                "effective_to_known_from": None,
            },
        ],
    )
    dataset = load_dataset(manifest)

    with pytest.raises(BacktestValidationError, match="ticker"):
        dataset.members_on(date(2024, 1, 3), known_on=date(2024, 1, 3))


def test_stale_ticker_reuse_keeps_security_ids_distinct(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    second_price_path = tmp_path / "prices" / "B.parquet"
    _write_prices(second_price_path, [])
    data = json.loads(manifest.read_text())
    data["prices"]["sec-b"] = {
        "path": "prices/B.parquet",
        "sha256": _sha256(second_price_path),
    }
    manifest.write_text(json.dumps(data))
    _replace_jsonl(
        manifest,
        "membership",
        [
            {
                "security_id": "sec-a",
                "ticker": "SAME",
                "effective_from": "2024-01-01",
                "effective_to": "2024-01-03",
                "known_from": "2023-12-01",
                "effective_to_known_from": "2024-01-03",
            },
            {
                "security_id": "sec-b",
                "ticker": "SAME",
                "effective_from": "2024-01-03",
                "effective_to": None,
                "known_from": "2024-01-03",
                "effective_to_known_from": None,
            },
        ],
    )

    dataset = load_dataset(manifest)

    assert dataset.members_on(date(2024, 1, 2)) == frozenset({"sec-a"})
    assert dataset.members_on(date(2024, 1, 3)) == frozenset({"sec-b"})
    assert dataset.prices["sec-b"] == {}


@pytest.mark.parametrize(
    ("key", "rows", "message"),
    [
        (
            "membership",
            [
                {
                    "security_id": "sec-a",
                    "ticker": "A",
                    "effective_from": "2024-01-01",
                    "effective_to": "2024-01-04",
                    "known_from": "2023-12-01",
                    "effective_to_known_from": "2024-01-03",
                },
                {
                    "security_id": "sec-a",
                    "ticker": "A2",
                    "effective_from": "2024-01-03",
                    "effective_to": None,
                    "known_from": "2024-01-03",
                    "effective_to_known_from": None,
                },
            ],
            "overlap",
        ),
        (
            "membership",
            [
                {
                    "security_id": "sec-a",
                    "ticker": "A",
                    "effective_from": "2024-01-01",
                    "effective_to": None,
                    "known_from": "2023-12-01",
                    "effective_to_known_from": None,
                },
                {
                    "security_id": "sec-b",
                    "ticker": "A",
                    "effective_from": "2024-01-03",
                    "effective_to": None,
                    "known_from": "2024-01-03",
                    "effective_to_known_from": None,
                },
            ],
            "ticker",
        ),
    ],
)
def test_membership_overlaps_fail(
    tmp_path: Path, key: str, rows: list[dict[str, Any]], message: str
) -> None:
    manifest = make_dataset(tmp_path)
    if any(row["security_id"] == "sec-b" for row in rows):
        second = tmp_path / "prices" / "B.parquet"
        _write_prices(second, [])
        data = json.loads(manifest.read_text())
        data["prices"]["sec-b"] = {"path": "prices/B.parquet", "sha256": _sha256(second)}
        manifest.write_text(json.dumps(data))
    _replace_jsonl(manifest, key, rows)

    with pytest.raises(BacktestValidationError, match=message):
        load_dataset(manifest)


def test_unknown_security_ids_fail(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(
        manifest,
        "membership",
        [
            {
                "security_id": "missing",
                "ticker": "M",
                "effective_from": "2024-01-01",
                "effective_to": None,
                "known_from": "2024-01-01",
                "effective_to_known_from": None,
            }
        ],
    )

    with pytest.raises(BacktestValidationError, match="unknown security_id"):
        load_dataset(manifest)


def test_missing_membership_rows_fail_instead_of_inventing_a_universe(
    tmp_path: Path,
) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(manifest, "membership", [])

    with pytest.raises(BacktestValidationError, match="membership.*row"):
        load_dataset(manifest)


@pytest.mark.parametrize(
    "rows",
    [
        [{"date": date(2024, 1, 2), "open": -1, "high": 11, "low": 9, "close": 10, "volume": 1}],
        [
            {
                "date": date(2024, 1, 2),
                "open": float("inf"),
                "high": 11,
                "low": 9,
                "close": 10,
                "volume": 1,
            }
        ],
        [{"date": date(2024, 1, 2), "open": 12, "high": 11, "low": 9, "close": 10, "volume": 1}],
        [{"date": date(2024, 1, 2), "open": 10, "high": 11, "low": 9, "close": 10, "volume": -1}],
    ],
)
def test_invalid_price_values_fail(tmp_path: Path, rows: list[dict[str, Any]]) -> None:
    manifest = make_dataset(tmp_path)
    _replace_prices(manifest, "sec-a", rows)

    with pytest.raises(BacktestValidationError, match="price|OHLC|volume|finite"):
        load_dataset(manifest)


def test_dollar_to_cent_conversion_ignores_ambient_decimal_precision(
    tmp_path: Path,
) -> None:
    manifest = make_dataset(tmp_path)
    price_path = tmp_path / "prices" / "A.parquet"
    schema = pa.schema(
        [
            ("date", pa.date32()),
            ("open", pa.decimal128(20, 6)),
            ("high", pa.decimal128(20, 6)),
            ("low", pa.decimal128(20, 6)),
            ("close", pa.decimal128(20, 6)),
            ("volume", pa.decimal128(20, 6)),
        ]
    )
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "date": date(2024, 1, 2),
                    "open": Decimal("12345.678901"),
                    "high": Decimal("12346.000000"),
                    "low": Decimal("12345.000000"),
                    "close": Decimal("12345.500000"),
                    "volume": Decimal("1.000000"),
                }
            ],
            schema=schema,
        ),
        price_path,
    )
    _rehash(manifest, "prices", security_id="sec-a")

    with localcontext() as context:
        context.prec = 5
        open_cents = load_dataset(manifest).prices["sec-a"][date(2024, 1, 2)].open_cents

    assert open_cents == Decimal("1234567.890100")


@pytest.mark.parametrize(
    "row",
    [
        {"open": None, "high": 9, "low": 10, "close": None},
        {"open": 12, "high": 11, "low": None, "close": None},
        {"open": 8, "high": None, "low": 9, "close": None},
        {"open": None, "high": 11, "low": None, "close": 12},
        {"open": None, "high": None, "low": 9, "close": 8},
    ],
)
def test_partial_bars_reject_contradictory_observed_ohlc_pairs(
    tmp_path: Path, row: dict[str, Any]
) -> None:
    manifest = make_dataset(tmp_path)
    _replace_prices(
        manifest,
        "sec-a",
        [
            {
                "date": date(2024, 1, 2),
                **row,
                "volume": 1,
            }
        ],
    )

    with pytest.raises(BacktestValidationError, match="OHLC"):
        load_dataset(manifest)


def test_duplicate_price_rows_fail(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    row = {"date": date(2024, 1, 2), "open": 10, "high": 11, "low": 9, "close": 10, "volume": 1}
    _replace_prices(manifest, "sec-a", [row, row])

    with pytest.raises(BacktestValidationError, match="duplicate"):
        load_dataset(manifest)


@pytest.mark.parametrize(
    "rows",
    [
        [
            {
                "security_id": "sec-a",
                "date": "2024-01-02",
                "kind": "split",
                "known_from": "2024-01-02",
                "ratio": -2,
            },
        ],
        [
            {
                "security_id": "sec-a",
                "date": "2024-01-02",
                "kind": "split",
                "known_from": "2024-01-02",
                "ratio": "NaN",
            },
        ],
        [
            {
                "security_id": "sec-a",
                "date": "2024-01-02",
                "kind": "dividend",
                "known_from": "2024-01-02",
                "amount_cents": 10,
                "payment_date": "2024-01-01",
            },
        ],
    ],
)
def test_invalid_corporate_actions_fail(tmp_path: Path, rows: list[dict[str, Any]]) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(manifest, "corporate_actions", rows)

    with pytest.raises(BacktestValidationError, match="ratio|finite|payment"):
        load_dataset(manifest)


def test_non_string_action_kind_is_a_validation_error(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(
        manifest,
        "corporate_actions",
        [
            {
                "security_id": "sec-a",
                "date": "2024-01-02",
                "kind": ["split"],
                "known_from": "2024-01-02",
            }
        ],
    )

    with pytest.raises(BacktestValidationError, match="kind"):
        load_dataset(manifest)


def test_valid_action_types_convert_money_to_decimal_cents(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(
        manifest,
        "corporate_actions",
        [
            {
                "security_id": "sec-a",
                "date": "2024-01-02",
                "kind": "split",
                "known_from": "2024-01-02",
                "ratio": 2,
            },
            {
                "security_id": "sec-a",
                "date": "2024-01-03",
                "kind": "terminal",
                "known_from": "2024-01-04",
                "amount_cents": 123.45,
                "payment_date": "2024-01-05",
            },
        ],
    )

    assert load_dataset(manifest).actions == (
        CorporateAction("sec-a", date(2024, 1, 2), "split", date(2024, 1, 2), ratio=Decimal("2")),
        CorporateAction(
            "sec-a",
            date(2024, 1, 3),
            "terminal",
            date(2024, 1, 4),
            amount_cents=Decimal("123.45"),
            payment_date=date(2024, 1, 5),
        ),
    )


def test_duplicate_same_kind_same_day_actions_fail(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(
        manifest,
        "corporate_actions",
        [
            {
                "security_id": "sec-a",
                "date": "2024-01-02",
                "kind": "split",
                "known_from": "2024-01-02",
                "ratio": 2,
            },
            {
                "security_id": "sec-a",
                "date": "2024-01-02",
                "kind": "split",
                "known_from": "2024-01-02",
                "ratio": 3,
            },
        ],
    )

    with pytest.raises(BacktestValidationError, match="duplicate split"):
        load_dataset(manifest)


def test_action_event_date_absent_from_session_calendar_fails(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(
        manifest,
        "corporate_actions",
        [
            {
                "security_id": "sec-a",
                "date": "2024-01-05",
                "kind": "dividend",
                "known_from": "2024-01-02",
                "amount_cents": 5,
                "payment_date": "2024-01-05",
            }
        ],
    )

    with pytest.raises(BacktestValidationError, match="session calendar"):
        load_dataset(manifest)


@pytest.mark.parametrize(
    "rows",
    [
        [
            {
                "date": "2024-01-02",
                "open_at": "2024-01-02T09:30:00",
                "close_at": "2024-01-02T16:00:00-05:00",
            },
        ],
        [
            {
                "date": "2024-01-02",
                "open_at": "2024-01-01T23:30:00-05:00",
                "close_at": "2024-01-02T16:00:00-05:00",
            },
        ],
        [
            {
                "date": "2024-01-02",
                "open_at": "2024-01-02T16:00:00-05:00",
                "close_at": "2024-01-02T09:30:00-05:00",
            },
        ],
    ],
)
def test_timezone_and_calendar_label_corruption_fails(
    tmp_path: Path, rows: list[dict[str, Any]]
) -> None:
    manifest = make_dataset(tmp_path)
    _replace_jsonl(manifest, "sessions", rows)

    with pytest.raises(BacktestValidationError, match="timezone|label|open"):
        load_dataset(manifest)


@pytest.mark.parametrize(
    ("open_at", "close_at", "accepted"),
    [
        ("2024-01-02T14:30:00+00:00", "2024-01-02T21:00:00+00:00", True),
        ("2024-01-03T04:30:00+14:00", "2024-01-03T11:00:00+14:00", True),
        ("2024-01-02T09:30:00+14:00", "2024-01-02T16:00:00+14:00", False),
        ("2024-01-02T23:00:00-05:00", "2024-01-03T05:00:00+00:00", False),
        ("2024-01-02T09:30:00+25:00", "2024-01-02T16:00:00-05:00", False),
    ],
)
def test_session_labels_use_nyse_day_independent_of_timestamp_offset(
    tmp_path: Path, open_at: str, close_at: str, accepted: bool
) -> None:
    manifest = make_dataset(tmp_path)
    rows = [json.loads(line) for line in (tmp_path / "sessions.jsonl").read_text().splitlines()]
    rows[0].update(open_at=open_at, close_at=close_at)
    _replace_jsonl(manifest, "sessions", rows)
    if accepted:
        session = load_dataset(manifest).sessions[0]
        assert session.day == date(2024, 1, 2)
        assert session.open_at == datetime.fromisoformat("2024-01-02T14:30:00+00:00")
        assert session.close_at == datetime.fromisoformat("2024-01-02T21:00:00+00:00")
    else:
        with pytest.raises(BacktestValidationError, match="label|timestamp"):
            load_dataset(manifest)


@pytest.mark.parametrize(
    ("day", "open_at", "close_at", "accepted"),
    [
        ("2024-03-10", "2024-03-10T05:00:00Z", "2024-03-11T03:59:59Z", True),
        ("2024-03-10", "2024-03-10T04:59:59Z", "2024-03-10T21:00:00Z", False),
        ("2024-11-03", "2024-11-03T04:00:00Z", "2024-11-04T04:59:59Z", True),
        ("2024-11-03", "2024-11-03T14:30:00Z", "2024-11-04T05:00:00Z", False),
    ],
)
def test_supplied_session_day_bounds_follow_nyse_dst(
    tmp_path: Path, day: str, open_at: str, close_at: str, accepted: bool
) -> None:
    # Sessions are declarations, not inferred exchange hours or weekdays.
    from sibyl.research.r_backtest.data import _load_sessions

    path = tmp_path / "sessions.jsonl"
    _write_jsonl(path, [{"date": day, "open_at": open_at, "close_at": close_at}])
    descriptor = dict(
        path=path.name,
        sha256=_sha256(path),
        source="supplied DST day",
        coverage_start=day,
        coverage_end=day,
    )
    if accepted:
        sessions, *_ = _load_sessions(tmp_path, descriptor)
        assert sessions[0].day.isoformat() == day
        assert sessions[0].open_at == datetime.fromisoformat(open_at)
        assert sessions[0].close_at == datetime.fromisoformat(close_at)
    else:
        with pytest.raises(BacktestValidationError, match="label"):
            _load_sessions(tmp_path, descriptor)


def test_incomplete_or_invalid_provenance_fails(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    data = json.loads(manifest.read_text())
    data["membership"]["source"] = ""
    manifest.write_text(json.dumps(data))

    with pytest.raises(BacktestValidationError, match="source"):
        load_dataset(manifest)


def test_action_and_calendar_coverage_intersection_is_dataset_coverage(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    data = json.loads(manifest.read_text())
    data["corporate_actions"]["complete_from"] = "2024-01-02"
    data["corporate_actions"]["complete_through"] = "2024-01-04"
    manifest.write_text(json.dumps(data))

    dataset = load_dataset(manifest)

    assert (dataset.coverage_start, dataset.coverage_end) == (
        date(2024, 1, 2),
        date(2024, 1, 4),
    )


def test_manifest_and_rows_require_exact_schema(tmp_path: Path) -> None:
    manifest = make_dataset(tmp_path)
    data = json.loads(manifest.read_text())
    data["unexpected"] = True
    manifest.write_text(json.dumps(data))

    with pytest.raises(BacktestValidationError, match="schema"):
        load_dataset(manifest)
