"""tests/unit/trading/basis/test_coinbase_series.py

Fixture-only tests — no network calls.  Verifies:
- parse_products keeps exactly the BIP/EIP -CDE products
- raw_json is byte-identical to json.dumps(product, sort_keys=True)
- missing/empty price → None (not 0.0)
- append_rows is strictly additive (two calls → two sets of rows in order)
- a second UTC date writes a second file
- poll script main() with injected http_get: happy path writes + prints summary;
  raising http_get → exit 0 + skip message + no file written
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "coinbase_products.json"


@pytest.fixture()
def fixture_payload() -> dict:
    return json.loads(_FIXTURE_PATH.read_text())


# ---------------------------------------------------------------------------
# parse_products
# ---------------------------------------------------------------------------


def test_parse_keeps_only_bip_eip_cde(fixture_payload):
    from sibyl.trading.basis.coinbase_series import parse_products

    now = datetime(2026, 7, 4, 12, 0, 0, tzinfo=UTC)
    rows = parse_products(fixture_payload, now=now)

    product_ids = [r.product_id for r in rows]
    # BIP and EIP CDE perp products MUST be included
    assert "BIP-20DEC30-CDE" in product_ids
    assert "EIP-20DEC30-CDE" in product_ids
    # BIT-31JUL26-CDE excluded (prefix is BIT, not BIP/EIP)
    assert "BIT-31JUL26-CDE" not in product_ids
    # BIT-25SEP26 excluded (no -CDE suffix)
    assert "BIT-25SEP26" not in product_ids
    # Exactly 2 rows
    assert len(rows) == 2


def test_parse_rows_sorted_by_product_id(fixture_payload):
    from sibyl.trading.basis.coinbase_series import parse_products

    now = datetime(2026, 7, 4, 12, 0, 0, tzinfo=UTC)
    rows = parse_products(fixture_payload, now=now)
    ids = [r.product_id for r in rows]
    assert ids == sorted(ids)


def test_parse_raw_json_byte_identical(fixture_payload):
    """raw_json must be json.dumps(product_obj, sort_keys=True) — byte-stable."""
    from sibyl.trading.basis.coinbase_series import parse_products

    now = datetime(2026, 7, 4, 12, 0, 0, tzinfo=UTC)
    rows = parse_products(fixture_payload, now=now)

    by_id = {r.product_id: r for r in rows}
    products_by_id = {p["product_id"]: p for p in fixture_payload["products"]}

    for product_id, row in by_id.items():
        expected = json.dumps(products_by_id[product_id], sort_keys=True)
        assert row.raw_json == expected, (
            f"{product_id}: raw_json mismatch — "
            f"got {row.raw_json[:80]!r}, expected {expected[:80]!r}"
        )


def test_parse_raw_json_contains_literal_substring(fixture_payload):
    """raw_json must contain the hardcoded product_id substring."""
    from sibyl.trading.basis.coinbase_series import parse_products

    now = datetime(2026, 7, 4, 12, 0, 0, tzinfo=UTC)
    rows = parse_products(fixture_payload, now=now)

    bip = next(r for r in rows if r.product_id == "BIP-20DEC30-CDE")
    assert '"product_id": "BIP-20DEC30-CDE"' in bip.raw_json


def test_parse_missing_price_is_none(fixture_payload):
    """EIP-20DEC30-CDE has empty price string → price must be None, not 0.0."""
    from sibyl.trading.basis.coinbase_series import parse_products

    now = datetime(2026, 7, 4, 12, 0, 0, tzinfo=UTC)
    rows = parse_products(fixture_payload, now=now)

    eip = next(r for r in rows if r.product_id == "EIP-20DEC30-CDE")
    assert eip.price is None, f"Expected None, got {eip.price!r}"


def test_parse_present_price_is_float(fixture_payload):
    from sibyl.trading.basis.coinbase_series import parse_products

    now = datetime(2026, 7, 4, 12, 0, 0, tzinfo=UTC)
    rows = parse_products(fixture_payload, now=now)

    bip = next(r for r in rows if r.product_id == "BIP-20DEC30-CDE")
    assert isinstance(bip.price, float)
    assert bip.price == pytest.approx(62635.0)


def test_parse_ts_is_utc(fixture_payload):
    from sibyl.trading.basis.coinbase_series import parse_products

    now = datetime(2026, 7, 4, 12, 0, 0, tzinfo=UTC)
    rows = parse_products(fixture_payload, now=now)
    for row in rows:
        assert row.ts.tzinfo is not None
        assert row.ts == now


def test_parse_schema_version_is_one(fixture_payload):
    from sibyl.trading.basis.coinbase_series import parse_products

    now = datetime(2026, 7, 4, 12, 0, 0, tzinfo=UTC)
    rows = parse_products(fixture_payload, now=now)
    for row in rows:
        assert row.schema_version == 1


def test_parse_future_product_details_populated(fixture_payload):
    """future_product_details is populated from product.get('future_product_details')."""
    from sibyl.trading.basis.coinbase_series import parse_products

    now = datetime(2026, 7, 4, 12, 0, 0, tzinfo=UTC)
    rows = parse_products(fixture_payload, now=now)

    bip = next(r for r in rows if r.product_id == "BIP-20DEC30-CDE")
    assert bip.future_product_details is not None
    assert isinstance(bip.future_product_details, dict)
    assert "funding_rate" in bip.future_product_details
    assert "funding_time" in bip.future_product_details
    assert "open_interest" in bip.future_product_details
    assert bip.future_product_details["funding_rate"] == "0.000011"
    assert bip.future_product_details["funding_time"] == "2026-07-04T14:00:00Z"
    assert bip.future_product_details["open_interest"] == "196452"


# ---------------------------------------------------------------------------
# append_rows
# ---------------------------------------------------------------------------


def test_append_is_additive(tmp_path, fixture_payload):
    """Two append calls → file contains rows1 + rows2 in order."""
    from sibyl.trading.basis.coinbase_series import append_rows, parse_products

    now1 = datetime(2026, 7, 4, 10, 0, 0, tzinfo=UTC)
    now2 = datetime(2026, 7, 4, 11, 0, 0, tzinfo=UTC)
    rows1 = parse_products(fixture_payload, now=now1)
    rows2 = parse_products(fixture_payload, now=now2)

    out_path1 = append_rows(rows1, tmp_path)
    out_path2 = append_rows(rows2, tmp_path)

    assert out_path1 == out_path2  # same UTC date → same file

    lines = out_path1.read_text().strip().splitlines()
    assert len(lines) == len(rows1) + len(rows2)

    # First N lines are rows1 product_ids, next N are rows2
    ids_in_file = [json.loads(ln)["product_id"] for ln in lines]
    expected = [r.product_id for r in rows1] + [r.product_id for r in rows2]
    assert ids_in_file == expected


def test_append_second_date_writes_second_file(tmp_path, fixture_payload):
    from sibyl.trading.basis.coinbase_series import append_rows, parse_products

    now_d1 = datetime(2026, 7, 4, 10, 0, 0, tzinfo=UTC)
    now_d2 = datetime(2026, 7, 5, 10, 0, 0, tzinfo=UTC)
    rows_d1 = parse_products(fixture_payload, now=now_d1)
    rows_d2 = parse_products(fixture_payload, now=now_d2)

    path1 = append_rows(rows_d1, tmp_path)
    path2 = append_rows(rows_d2, tmp_path)

    assert path1 != path2
    assert path1.name == "2026-07-04.jsonl"
    assert path2.name == "2026-07-05.jsonl"


def test_append_never_truncates_existing(tmp_path, fixture_payload):
    """Pre-existing content must survive a second append."""
    from sibyl.trading.basis.coinbase_series import append_rows, parse_products

    now = datetime(2026, 7, 4, 10, 0, 0, tzinfo=UTC)
    rows = parse_products(fixture_payload, now=now)

    # Prime the file with sentinel data
    sentinel = tmp_path / "2026-07-04.jsonl"
    sentinel.write_text('{"sentinel": true}\n')

    append_rows(rows, tmp_path)

    lines = sentinel.read_text().splitlines()
    assert lines[0] == '{"sentinel": true}'  # not overwritten
    assert len(lines) == 1 + len(rows)


def test_append_mixed_date_raises_valueerror(tmp_path, fixture_payload):
    """append_rows must reject rows spanning multiple UTC dates."""
    from sibyl.trading.basis.coinbase_series import append_rows, parse_products

    now_d1 = datetime(2026, 7, 4, 10, 0, 0, tzinfo=UTC)
    now_d2 = datetime(2026, 7, 5, 10, 0, 0, tzinfo=UTC)
    rows_d1 = parse_products(fixture_payload, now=now_d1)
    rows_d2 = parse_products(fixture_payload, now=now_d2)

    # Mix rows from two dates
    mixed = rows_d1 + rows_d2
    with pytest.raises(ValueError, match="same UTC date"):
        append_rows(mixed, tmp_path)


# ---------------------------------------------------------------------------
# poll script
# ---------------------------------------------------------------------------


def _load_poll_script(monkeypatch):
    """Load run_coinbase_funding_poll.py as a module (exec'd, not imported)."""
    import importlib.util

    script_path = Path(__file__).parents[4] / "scripts" / "run_coinbase_funding_poll.py"
    spec = importlib.util.spec_from_file_location("run_coinbase_funding_poll", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_poll_happy_path_writes_file(tmp_path, fixture_payload, monkeypatch):
    """main() with injected http_get: rows written + summary printed."""
    import io

    import sibyl.trading.basis.coinbase_series as cs

    # Replace fetch_products entirely — no recursion risk
    async def fake_fetch(http_get=None):
        return fixture_payload

    monkeypatch.setattr(cs, "fetch_products", fake_fetch)

    mod = _load_poll_script(monkeypatch)

    captured = io.StringIO()
    monkeypatch.setattr("sys.stdout", captured)

    import asyncio

    asyncio.run(mod.main(out_dir=tmp_path))

    output = captured.getvalue()
    assert '"rows"' in output

    jsonl_files = list(tmp_path.glob("*.jsonl"))
    assert jsonl_files, "No .jsonl file written by main()"


def test_poll_fetch_failure_exits_zero_no_file(tmp_path, fixture_payload, monkeypatch):
    """Raising http_get → exit 0 + skip message + no file written."""
    import io

    import sibyl.trading.basis.coinbase_series as cs

    async def exploding_fetch(http_get=None):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(cs, "fetch_products", exploding_fetch)

    mod = _load_poll_script(monkeypatch)

    captured = io.StringIO()
    monkeypatch.setattr("sys.stdout", captured)

    import asyncio

    # Must not raise; must exit 0 (no SystemExit with non-zero)
    asyncio.run(mod.main(out_dir=tmp_path))

    output = captured.getvalue()
    assert "skip" in output.lower() or "SKIP" in output

    jsonl_files = list(tmp_path.glob("*.jsonl"))
    assert not jsonl_files, "File must NOT be written on fetch failure"


def test_poll_parse_failure_exits_zero_no_file(tmp_path, fixture_payload, monkeypatch):
    """parse_products raising → exit 0 + SKIP message + no file written."""
    import io

    import sibyl.trading.basis.coinbase_series as cs

    # Fetch succeeds, but parse raises
    async def successful_fetch(http_get=None):
        return fixture_payload

    def exploding_parse(payload, *, now):
        raise ValueError("invalid product structure")

    monkeypatch.setattr(cs, "fetch_products", successful_fetch)
    monkeypatch.setattr(cs, "parse_products", exploding_parse)

    mod = _load_poll_script(monkeypatch)

    captured = io.StringIO()
    monkeypatch.setattr("sys.stdout", captured)

    import asyncio

    # Must not raise; must exit 0
    asyncio.run(mod.main(out_dir=tmp_path))

    output = captured.getvalue()
    assert "SKIP" in output or "skip" in output.lower()

    jsonl_files = list(tmp_path.glob("*.jsonl"))
    assert not jsonl_files, "File must NOT be written on parse failure"
