"""A weather charge records the quote and verdict sources its packet was built from (tau
2026-10-23, PR B2), so the look reads its rows from the SAME kind of source.

The packet data card declares them: a v4 packet carries ``wx_quotes_source`` (the replayed
order book: kind ``v4_book_replay``, its extract file and sha256, cadence, max ttc, the
venue clock snapshot's sha256) and ``wx_verdicts_source`` (the verdict export it ran); a
ledger-export packet carries neither. Freeze copies the build parameters onto the charge:
``reason_detail.wx_quotes_source`` / ``wx_verdicts_source``. The extract sha256 is
provenance only (a look reads NEW data); the look checks the kind and the parameters. A
malformed declaration refuses before any ledger read; other domains record nothing.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from sibyl.research import hunt
from sibyl.research.hunt import SpecRefused
from unit.research.test_hunt import (
    CARD,
    REG,
    _Db,
    _freeze,
    _nfl_db,
    _nfl_spec,
    _set_clock,
    no_sd_guard,
)

SHA = "a" * 64
V4 = {
    "kind": "v4_book_replay", "extract_file": "wx20_tops.csv.gz", "extract_sha256": SHA,
    "clock_source": "domains/weather/venue_rules_snapshot.json (...)",
    "clock_source_sha256": "b" * 64, "train_start": "2026-10-07", "cadence_s": 3600,
    "max_ttc_h": 48.0, "quote_age_s": 0, "series": ["KXHIGHCHI"], "events": 3,
    "target_dates": 2, "census": {"rows": 9}, "same_day_hole": {"by_hour_utc": {}},
}  # fmt: skip
V4_VERDICTS = {
    "sql": "wx20_export_verdicts.sql", "tables": ["venue_determination(domain='weather')",
    "venue_determination_research"], "research_table": "venue_determination_research",
    "research_table_present": True, "pending": None,
}  # fmt: skip
RECORDED_V4 = {
    "kind": "v4_book_replay", "extract_file": "wx20_tops.csv.gz", "extract_sha256": SHA,
    "cadence_s": 3600, "max_ttc_h": 48.0, "clock_source_sha256": "b" * 64,
}  # fmt: skip


@pytest.fixture(autouse=True)
def _clock_and_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_clock(monkeypatch, REG)
    no_sd_guard(monkeypatch)


@pytest.fixture()
def calibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


def _reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    reads: list[str] = []
    real = hunt._read_ledger
    monkeypatch.setattr(hunt, "_read_ledger", lambda cur, d: reads.append(d) or real(cur, d))
    return reads


def _detail(db: _Db) -> dict[str, Any]:
    (charge,) = db.hunt
    return json.loads(charge["reason_detail"])


def test_a_ledger_export_packet_records_its_kind(calibrated) -> None:
    db = _Db()
    _freeze(db)
    d = _detail(db)
    assert d["wx_quotes_source"] == {"kind": "ledger_export"}
    assert d["wx_verdicts_source"] == {"sql": "wx_export_verdicts.sql"}


@pytest.mark.parametrize("kind", ["validate", "forward"])
def test_a_v4_packet_records_its_build_parameters(calibrated, kind: str) -> None:
    db = _Db(window=None) if kind == "forward" else _Db()
    card = {**CARD, "wx_quotes_source": V4, "wx_verdicts_source": V4_VERDICTS}
    if kind == "forward":
        card = {k: v for k, v in card.items() if k not in ("window_id", "holdout")}
    _freeze(db, card=card, kind=kind)
    d = _detail(db)
    assert d["wx_quotes_source"] == RECORDED_V4
    assert d["wx_verdicts_source"] == {
        "sql": "wx20_export_verdicts.sql", "research_table": "venue_determination_research",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("quotes", "verdicts", "needle"),
    [
        ({**V4, "kind": "csv"}, V4_VERDICTS, "kind"),
        ({k: v for k, v in V4.items() if k != "cadence_s"}, V4_VERDICTS, "cadence_s"),
        ({**V4, "cadence_s": "3600"}, V4_VERDICTS, "cadence_s"),
        ({**V4, "cadence_s": 0}, V4_VERDICTS, "cadence_s"),
        ({**V4, "cadence_s": True}, V4_VERDICTS, "cadence_s"),
        ({**V4, "cadence_s": 90}, V4_VERDICTS, "cadence_s"),  # not whole minutes
        ({**V4, "max_ttc_h": None}, V4_VERDICTS, "max_ttc_h"),
        ({**V4, "max_ttc_h": 0}, V4_VERDICTS, "max_ttc_h"),
        ({**V4, "max_ttc_h": "48"}, V4_VERDICTS, "max_ttc_h"),
        ({**V4, "extract_sha256": "a" * 63}, V4_VERDICTS, "extract_sha256"),
        ({**V4, "clock_source_sha256": "G" * 64}, V4_VERDICTS, "clock_source_sha256"),
        ({**V4, "extract_file": ""}, V4_VERDICTS, "extract_file"),
        (V4, None, "wx_verdicts_source"),
        (V4, {**V4_VERDICTS, "sql": "other.sql"}, "wx_verdicts_source"),
        (V4, {**V4_VERDICTS, "research_table": None}, "research_table"),
        (V4, "wx20_export_verdicts.sql", "wx_verdicts_source"),
        ("v4", V4_VERDICTS, "wx_quotes_source"),
        (None, V4_VERDICTS, "wx_verdicts_source"),
    ],
)
def test_a_malformed_source_declaration_refuses_before_any_read(
    calibrated, monkeypatch, quotes: Any, verdicts: Any, needle: str
) -> None:
    reads = _reads(monkeypatch)
    card = dict(CARD)
    if quotes is not None:
        card["wx_quotes_source"] = quotes
    if verdicts is not None:
        card["wx_verdicts_source"] = verdicts
    db = _Db()
    with pytest.raises(SpecRefused, match=needle):
        _freeze(db, card=card)
    assert db.hunt == [] and reads == []


def test_a_legacy_verdict_export_under_v4_quotes_is_recorded() -> None:
    """#2676 pending: the v4 packet ran the legacy verdict export and said so."""
    pending = {"sql": "wx_export_verdicts.sql", "research_table": "venue_determination_research",
               "research_table_present": False, "pending": "absent"}  # fmt: skip
    out = hunt._source_detail("weather", {**CARD, "wx_quotes_source": V4,
                                          "wx_verdicts_source": pending})  # fmt: skip
    assert out["wx_verdicts_source"] == {
        "sql": "wx_export_verdicts.sql", "research_table": "venue_determination_research",
    }  # fmt: skip


def test_a_non_weather_charge_records_no_source(calibrated) -> None:
    db = _nfl_db()
    _freeze(db, spec=_nfl_spec(), card={**CARD, "wx_quotes_source": "junk"})
    d = _detail(db)
    assert "wx_quotes_source" not in d and "wx_verdicts_source" not in d
