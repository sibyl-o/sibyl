"""R2 over the TRAIN determination files (0c and 26, 2026-10-30): the ONE validation of the
records (``crypto_train_determinations.train_rows_from_records``), its gmk path form
(``read_train_rows``), and ``hunt_crypto_terms.check_r2``'s required ``vd_source``. Fakes only:
records built in memory or written by the capture's own store, on TRAIN dates of the committed
split (2025-05-12, after the rule regime start)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.reality.kalshi_determination import VenueDetermination
from sibyl.research import crypto_determinations as cd
from sibyl.research import crypto_train_determinations as ctd
from sibyl.research import hunt_crypto
from sibyl.research import hunt_crypto_split as hcs
from sibyl.research import hunt_crypto_terms as hct

SPLIT = hcs.load_crypto_split()
EV = "KXBTC-25MAY1212"
MAXD = SPLIT.train_end.isoformat()


def _rec(ticker: str, result: str = "no", value: str = "103500.25", *,
         fetched_at: Any = "2026-10-30T12:00:00+00:00", did: Any = "d-1",
         **kw: Any) -> dict[str, Any]:  # fmt: skip
    r = {
        "determination_id": did, "venue_ticker": ticker, "venue_result": result,
        "venue_status": "finalized", "fetched_at": fetched_at, "http_status": 200,
        "fetch_error": None, "source_url": ctd.train_list_url(EV), "venue": "kalshi",
        "requested_ticker": ticker, "domain": "crypto", "attachment": "confirmed",
        "created_at": fetched_at, "venue_expiration_value": value,
        "venue_settlement_value": "1.0000" if result == "yes" else "0.0000",
        "venue_rules_primary": "rules", "split_sha256": SPLIT.sha256, "role": "train",
    }  # fmt: skip
    r.update(kw)
    return r


def _ladder(yes: str = "B103500") -> list[dict[str, Any]]:
    return [_rec(f"{EV}-{rung}", "yes" if rung == yes else "no", did=f"d-{rung}")
            for rung in ("T100000", "B103500", "T107000")]  # fmt: skip


def _backfill(yes: str = "B103500", value: str = "103500.25") -> list[dict[str, Any]]:
    return [{"ticker": f"{EV}-{rung}", "event_ticker": EV, "result": "yes" if rung == yes else "no",
             "expiration_value": value, "close_time": "2025-05-12T16:00:00Z"}
            for rung in ("T100000", "B103500", "T107000")]  # fmt: skip


# ── the row form ───────────────────────────────────────────────────────────────────────────


def test_a_record_naming_no_venue_ticker_is_accepted() -> None:
    """The writer's one other shape: the venue named no ticker (venue_ticker None)."""
    assert len(ctd.train_rows_from_records([_rec(f"{EV}-T1", venue_ticker=None)], SPLIT)) == 1


def test_the_records_become_the_latest_row_per_ticker() -> None:
    t = f"{EV}-B103500"
    old = _rec(t, "no", fetched_at="2026-10-30T11:00:00+00:00", did="a")
    new = _rec(t, "yes", fetched_at="2026-10-30T12:00:00+00:00", did="b")
    tie = _rec(t, "no", fetched_at="2026-10-30T12:00:00+00:00", did="a")  # loses the id tie
    rows = ctd.train_rows_from_records([new, old, tie], SPLIT)
    assert rows == [new]
    assert set(rows[0]) == set(ctd.TRAIN_COLUMNS)


@pytest.mark.parametrize(("bad", "code"), [
    ({**_rec(f"{EV}-T1")} | {"extra": 1}, "COLUMNS"),
    ({k: v for k, v in _rec(f"{EV}-T1").items() if k != "created_at"}, "COLUMNS"),
    (_rec(f"{EV}-T1", role="forward"), "ROLE"),
    (_rec(f"{EV}-T1", split_sha256="0" * 64), "SPLIT_SHA_MISMATCH"),
    (_rec(f"{EV}-T1", requested_ticker=5), "TICKER"),
    # the outcome fields describe another (holdout) market than the one the row is dated by
    (_rec(f"{EV}-T1", venue_ticker="KXBTC-26JUL0112-B1"), "VENUE_TICKER"),
    # a null or non-ISO fetched_at would sort after every real one in R2's reduction (#2759)
    (_rec(f"{EV}-B103500", fetched_at=None), "FETCHED_AT"),
    (_rec(f"{EV}-B103500", fetched_at="yesterday"), "FETCHED_AT"),
    (_rec(f"{EV}-B103500", fetched_at="2026-10-30T12:00:00"), "FETCHED_AT"),  # no offset
    (_rec(f"{EV}-B103500", did=7), "FETCHED_AT"),
    # another offset (or Z) breaks R2's string-ordered reduction (#2760): 16:30Z vs 13:00Z
    (_rec(f"{EV}-B103500", fetched_at="2026-10-30T12:30:00-04:00"), "FETCHED_AT"),
    (_rec(f"{EV}-B103500", fetched_at="2026-10-30T12:30:00Z"), "FETCHED_AT"),
    (["not", "a", "record"], "NOT_A_RECORD"),
])  # fmt: skip
def test_a_record_not_written_for_this_split_is_refused_whole(bad: Any, code: str) -> None:
    with pytest.raises(ctd.TrainRowsRefused) as err:
        ctd.train_rows_from_records([*_ladder(), bad], SPLIT)
    assert err.value.code == code
    assert "103500.25" not in str(err.value)  # a field is named, never a value


