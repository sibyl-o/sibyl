"""Validated local dataset boundary for strict R strategy backtests.

The loader verifies every referenced file before parsing the verified bytes. It
does not fetch data, infer sessions or membership, or fill missing observations.
Source strings are retained as declarations of provenance, not vendor proof.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Never

import pyarrow as pa
import pyarrow.parquet as pq


class BacktestValidationError(ValueError):
    """Raised when strict backtest input cannot be established as valid."""


@dataclass(frozen=True)
class MarketSession:
    day: date
    open_at: datetime
    close_at: datetime


@dataclass(frozen=True)
class PriceBar:
    open_cents: Decimal | None
    high_cents: Decimal | None
    low_cents: Decimal | None
    close_cents: Decimal | None
    volume: Decimal | None


@dataclass(frozen=True)
class Membership:
    security_id: str
    ticker: str
    effective_from: date
    effective_to: date | None
    known_from: date
    effective_to_known_from: date | None = None


@dataclass(frozen=True)
class CorporateAction:
    security_id: str
    day: date
    kind: str
    known_from: date
    ratio: Decimal | None = None
    amount_cents: Decimal | None = None
    payment_date: date | None = None


@dataclass(frozen=True)
class StrictDataset:
    universe_id: str
    sessions: tuple[MarketSession, ...]
    prices: dict[str, dict[date, PriceBar]]
    membership: tuple[Membership, ...]
    actions: tuple[CorporateAction, ...]
    manifest_hash: str
    coverage_start: date
    coverage_end: date
    provenance: dict[str, object]

    def members_on(
        self, day: date, *, known_on: date | None = None
    ) -> frozenset[str]:
        """Return security IDs active on *day* and knowable on *known_on*."""
        if not isinstance(day, date) or isinstance(day, datetime):
            raise BacktestValidationError("membership day must be a date")
        if day < self.coverage_start or day > self.coverage_end:
            raise BacktestValidationError(
                f"membership day {day.isoformat()} is outside dataset coverage"
            )
        decision_day = day if known_on is None else known_on
        if not isinstance(decision_day, date) or isinstance(decision_day, datetime):
            raise BacktestValidationError("known_on must be a date")
        if (
            decision_day < self.coverage_start
            or decision_day > self.coverage_end
        ):
            raise BacktestValidationError(
                f"known_on {decision_day.isoformat()} is outside dataset coverage"
            )
        session_days = frozenset(session.day for session in self.sessions)
        if day not in session_days:
            raise BacktestValidationError(
                f"membership day {day.isoformat()} is not a supplied session"
            )
        if decision_day not in session_days:
            raise BacktestValidationError(
                f"known_on {decision_day.isoformat()} is not a supplied "
                "decision-session label"
            )
        visible = [
            row
            for row in self.membership
            if row.effective_from <= day
            and row.known_from <= decision_day
            and not (
                row.effective_to is not None
                and day >= row.effective_to
                and row.effective_to_known_from is not None
                and row.effective_to_known_from <= decision_day
            )
        ]
        security_rows: dict[str, Membership] = {}
        ticker_ids: dict[str, str] = {}
        for row in visible:
            if row.security_id in security_rows:
                raise BacktestValidationError(
                    f"multiple visible membership rows for security "
                    f"{row.security_id!r}"
                )
            security_rows[row.security_id] = row
            prior_security_id = ticker_ids.get(row.ticker)
            if (
                prior_security_id is not None
                and prior_security_id != row.security_id
            ):
                raise BacktestValidationError(
                    f"as-known ticker collision for {row.ticker!r}: "
                    f"{prior_security_id!r} and {row.security_id!r}"
                )
            ticker_ids[row.ticker] = row.security_id
        return frozenset(security_rows)


_MANIFEST_FIELDS = frozenset(
    {
        "schema_version",
        "universe_id",
        "provider",
        "price_basis",
        "generated_at",
        "sessions",
        "membership",
        "corporate_actions",
        "prices",
    }
)
_SESSION_DESCRIPTOR_FIELDS = frozenset(
    {"path", "sha256", "source", "coverage_start", "coverage_end"}
)
_MEMBERSHIP_DESCRIPTOR_FIELDS = frozenset({"path", "sha256", "source"})
_ACTION_DESCRIPTOR_FIELDS = frozenset(
    {"path", "sha256", "source", "complete_from", "complete_through"}
)
_PRICE_DESCRIPTOR_FIELDS = frozenset({"path", "sha256"})
_SESSION_FIELDS = frozenset({"date", "open_at", "close_at"})
_MEMBERSHIP_FIELDS = frozenset(
    {
        "security_id",
        "ticker",
        "effective_from",
        "effective_to",
        "known_from",
        "effective_to_known_from",
    }
)
_ACTION_BASE_FIELDS = frozenset({"security_id", "date", "kind", "known_from"})
_PRICE_FIELDS = ("date", "open", "high", "low", "close", "volume")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


def _fail(message: str) -> Never:
    raise BacktestValidationError(message)


def _object_without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _invalid_json_constant(value: str) -> Never:
    _fail(f"non-finite JSON numeric {value!r}")


def _parse_json(raw: bytes, *, label: str) -> Any:
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_object_without_duplicate_keys,
            parse_constant=_invalid_json_constant,
        )
    except BacktestValidationError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BacktestValidationError(f"invalid JSON in {label}: {exc}") from exc


def _require_mapping(value: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{label} must be a JSON object")
    return value


def _exact_fields(
    value: Mapping[str, Any], expected: frozenset[str], *, label: str
) -> None:
    actual = frozenset(value)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        _fail(f"{label} schema mismatch: missing={missing}, extra={extra}")


def _nonempty_string(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"{label} must be a nonempty string")
    return value


def _iso_date(value: Any, *, label: str) -> date:
    if not isinstance(value, str):
        _fail(f"{label} must be an ISO date string")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise BacktestValidationError(f"{label} must be an ISO date") from exc
    if parsed.isoformat() != value:
        _fail(f"{label} must use canonical ISO date form")
    return parsed


def _aware_datetime(value: Any, *, label: str) -> datetime:
    if not isinstance(value, str):
        _fail(f"{label} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise BacktestValidationError(f"{label} must be an ISO timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        _fail(f"{label} must be timezone-aware")
    return parsed


def _decimal(value: Any, *, label: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        _fail(f"{label} must be numeric")
    if isinstance(value, float) and not math.isfinite(value):
        _fail(f"{label} must be finite")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise BacktestValidationError(f"{label} must be numeric") from exc
    if not result.is_finite():
        _fail(f"{label} must be finite")
    return result


def _dollars_to_cents(value: Decimal) -> Decimal:
    """Shift a finite Decimal exactly, without consulting ambient context."""
    decimal_tuple = value.as_tuple()
    exponent = decimal_tuple.exponent
    if not isinstance(exponent, int):
        _fail("dollar price must be finite")
    return Decimal(
        (decimal_tuple.sign, decimal_tuple.digits, exponent + 2)
    )


def _read_local_file(base: Path, path_value: Any, *, label: str) -> bytes:
    relative = Path(_nonempty_string(path_value, label=f"{label}.path"))
    if relative.is_absolute():
        _fail(f"{label}.path must be relative to the manifest")
    resolved = (base / relative).resolve()
    try:
        resolved.relative_to(base)
    except ValueError:
        _fail(f"{label}.path escapes the manifest directory")
    try:
        return resolved.read_bytes()
    except OSError as exc:
        raise BacktestValidationError(f"cannot read {label}: {exc}") from exc


def _verified_bytes(
    base: Path, descriptor: Mapping[str, Any], *, label: str
) -> bytes:
    expected_hash = descriptor.get("sha256")
    if (
        not isinstance(expected_hash, str)
        or _SHA256_RE.fullmatch(expected_hash) is None
    ):
        _fail(f"{label}.sha256 must be a lowercase SHA256 digest")
    raw = _read_local_file(base, descriptor.get("path"), label=label)
    actual_hash = hashlib.sha256(raw).hexdigest()
    if actual_hash != expected_hash:
        _fail(f"{label} hash mismatch: expected {expected_hash}, got {actual_hash}")
    return raw


def _jsonl_rows(raw: bytes, *, label: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            _fail(f"{label}:{line_number} is an empty JSONL row")
        row = _require_mapping(
            _parse_json(line, label=f"{label}:{line_number}"),
            label=f"{label}:{line_number}",
        )
        rows.append(row)
    return rows


def _load_sessions(
    base: Path, descriptor_value: Any
) -> tuple[tuple[MarketSession, ...], date, date, str]:
    descriptor = _require_mapping(descriptor_value, label="sessions descriptor")
    _exact_fields(
        descriptor, _SESSION_DESCRIPTOR_FIELDS, label="sessions descriptor"
    )
    source = _nonempty_string(descriptor["source"], label="sessions.source")
    coverage_start = _iso_date(
        descriptor["coverage_start"], label="sessions.coverage_start"
    )
    coverage_end = _iso_date(
        descriptor["coverage_end"], label="sessions.coverage_end"
    )
    if coverage_start > coverage_end:
        _fail("sessions coverage_start is after coverage_end")
    rows = _jsonl_rows(
        _verified_bytes(base, descriptor, label="sessions"), label="sessions"
    )
    if not rows:
        _fail("sessions must contain at least one row")
    sessions: list[MarketSession] = []
    previous: MarketSession | None = None
    for index, row in enumerate(rows, start=1):
        _exact_fields(row, _SESSION_FIELDS, label=f"sessions row {index}")
        day = _iso_date(row["date"], label=f"sessions row {index}.date")
        open_at = _aware_datetime(
            row["open_at"], label=f"sessions row {index}.open_at"
        )
        close_at = _aware_datetime(
            row["close_at"], label=f"sessions row {index}.close_at"
        )
        if open_at.date() != day or close_at.date() != day:
            _fail(
                f"sessions row {index} timestamp does not match its calendar label"
            )
        if open_at >= close_at:
            _fail(f"sessions row {index} open must precede close")
        if day < coverage_start or day > coverage_end:
            _fail(f"sessions row {index} is outside declared coverage")
        current = MarketSession(day, open_at, close_at)
        if previous is not None:
            if current.day <= previous.day:
                _fail("sessions must be strictly ordered and unique")
            if current.open_at < previous.close_at:
                _fail("sessions must not overlap")
        sessions.append(current)
        previous = current
    return tuple(sessions), coverage_start, coverage_end, source


def _load_membership(
    base: Path,
    descriptor_value: Any,
    *,
    security_ids: frozenset[str],
    session_days: frozenset[date],
    session_start: date,
    session_end: date,
) -> tuple[tuple[Membership, ...], str]:
    descriptor = _require_mapping(descriptor_value, label="membership descriptor")
    _exact_fields(
        descriptor, _MEMBERSHIP_DESCRIPTOR_FIELDS, label="membership descriptor"
    )
    source = _nonempty_string(descriptor["source"], label="membership.source")
    rows = _jsonl_rows(
        _verified_bytes(base, descriptor, label="membership"), label="membership"
    )
    if not rows:
        _fail("membership must contain at least one row")
    memberships: list[Membership] = []
    for index, row in enumerate(rows, start=1):
        _exact_fields(row, _MEMBERSHIP_FIELDS, label=f"membership row {index}")
        security_id = _nonempty_string(
            row["security_id"], label=f"membership row {index}.security_id"
        )
        if security_id not in security_ids:
            _fail(
                f"membership row {index} has unknown security_id {security_id!r}"
            )
        ticker = _nonempty_string(
            row["ticker"], label=f"membership row {index}.ticker"
        )
        effective_from = _iso_date(
            row["effective_from"],
            label=f"membership row {index}.effective_from",
        )
        effective_to_value = row["effective_to"]
        effective_to = (
            None
            if effective_to_value is None
            else _iso_date(
                effective_to_value,
                label=f"membership row {index}.effective_to",
            )
        )
        if effective_to is not None and effective_to <= effective_from:
            _fail(f"membership row {index} has an empty or reversed interval")
        known_from = _iso_date(
            row["known_from"], label=f"membership row {index}.known_from"
        )
        effective_to_known_value = row["effective_to_known_from"]
        if effective_to is None:
            if effective_to_known_value is not None:
                _fail(
                    f"membership row {index} effective_to_known_from must be "
                    "null when effective_to is null"
                )
            effective_to_known_from = None
        else:
            if effective_to_known_value is None:
                _fail(
                    f"membership row {index} effective_to_known_from is "
                    "required when effective_to is present"
                )
            effective_to_known_from = _iso_date(
                effective_to_known_value,
                label=(
                    f"membership row {index}.effective_to_known_from"
                ),
            )
        _validate_membership_knowledge_date(
            known_from,
            label=f"membership row {index}.known_from",
            session_days=session_days,
            session_start=session_start,
            session_end=session_end,
        )
        if effective_to_known_from is not None:
            _validate_membership_knowledge_date(
                effective_to_known_from,
                label=f"membership row {index}.effective_to_known_from",
                session_days=session_days,
                session_start=session_start,
                session_end=session_end,
            )
        memberships.append(
            Membership(
                security_id,
                ticker,
                effective_from,
                effective_to,
                known_from,
                effective_to_known_from,
            )
        )
    _validate_membership_overlaps(memberships)
    return tuple(memberships), source


def _validate_membership_knowledge_date(
    value: date,
    *,
    label: str,
    session_days: frozenset[date],
    session_start: date,
    session_end: date,
) -> None:
    if value < session_start:
        return
    if value > session_end:
        _fail(f"{label} is after supplied calendar coverage")
    if value not in session_days:
        _fail(f"{label} is not a supplied decision-session label")


def _intervals_overlap(left: Membership, right: Membership) -> bool:
    return (
        left.effective_to is None or right.effective_from < left.effective_to
    ) and (right.effective_to is None or left.effective_from < right.effective_to)


def _validate_membership_overlaps(rows: list[Membership]) -> None:
    for index, left in enumerate(rows):
        for right in rows[index + 1 :]:
            if not _intervals_overlap(left, right):
                continue
            if left.security_id == right.security_id:
                _fail(
                    f"overlapping membership intervals for security {left.security_id!r}"
                )
            if left.ticker == right.ticker:
                _fail(
                    f"overlapping ticker reuse {left.ticker!r} by different securities"
                )


def _load_actions(
    base: Path,
    descriptor_value: Any,
    *,
    security_ids: frozenset[str],
    session_days: frozenset[date],
) -> tuple[tuple[CorporateAction, ...], date, date, str]:
    descriptor = _require_mapping(
        descriptor_value, label="corporate_actions descriptor"
    )
    _exact_fields(
        descriptor,
        _ACTION_DESCRIPTOR_FIELDS,
        label="corporate_actions descriptor",
    )
    source = _nonempty_string(
        descriptor["source"], label="corporate_actions.source"
    )
    complete_from = _iso_date(
        descriptor["complete_from"], label="corporate_actions.complete_from"
    )
    complete_through = _iso_date(
        descriptor["complete_through"],
        label="corporate_actions.complete_through",
    )
    if complete_from > complete_through:
        _fail("corporate action complete_from is after complete_through")
    rows = _jsonl_rows(
        _verified_bytes(base, descriptor, label="corporate_actions"),
        label="corporate_actions",
    )
    actions: list[CorporateAction] = []
    event_keys: set[tuple[str, date]] = set()
    for index, row in enumerate(rows, start=1):
        kind = row.get("kind")
        if not isinstance(kind, str):
            _fail(f"corporate action row {index} kind must be a string")
        expected_fields = (
            _ACTION_BASE_FIELDS | {"ratio"}
            if kind == "split"
            else _ACTION_BASE_FIELDS | {"amount_cents", "payment_date"}
            if kind in {"dividend", "terminal"}
            else _ACTION_BASE_FIELDS
        )
        _exact_fields(
            row,
            frozenset(expected_fields),
            label=f"corporate action row {index}",
        )
        if kind not in {"split", "dividend", "terminal"}:
            _fail(
                f"corporate action row {index} has unsupported kind {kind!r}"
            )
        security_id = _nonempty_string(
            row["security_id"],
            label=f"corporate action row {index}.security_id",
        )
        if security_id not in security_ids:
            _fail(
                f"corporate action row {index} has unknown security_id {security_id!r}"
            )
        day = _iso_date(
            row["date"], label=f"corporate action row {index}.date"
        )
        if day not in session_days:
            _fail(
                f"corporate action row {index} event date is absent from "
                "the session calendar"
            )
        event_key = (security_id, day)
        if event_key in event_keys:
            _fail(
                f"ambiguous same-day corporate actions for {security_id!r} on {day}"
            )
        event_keys.add(event_key)
        known_from = _iso_date(
            row["known_from"],
            label=f"corporate action row {index}.known_from",
        )
        if kind == "split":
            ratio = _decimal(
                row["ratio"], label=f"corporate action row {index}.ratio"
            )
            if ratio <= 0:
                _fail(f"corporate action row {index} ratio must be positive")
            actions.append(
                CorporateAction(
                    security_id, day, kind, known_from, ratio=ratio
                )
            )
            continue
        amount = _decimal(
            row["amount_cents"],
            label=f"corporate action row {index}.amount_cents",
        )
        if amount < 0:
            _fail(
                f"corporate action row {index} amount_cents must be nonnegative"
            )
        payment_date = _iso_date(
            row["payment_date"],
            label=f"corporate action row {index}.payment_date",
        )
        if payment_date < day:
            _fail(
                f"corporate action row {index} payment date precedes entitlement"
            )
        actions.append(
            CorporateAction(
                security_id,
                day,
                kind,
                known_from,
                amount_cents=amount,
                payment_date=payment_date,
            )
        )
    return tuple(actions), complete_from, complete_through, source


def _load_prices(
    base: Path,
    descriptor_values: Any,
    *,
    session_days: frozenset[date],
) -> dict[str, dict[date, PriceBar]]:
    descriptors = _require_mapping(descriptor_values, label="prices")
    if not descriptors:
        _fail("prices must declare at least one security")
    prices: dict[str, dict[date, PriceBar]] = {}
    for security_id, descriptor_value in descriptors.items():
        _nonempty_string(security_id, label="prices security_id")
        descriptor = _require_mapping(
            descriptor_value, label=f"prices[{security_id!r}] descriptor"
        )
        _exact_fields(
            descriptor,
            _PRICE_DESCRIPTOR_FIELDS,
            label=f"prices[{security_id!r}] descriptor",
        )
        raw = _verified_bytes(
            base, descriptor, label=f"prices[{security_id!r}]"
        )
        prices[security_id] = _parse_price_table(
            raw, security_id=security_id, session_days=session_days
        )
    return prices


def _parse_price_table(
    raw: bytes, *, security_id: str, session_days: frozenset[date]
) -> dict[date, PriceBar]:
    try:
        table = pq.read_table(pa.BufferReader(raw))
    except (pa.ArrowException, OSError) as exc:
        raise BacktestValidationError(
            f"invalid parquet for security {security_id!r}: {exc}"
        ) from exc
    if tuple(table.column_names) != _PRICE_FIELDS:
        _fail(
            f"price parquet schema mismatch for {security_id!r}: "
            f"expected {_PRICE_FIELDS}, got {tuple(table.column_names)}"
        )
    date_type = table.schema.field("date").type
    if not (pa.types.is_date32(date_type) or pa.types.is_date64(date_type)):
        _fail(
            f"price date for {security_id!r} must be a date label, not a timestamp"
        )
    for field_name in _PRICE_FIELDS[1:]:
        field_type = table.schema.field(field_name).type
        if not (
            pa.types.is_integer(field_type)
            or pa.types.is_floating(field_type)
            or pa.types.is_decimal(field_type)
        ):
            _fail(f"price parquet field {field_name!r} must be numeric")
    result: dict[date, PriceBar] = {}
    for index, row in enumerate(table.to_pylist(), start=1):
        day_value = row["date"]
        if not isinstance(day_value, date) or isinstance(day_value, datetime):
            _fail(
                f"price row {index} for {security_id!r} has invalid date label"
            )
        day = day_value
        if day in result:
            _fail(f"duplicate price row for {security_id!r} on {day}")
        if day not in session_days:
            _fail(
                f"price row for {security_id!r} on {day} is absent from "
                "session calendar"
            )
        values = {
            field: (
                None
                if row[field] is None
                else _decimal(
                    row[field],
                    label=f"price {security_id}.{field} on {day}",
                )
            )
            for field in _PRICE_FIELDS[1:]
        }
        for field in ("open", "high", "low", "close"):
            value = values[field]
            if value is not None and value <= 0:
                _fail(f"price {security_id}.{field} on {day} must be positive")
        volume = values["volume"]
        if volume is not None and volume < 0:
            _fail(f"price {security_id}.volume on {day} must be nonnegative")
        open_price = values["open"]
        high = values["high"]
        low = values["low"]
        close = values["close"]
        if high is not None and low is not None and high < low:
            _fail(f"OHLC inconsistency for {security_id!r} on {day}")
        for observed in (open_price, close):
            if observed is not None and high is not None and observed > high:
                _fail(f"OHLC inconsistency for {security_id!r} on {day}")
            if observed is not None and low is not None and observed < low:
                _fail(f"OHLC inconsistency for {security_id!r} on {day}")
        result[day] = PriceBar(
            None if open_price is None else _dollars_to_cents(open_price),
            None if high is None else _dollars_to_cents(high),
            None if low is None else _dollars_to_cents(low),
            None if close is None else _dollars_to_cents(close),
            volume,
        )
    return result


def load_dataset(manifest_path: str | Path) -> StrictDataset:
    """Load and validate a content-addressed, point-in-time local dataset."""
    path = Path(manifest_path).resolve()
    try:
        manifest_raw = path.read_bytes()
    except OSError as exc:
        raise BacktestValidationError(
            f"cannot read dataset manifest: {exc}"
        ) from exc
    manifest = _require_mapping(
        _parse_json(manifest_raw, label="dataset manifest"),
        label="dataset manifest",
    )
    _exact_fields(manifest, _MANIFEST_FIELDS, label="dataset manifest")
    if (
        manifest["schema_version"] != 1
        or isinstance(manifest["schema_version"], bool)
    ):
        _fail("dataset manifest schema_version must be 1")
    universe_id = _nonempty_string(
        manifest["universe_id"], label="universe_id"
    )
    provider = _nonempty_string(manifest["provider"], label="provider")
    if manifest["price_basis"] != "raw":
        _fail("dataset manifest price_basis must be 'raw'")
    _aware_datetime(manifest["generated_at"], label="generated_at")

    base = path.parent.resolve()
    sessions, session_start, session_end, sessions_source = _load_sessions(
        base, manifest["sessions"]
    )
    session_days = frozenset(session.day for session in sessions)
    prices = _load_prices(
        base, manifest["prices"], session_days=session_days
    )
    security_ids = frozenset(prices)
    membership, membership_source = _load_membership(
        base,
        manifest["membership"],
        security_ids=security_ids,
        session_days=session_days,
        session_start=session_start,
        session_end=session_end,
    )
    actions, action_start, action_end, actions_source = _load_actions(
        base,
        manifest["corporate_actions"],
        security_ids=security_ids,
        session_days=session_days,
    )
    coverage_start = max(session_start, action_start)
    coverage_end = min(session_end, action_end)
    if coverage_start > coverage_end:
        _fail("session and corporate-action coverage do not overlap")
    return StrictDataset(
        universe_id=universe_id,
        sessions=sessions,
        prices=prices,
        membership=membership,
        actions=actions,
        manifest_hash=hashlib.sha256(manifest_raw).hexdigest(),
        coverage_start=coverage_start,
        coverage_end=coverage_end,
        provenance={
            "schema_version": 1,
            "provider": provider,
            "price_basis": "raw",
            "generated_at": manifest["generated_at"],
            "sessions_source": sessions_source,
            "membership_source": membership_source,
            "corporate_actions_source": actions_source,
        },
    )