@pytest.mark.parametrize("ticker", [
    "KXBTC-26JUL0112-T1",  # in the holdout
    "KXBTC-24OCT2412-T1",  # before train_start
    "KXBTC-26OCT2512-T1",  # forward
])  # fmt: skip
def test_a_row_not_dated_in_train_is_refused(ticker: str) -> None:
    with pytest.raises(hunt_crypto.TrainOnlyRefused):
        ctd.train_rows_from_records([*_ladder(), _rec(ticker)], SPLIT)


# ── the path form ──────────────────────────────────────────────────────────────────────────


def _vd(ticker: str, result: str, value: str) -> VenueDetermination:
    return VenueDetermination(
        requested_ticker=ticker, venue_ticker=ticker, venue_result=result,
        venue_status="finalized", fetched_at=datetime.now(UTC), source_url="u",
        http_status=200, venue_expiration_value=value,
    )  # fmt: skip


def _write(base: Path, *dets: VenueDetermination) -> Path:
    root = base / SPLIT.train_root
    store = ctd.TrainDeterminationStore(ctd.train_paths(root).rows, split_sha256=SPLIT.sha256)
    assert store.record_many(dets, domain="crypto").n_recorded == len(dets)
    return root


def test_the_path_form_reads_what_the_capture_wrote(tmp_path: Path) -> None:
    root = _write(tmp_path, _vd(f"{EV}-T100000", "no", "1"), _vd(f"{EV}-B103500", "yes", "1"))
    rows = ctd.read_train_rows(root, SPLIT, data_base=tmp_path)
    assert [r["requested_ticker"] for r in rows] == [f"{EV}-B103500", f"{EV}-T100000"]
    assert all(r["split_sha256"] == SPLIT.sha256 and r["role"] == "train" for r in rows)


def test_an_absent_file_is_no_rows(tmp_path: Path) -> None:
    assert ctd.read_train_rows(tmp_path / SPLIT.train_root, SPLIT, data_base=tmp_path) == []


def test_a_torn_last_line_is_ignored_and_a_damaged_middle_line_refused(tmp_path: Path) -> None:
    root = _write(tmp_path, _vd(f"{EV}-T100000", "no", "1"))
    rows_file = ctd.train_paths(root).rows
    with rows_file.open("a") as fh:
        fh.write('{"determination_id": "torn')
    assert len(ctd.read_train_rows(root, SPLIT, data_base=tmp_path)) == 1
    rows_file.write_text('{"not json\n' + rows_file.read_text())
    with pytest.raises(cd.CorruptLog):
        ctd.read_train_rows(root, SPLIT, data_base=tmp_path)


def test_a_well_formed_bad_last_record_is_refused_not_dropped(tmp_path: Path) -> None:
    """The torn-tail rule ignores only an UNPARSABLE last line: a parsable record with a
    wrong role is refused, never skipped as if torn."""
    root = _write(tmp_path, _vd(f"{EV}-T100000", "no", "1"))
    with ctd.train_paths(root).rows.open("a") as fh:
        fh.write(json.dumps(_rec(f"{EV}-B103500", role="forward")) + "\n")
    with pytest.raises(ctd.TrainRowsRefused) as err:
        ctd.read_train_rows(root, SPLIT, data_base=tmp_path)
    assert err.value.code == "ROLE"


def test_the_path_form_refuses_a_dir_resolving_into_the_holdout(tmp_path: Path) -> None:
    root = tmp_path / SPLIT.train_root
    root.mkdir(parents=True)
    (tmp_path / SPLIT.holdout_root).mkdir(parents=True)
    (root / ctd.TRAIN_DET_DIR).symlink_to(tmp_path / SPLIT.holdout_root)
    with pytest.raises(hunt_crypto.TrainOnlyRefused):
        ctd.read_train_rows(root, SPLIT, data_base=tmp_path)


# ── R2 with the TRAIN files ────────────────────────────────────────────────────────────────


def test_r2_over_the_train_files_passes_and_names_its_source() -> None:
    rows = ctd.train_rows_from_records(_ladder(), SPLIT)
    r2 = hct.check_r2(_backfill(), rows, max_close_date=MAXD, vd_source="train_files", split=SPLIT)
    assert r2.passed and (r2.x, r2.n) == (1, 1)
    out = r2.to_json()
    assert out["vd_source"] == "train_files"
    for key in ("check", "x_of_n", "n", "unit", "failures", "detail", "max_close_date",
                "rows_sha256", "vd_rows_sha256", "passed"):  # fmt: skip
        assert key in out, key  # the card's fields, unchanged


@pytest.mark.parametrize(("bf", "why"), [
    (_backfill(yes="T107000"), "YES ticker"),
    (_backfill(value="103500.26"), "expiration_value"),
])  # fmt: skip
def test_r2_over_the_train_files_fails_on_a_disagreement(bf: list, why: str) -> None:
    rows = ctd.train_rows_from_records(_ladder(), SPLIT)
    r2 = hct.check_r2(bf, rows, max_close_date=MAXD, vd_source="train_files", split=SPLIT)
    assert not r2.passed and any(why in f for f in r2.failures)


def test_the_vd_source_is_required_and_checked() -> None:
    rows = ctd.train_rows_from_records(_ladder(), SPLIT)
    with pytest.raises(TypeError):
        hct.check_r2(_backfill(), rows, max_close_date=MAXD, split=SPLIT)  # type: ignore[call-arg]
    with pytest.raises(hct.RealityRefused) as err:
        hct.check_r2(_backfill(), rows, max_close_date=MAXD, vd_source="both", split=SPLIT)
    assert err.value.code == "BAD_VD_SOURCE"
    assert hct.VD_SOURCES == ("train_files", "venue_determination")
    out = hct.reality_contact(_backfill(), rows, max_close_date=MAXD, vd_source="train_files",
                              split=SPLIT)  # fmt: skip
    assert out[1].check == "R2" and out[1].vd_source == "train_files"
    assert out[0].vd_source is None and out[2].vd_source is None  # R1 and R3 have no vd side


def test_the_vd_rowset_digest_binds_the_split_stamp() -> None:
    """The card's vd_rows_sha256 binds split_sha256 (a VD_ROWSET_FIELDS member): rows stamped
    for another split cannot hide behind the same digest."""
    rows = ctd.train_rows_from_records(_ladder(), SPLIT)
    a = hct.check_r2(_backfill(), rows, max_close_date=MAXD, vd_source="train_files", split=SPLIT)
    restamped = [{**r, "split_sha256": "f" * 64} for r in rows]
    assert "split_sha256" in hct.VD_ROWSET_FIELDS
    assert hct.rows_sha256(restamped, "requested_ticker", hct.VD_ROWSET_FIELDS) != a.vd_rows_sha256


# ── #2760 review: the vd_source label is BOUND to the rows ────────────────────────────────


def _pg_rows() -> list[dict[str, Any]]:
    """venue_determination-shaped rows (no role, no split stamp), as R2's forward callers pass."""
    return [{k: v for k, v in r.items() if k not in ("role", "split_sha256", "created_at")}
            for r in _ladder()]  # fmt: skip


def test_pg_rows_labelled_train_files_are_refused() -> None:
    with pytest.raises(hct.RealityRefused) as err:
        hct.check_r2(_backfill(), _pg_rows(), max_close_date=MAXD, vd_source="train_files",
                     split=SPLIT)  # fmt: skip
    assert err.value.code == "COLUMNS"


def test_train_rows_labelled_venue_determination_are_refused() -> None:
    with pytest.raises(hct.RealityRefused) as err:
        hct.check_r2(_backfill(), _ladder(), max_close_date=MAXD,
                     vd_source="venue_determination", split=SPLIT)  # fmt: skip
    assert err.value.code == "VD_SOURCE_MISMATCH"


def test_raw_train_records_cannot_skip_the_record_check() -> None:
    """Records passed straight to check_r2 as train_files get the FULL record check (tau's
    probe: a fetched_at=None record labelled train_files passed)."""
    bad = [*_ladder(), _rec(f"{EV}-B103500", "no", fetched_at=None, did="z")]
    with pytest.raises(hct.RealityRefused) as err:
        hct.check_r2(_backfill(), bad, max_close_date=MAXD, vd_source="train_files", split=SPLIT)
    assert err.value.code == "FETCHED_AT"
    holdout = [*_ladder(), _rec("KXBTC-26JUL0112-T1")]
    with pytest.raises(hct.RealityRefused) as err:
        hct.check_r2(_backfill(), holdout, max_close_date=MAXD, vd_source="train_files",
                     split=SPLIT)  # fmt: skip
    assert err.value.code == "ROW_NOT_TRAIN"


def test_each_source_still_passes_with_its_own_rows() -> None:
    """The two-sided control: each label with ITS rows passes (raw records included)."""
    t = hct.check_r2(_backfill(), _ladder(), max_close_date=MAXD, vd_source="train_files",
                     split=SPLIT)  # fmt: skip
    v = hct.check_r2(_backfill(), _pg_rows(), max_close_date=MAXD,
                     vd_source="venue_determination", split=SPLIT)  # fmt: skip
    assert (
        t.passed
        and v.passed
        and (t.vd_source, v.vd_source) == ("train_files", "venue_determination")
    )
