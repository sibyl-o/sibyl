"""The crypto holdout firewall (crypto plan step 1b, §9.2/§9.4): ``hunt_crypto.load_holdout``
(the ONE holdout reader), ``hunt_crypto.assert_train_only`` (every other reader), the crypto
window record's manifest sha and split range (``hunt.open_window``), the validate row's
``holdout_read``, and the static allowlist (``hunt_crypto_split.HOLDOUT_READERS``) pinned
against the byte-frozen toml's own comment and enforced over ``src/`` and ``scripts/``.

Every store below is a SYNTHETIC tmp-dir fixture in the backfill writer's layout
(``markets/<SERIES>/<EVENT>.parquet``, ``candles/...``, ``MANIFEST.jsonl`` from the writer's
own ``crypto_backfill.manifest_text``), with invented ladders and prices on holdout-range
dates (2026-08-10). No byte of any real store, and no committed probe fixture, is read.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import io
import json
import os
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from sibyl.research import crypto_backfill as cb
from sibyl.research import hunt, hunt_crypto
from sibyl.research import hunt_crypto_split as hcs
from unit.research.test_hunt import _Db
from unit.research.test_hunt import _spec as _hunt_spec
from unit.research.test_hunt_crypto import DT, _ladder, _minutes

REPO = Path(__file__).resolve().parents[3]
SPLIT = hcs.load_crypto_split()
#: the committed toml's bytes are in live use (the running backfill stamps split_sha256)
FROZEN_SPLIT_SHA256 = "64c30318323eb84a66e4d5176397a93fcb6e6e058b6525a8a8e950a4fc259f64"
HOLD = {"start": "2026-06-22", "end": "2026-10-19"}
WINDOW = "crypto-h1"
CHARGE_ID = 101
EVENT_PARTITION = {"name": "event", "file": None, "sha256": None, "variance_inflation": 1.0}
OPEN0 = datetime(2026, 8, 10, 14, 0, tzinfo=UTC)  # KXBTC-26AUG1011: 10-11 ET (EDT)
OPEN1 = OPEN0 + timedelta(hours=1)  # KXBTC-26AUG1012: 11-12 ET
EV0, EV1 = "KXBTC-26AUG1011", "KXBTC-26AUG1012"
_ROOT_NAME = "holdout" + "_root"  # this test names the key; the scan below covers src/ scripts/


def _crypto_spec() -> dict[str, Any]:
    trade = {"size": 1, "fill_mode": "size_unverified", "pick_one": "nearest_mid"}
    return _hunt_spec(domain="crypto", decision_time=dict(DT), trade_rule=trade)


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path)


def _store(base: Path) -> Path:
    """A synthetic holdout store under ``base``: a prior (EV0) and an event (EV1), with
    EV1's candles, and the writer's own manifest. Returns the store root."""
    root = base / SPLIT.holdout_root
    prior = _ladder(EV0, OPEN0, yes="B80550", expval="80532.45")
    event = _ladder(EV1, OPEN1, yes="B80350", expval="80377.10")
    _write(root / "markets" / "KXBTC" / f"{EV0}.parquet", prior)
    _write(root / "markets" / "KXBTC" / f"{EV1}.parquet", event)
    _write(root / "candles" / "KXBTC" / f"{EV1}.parquet",
           _minutes(EV1, OPEN1, ["B80450", "B80550", "B80650"]))  # fmt: skip
    (root / cb.EVENTS_LOG_NAME).write_text("")
    _manifest(root)
    return root


def _manifest(root: Path) -> str:
    text, _ = cb.manifest_text(cb.BackfillStore(root))
    (root / SPLIT.holdout_manifest).write_text(text)
    return hashlib.sha256(text.encode()).hexdigest()


def _manifest_sha(root: Path) -> str:
    return hashlib.sha256((root / SPLIT.holdout_manifest).read_bytes()).hexdigest()


def _db(root: Path, *, sha: str | None = None, window: str = WINDOW,
        bar_window: dict[str, str] | None = None, record: dict[str, str] | None = None,
        stage: str = hunt.STAGE_CHARGE, fp: str = "f" * 64,
        source: dict[str, Any] | None = None) -> _Db:  # fmt: skip
    """The crypto ledger: the operator's window record (with the manifest sha) and the
    committed validate charge ``CHARGE_ID``."""
    db = _Db(season=None, window=None)
    detail: dict[str, Any] = {"window": WINDOW, "holdout": record or HOLD, "season": "c",
                              "units": 60, "status": "open",
                              hunt.HOLDOUT_MANIFEST_SHA: sha or _manifest_sha(root)}  # fmt: skip
    db.add(domain="crypto", stage=hunt.STAGE_WINDOW, outcome="ABANDONED",
           reason_code="window_open", reason_detail=json.dumps(detail), verdict_id=7)  # fmt: skip
    charge: dict[str, Any] = {"alpha": 0.05, "n": 1, "window": window, "i": 1,
                              "cluster_partition": EVENT_PARTITION}  # fmt: skip
    if source is not None:
        charge["crypto_quotes_source"] = source
    db.add(domain="crypto", stage=stage, outcome="INSUFFICIENT",
           reason_code="BUDGET_CHARGED_PRE_READ", subject_fingerprint=fp,
           reason_detail=json.dumps(charge),
           bar=json.dumps({"alpha": 0.05, "slot": 1, "test": "bootstrap_t",
                           "window": bar_window or HOLD}), verdict_id=CHARGE_ID)  # fmt: skip
    return db


@contextlib.contextmanager
def _in_look(db: Any, charge: Any = CHARGE_ID, stage: str = hunt.STAGE_VALIDATE) -> Iterator[Any]:
    """A synthetic look on ``db`` (what ``hunt._judge_once`` opens): its stage, the rows its
    locked re-read returned (the ledger as it stands) and the charge it reads for."""
    with hunt._look_scope(db, stage) as look:
        look.rows = [dict(r) for r in db.rows]
        look.charge_verdict_id = charge
        yield look


def _load(db: Any, base: Path, **kw: Any) -> hunt_crypto.HoldoutLoad:
    """``load_holdout`` inside a validate look for the charge it is called with."""
    charge = kw.get("charge", CHARGE_ID)
    with _in_look(db, charge):
        return _load_direct(db, base, **kw)


def _load_direct(db: Any, base: Path, **kw: Any) -> hunt_crypto.HoldoutLoad:
    """``load_holdout`` called as the reviewer called it: no look around it."""
    args: dict[str, Any] = {"k_bands": 1, "cadence_s": 300, "spec": _crypto_spec(),
                            "data_base": base}  # fmt: skip
    args.update(kw)
    window = args.pop("window", WINDOW)
    charge = args.pop("charge", CHARGE_ID)
    return hunt_crypto.load_holdout(window, charge, db, **args)


@pytest.fixture()
def opens(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Every ``io.open`` (``Path.read_bytes`` / ``open`` / ``pq``'s file reads) and
    ``os.scandir`` (``os.walk``) of a path under ``tmp_path``, in call order."""
    seen: list[str] = []
    real_open, real_scandir = io.open, os.scandir

    def spy_open(file: Any, *a: Any, **k: Any) -> Any:
        if isinstance(file, str | os.PathLike) and str(tmp_path) in os.fspath(file):
            seen.append(f"open:{os.fspath(file)}")
        return real_open(file, *a, **k)

    def spy_scandir(path: Any = ".") -> Any:
        if isinstance(path, str | os.PathLike) and str(tmp_path) in os.fspath(path):
            seen.append(f"scandir:{os.fspath(path)}")
        return real_scandir(path)

    monkeypatch.setattr(io, "open", spy_open)
    monkeypatch.setattr("builtins.open", spy_open)
    monkeypatch.setattr(os, "scandir", spy_scandir)
    return seen


def _refused(fn: Any, code: str) -> str:
    with pytest.raises(hunt.SpecRefused) as exc:
        fn()
    assert exc.value.reason.startswith(code), exc.value.reason
    return exc.value.reason


def _listing(base: Path) -> list[str]:
    return sorted(p.relative_to(base).as_posix() for p in base.rglob("*"))


# ── (A) load_holdout ──────────────────────────────────────────────────────────────


def test_load_holdout_builds_the_view_in_memory_and_writes_nothing(tmp_path: Path) -> None:
    root = _store(tmp_path)
    before = _listing(tmp_path)
    got = _load(_db(root), tmp_path)
    assert _listing(tmp_path) == before  # no holdout JSONL, no file at all
    book, outcomes = got.view.book, got.view.outcomes
    assert book.decisions and {d.decision_id.split("@")[0] for d in book.decisions} == {EV1}
    assert outcomes[f"{EV1}-B80350"] == "YES" and outcomes[f"{EV1}-B80550"] == "NO"
    assert {d.cluster for d in book.decisions} == {EV1}  # keyed under the charge's partition
    assert got.read == {"manifest_sha256": _manifest_sha(root), "n_files": 3,
                        "window_id": WINDOW, "charge_verdict_id": CHARGE_ID}  # fmt: skip


def test_the_read_record_carries_no_outcome_field(tmp_path: Path) -> None:
    root = _store(tmp_path)
    assert set(_load(_db(root), tmp_path).read) == {"manifest_sha256", "n_files", "window_id",
                                                    "charge_verdict_id"}  # fmt: skip


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda r: (_db(r), {"charge": 999}), "HOLDOUT_NO_CHARGE"),
        (lambda r: (_db(r), {"charge": None}), "HOLDOUT_NO_CHARGE"),
        (lambda r: (_db(r), {"charge": 7}), "HOLDOUT_NOT_A_CHARGE"),  # the window record's id
        (lambda r: (_db(r, stage=hunt.STAGE_FWD_CHARGE), {}), "HOLDOUT_NOT_A_CHARGE"),
        (lambda r: (_db(r, window="other"), {}), "HOLDOUT_WINDOW_MISMATCH"),
        (
            lambda r: (_db(r, bar_window={"start": "2026-06-23", "end": "2026-10-19"}), {}),
            "HOLDOUT_RANGE_MISMATCH",
        ),
        (
            lambda r: (_db(r, bar_window={"start": "2026-06-22", "end": "2026-10-20"}), {}),
            "HOLDOUT_RANGE_MISMATCH",
        ),
        (
            lambda r: (_db(r, record={"start": "2026-06-21", "end": "2026-10-19"}), {}),
            "HOLDOUT_RANGE_MISMATCH",
        ),
        (lambda r: (_db(r, source={"k_bands": 2, "cadence_s": 300}), {}), "HOLDOUT_VIEW_MISMATCH"),
    ],
)
def test_a_bad_charge_refuses_before_any_holdout_byte(
    tmp_path: Path, opens: list[str], make: Any, code: str
) -> None:
    db, kw = make(_store(tmp_path))
    opens.clear()
    _refused(lambda: _load(db, tmp_path, **kw), code)
    assert opens == []  # (1) failed: nothing under the store was opened or listed


def test_a_window_record_without_a_manifest_sha_refuses_before_any_byte(
    tmp_path: Path, opens: list[str]
) -> None:
    root = _store(tmp_path)
    db = _db(root)
    rec = json.loads(db.rows[0]["reason_detail"])
    del rec[hunt.HOLDOUT_MANIFEST_SHA]
    db.rows[0]["reason_detail"] = json.dumps(rec)
    opens.clear()
    _refused(lambda: _load(db, tmp_path), "HOLDOUT_NO_MANIFEST_SHA")
    assert opens == []


def test_the_first_holdout_byte_is_the_manifest_after_the_charge_checks(
    tmp_path: Path, opens: list[str]
) -> None:
    root = _store(tmp_path)
    db = _db(root)
    opens.clear()
    _load(db, tmp_path)
    assert opens[0] == f"open:{root / SPLIT.holdout_manifest}"


def test_a_manifest_that_is_not_the_window_records_refuses_before_any_data_file(
    tmp_path: Path, opens: list[str]
) -> None:
    root = _store(tmp_path)
    db = _db(root, sha="a" * 64)
    opens.clear()
    _refused(lambda: _load(db, tmp_path), "HOLDOUT_MANIFEST_SHA_MISMATCH")
    assert opens == [f"open:{root / SPLIT.holdout_manifest}"]


def test_a_changed_listed_file_refuses(tmp_path: Path) -> None:
    root = _store(tmp_path)
    db = _db(root)  # the record pins the manifest as written
    path = root / "candles" / "KXBTC" / f"{EV1}.parquet"
    rows = pq.read_table(path).to_pylist()
    rows[0]["yes_ask_close_dollars"] = "0.9900"
    _write(path, rows)  # the manifest line still holds the old sha
    _refused(lambda: _load(db, tmp_path), "HOLDOUT_FILE_SHA_MISMATCH")


def test_a_missing_listed_file_refuses(tmp_path: Path) -> None:
    root = _store(tmp_path)
    db = _db(root)
    (root / "markets" / "KXBTC" / f"{EV0}.parquet").unlink()
    _refused(lambda: _load(db, tmp_path), "HOLDOUT_FILE_MISSING")


@pytest.mark.parametrize("where", ["markets/KXBTC/KXBTC-26AUG1013.parquet",
                                   "candles/KXBTC/.KXBTC-26AUG1012.parquet.x.tmp",
                                   "stray.txt"])  # fmt: skip
def test_an_unlisted_file_under_the_store_refuses(tmp_path: Path, where: str) -> None:
    root = _store(tmp_path)
    db = _db(root)
    (root / where).parent.mkdir(parents=True, exist_ok=True)
    (root / where).write_bytes(b"x")
    _refused(lambda: _load(db, tmp_path), "HOLDOUT_UNLISTED_FILE")


def test_the_manifest_and_the_events_log_are_not_unlisted(tmp_path: Path) -> None:
    """Must-survive control: the writer's own root files are expected."""
    root = _store(tmp_path)
    assert (root / cb.EVENTS_LOG_NAME).exists() and (root / SPLIT.holdout_manifest).exists()
    _load(_db(root), tmp_path)


def test_a_listed_file_resolving_outside_the_store_refuses(tmp_path: Path) -> None:
    root = _store(tmp_path)
    outside = tmp_path / "elsewhere" / f"{EV0}.parquet"
    outside.parent.mkdir()
    src = root / "markets" / "KXBTC" / f"{EV0}.parquet"
    outside.write_bytes(src.read_bytes())
    src.unlink()
    src.symlink_to(outside)
    sha = _manifest(root)
    _refused(lambda: _load(_db(root, sha=sha), tmp_path), "HOLDOUT_FILE_ESCAPES")


def test_a_listed_event_outside_the_holdout_refuses(tmp_path: Path) -> None:
    """A forward-dated event filed under the store (the writer never does this)."""
    root = _store(tmp_path)
    fwd = "KXBTC-26OCT2012"
    _write(root / "markets" / "KXBTC" / f"{fwd}.parquet",
           _ladder(fwd, datetime(2026, 10, 20, 15, 0, tzinfo=UTC), yes="B80350",
                   expval="80377.10"))  # fmt: skip
    sha = _manifest(root)
    _refused(lambda: _load(_db(root, sha=sha), tmp_path), "HOLDOUT_ROW_NOT_HOLDOUT")


def test_an_excluded_day_event_refuses(tmp_path: Path) -> None:
    """2026-07-15 is the split's excluded day; a synthetic event dated on it is refused
    (the writer never stores one)."""
    root = _store(tmp_path)
    ex = "KXBTC-26JUL1512"
    _write(root / "markets" / "KXBTC" / f"{ex}.parquet",
           _ladder(ex, datetime(2026, 7, 15, 15, 0, tzinfo=UTC), yes="B80350",
                   expval="80377.10"))  # fmt: skip
    sha = _manifest(root)
    _refused(lambda: _load(_db(root, sha=sha), tmp_path), "HOLDOUT_ROW_NOT_HOLDOUT")


def test_a_bad_manifest_refuses(tmp_path: Path) -> None:
    root = _store(tmp_path)
    (root / SPLIT.holdout_manifest).write_text("not json\n")
    _refused(lambda: _load(_db(root), tmp_path), "HOLDOUT_MANIFEST_BAD")


def test_a_missing_store_refuses(tmp_path: Path) -> None:
    root = tmp_path / SPLIT.holdout_root
    db = _db(root, sha="b" * 64)
    _refused(lambda: _load(db, tmp_path), "HOLDOUT_MANIFEST_MISSING")


# ── (A2) one look per charge: outside a look, after its verdict, after a retire ────


def test_a_direct_call_outside_any_look_refuses_before_any_byte(
    tmp_path: Path, opens: list[str]
) -> None:
    """ADR-032 A7: validate is the only reader. A call that is not inside a validate look
    on this ledger session refuses before the ledger is read or a holdout byte opened."""
    db = _db(_store(tmp_path))
    log_before = list(db.log)
    opens.clear()
    _refused(lambda: _load_direct(db, tmp_path), "HOLDOUT_NOT_IN_LOOK")
    assert opens == [] and db.log == log_before


@pytest.mark.parametrize(
    ("stage", "look_charge"),
    [(hunt.STAGE_FORWARD, CHARGE_ID), (hunt.STAGE_VALIDATE, 202), (hunt.STAGE_VALIDATE, None)],
)
def test_a_look_that_is_not_this_charges_validate_refuses(
    tmp_path: Path, opens: list[str], stage: str, look_charge: Any
) -> None:
    db = _db(_store(tmp_path))
    opens.clear()
    with _in_look(db, look_charge, stage):
        _refused(lambda: _load_direct(db, tmp_path), "HOLDOUT_NOT_IN_LOOK")
    assert opens == []


def test_a_look_on_another_ledger_session_does_not_admit_this_one(
    tmp_path: Path, opens: list[str]
) -> None:
    db = _db(_store(tmp_path))
    other = _db(tmp_path / SPLIT.holdout_root)
    opens.clear()
    with _in_look(other):
        _refused(lambda: _load_direct(db, tmp_path), "HOLDOUT_NOT_IN_LOOK")
    assert opens == []


def _looked(tmp_path: Path) -> tuple[_Db, dict[str, Any], hunt.FreezeReceipt]:
    """A store, its charge, and the charge's one look already run (its verdict row)."""
    root = _store(tmp_path)
    spec = _crypto_spec()
    r = _receipt(spec)
    db = _db(root, fp=r.fingerprint)
    _run_spec()._validate_crypto(spec, CARD, buy_every_rung, r, db=db, window=WINDOW,
                                 data_base=tmp_path, k_bands=1, cadence_s=300)  # fmt: skip
    assert [x["stage"] for x in db.rows].count(hunt.STAGE_VALIDATE) == 1
    return db, spec, r


def test_the_reviewers_rereads_after_the_verdict_refuse_with_no_byte(
    tmp_path: Path, opens: list[str]
) -> None:
    """The reviewer's p5: three re-reads after the validate row existed. Each refuses, and
    so does a second look through the harness; nothing under the store is opened."""
    db, spec, r = _looked(tmp_path)
    opens.clear()
    for _ in range(3):
        _refused(lambda: _load_direct(db, tmp_path), "HOLDOUT_NOT_IN_LOOK")
    with pytest.raises(hunt.SpecRefused, match="one look"):
        _run_spec()._validate_crypto(spec, CARD, buy_every_rung, r, db=db, window=WINDOW,
                                     data_base=tmp_path, k_bands=1, cadence_s=300)  # fmt: skip
    assert opens == []
    assert [x["stage"] for x in db.rows].count(hunt.STAGE_VALIDATE) == 1


def test_inside_a_look_a_charge_that_already_has_its_result_refuses(
    tmp_path: Path, opens: list[str]
) -> None:
    """(a) on its own: even a validate look for the charge refuses once a result row binds
    to it (``reason_detail.charge_verdict_id``), before any holdout byte."""
    db, _, _ = _looked(tmp_path)
    opens.clear()
    _refused(lambda: _load(db, tmp_path), "HOLDOUT_ALREADY_READ")
    assert opens == []


def test_a_result_row_of_another_charge_does_not_refuse(tmp_path: Path) -> None:
    """Must-survive control for (a): only a result bound to THIS charge id counts."""
    root = _store(tmp_path)
    db = _db(root)
    db.add(domain="crypto", stage=hunt.STAGE_VALIDATE, outcome="FAIL",
           reason_code=hunt.NOT_PASSED, subject_fingerprint="e" * 64,
           reason_detail=json.dumps({"charge_verdict_id": 999, "window": WINDOW}))  # fmt: skip
    assert _load(db, tmp_path).read["charge_verdict_id"] == CHARGE_ID


def _retire_exposed(db: _Db, window: str = WINDOW) -> None:
    hunt.record_holdout_exposure(db, domain="crypto", window=window, written_by="t", why="p6")


def _retire_other_code(db: _Db, window: str = WINDOW) -> None:
    db.add(domain="crypto", stage=hunt.STAGE_RETIRE, outcome="ABANDONED",
           reason_code="window_closed", reason_detail=json.dumps({"window": window}))  # fmt: skip


def _retire_by_pass(db: _Db, window: str = WINDOW) -> None:
    """Another spec's PASS in the window (the window's first PASS retires it)."""
    db.add(domain="crypto", stage=hunt.STAGE_VALIDATE, outcome="PASS",
           reason_code="lb_above_bar", subject_fingerprint="e" * 64,
           reason_detail=json.dumps({"charge_verdict_id": 555, "window": window}))  # fmt: skip


RETIREMENTS = {"exposed": _retire_exposed, "other_code": _retire_other_code,
               "pass": _retire_by_pass}  # fmt: skip


@pytest.mark.parametrize("how", sorted(RETIREMENTS))
def test_a_read_of_a_retired_window_refuses_with_no_byte(
    tmp_path: Path, opens: list[str], how: str
) -> None:
    """The reviewer's p6: a read after a HOLDOUT_EXPOSED retire row (and the other two
    retirements a window has)."""
    db = _db(_store(tmp_path))
    RETIREMENTS[how](db)
    opens.clear()
    _refused(lambda: _load(db, tmp_path), "HOLDOUT_WINDOW_RETIRED")
    assert opens == []


def test_a_look_on_a_retired_window_reads_nothing_and_records_no_read(
    tmp_path: Path, opens: list[str]
) -> None:
    root = _store(tmp_path)
    spec = _crypto_spec()
    r = _receipt(spec)
    db = _db(root, fp=r.fingerprint)
    _retire_exposed(db)
    opens.clear()
    verdict = _run_spec()._validate_crypto(spec, CARD, buy_every_rung, r, db=db, window=WINDOW,
                                           data_base=tmp_path, k_bands=1, cadence_s=300)  # fmt: skip
    assert verdict.public() == {"pass": False} and opens == []
    (row,) = [x for x in db.rows if x["stage"] == hunt.STAGE_VALIDATE]
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_READ] is None


@pytest.mark.parametrize("how", sorted(RETIREMENTS))
def test_another_windows_retirement_does_not_refuse(tmp_path: Path, how: str) -> None:
    """Must-survive control for (b): a retirement is the window's own."""
    db = _db(_store(tmp_path))
    RETIREMENTS[how](db, "crypto-h0")
    assert _load(db, tmp_path).read["window_id"] == WINDOW


def test_a_crash_between_charge_and_verdict_reruns_its_one_look(
    tmp_path: Path, opens: list[str]
) -> None:
    """ADR-032 A12: a committed charge with no verdict re-runs its one look from
    ``hunt.receipt_for``: it reads the store once and writes the verdict; then no more."""
    root = _store(tmp_path)
    spec = _crypto_spec()
    fp = hunt.spec_fingerprint(spec, CARD, buy_every_rung, "validate")
    db = _db(root, fp=fp)  # the charge committed; the run died before its look
    receipt = hunt.receipt_for(db, spec, CARD, buy_every_rung, "validate")
    assert receipt.charge_verdict_id == CHARGE_ID
    opens.clear()
    _run_spec()._validate_crypto(spec, CARD, buy_every_rung, receipt, db=db, window=WINDOW,
                                 data_base=tmp_path, k_bands=1, cadence_s=300)  # fmt: skip
    assert opens.count(f"open:{root / SPLIT.holdout_manifest}") == 1
    (row,) = [x for x in db.rows if x["stage"] == hunt.STAGE_VALIDATE]
    detail = json.loads(row["reason_detail"])
    assert detail["charge_verdict_id"] == CHARGE_ID
    assert detail[hunt.HOLDOUT_READ]["charge_verdict_id"] == CHARGE_ID
    with pytest.raises(hunt.SpecRefused, match="one look"):
        hunt.receipt_for(db, spec, CARD, buy_every_rung, "validate")


# ── (B) the look: hunt.validate reads the holdout only inside it ─────────────────


def buy_every_rung(rows: Any) -> list[tuple[str, str, int]]:
    return [(r.ticker, "YES", 1) for r in rows]


CARD = {"window_id": WINDOW, "season_id": "c", "holdout": HOLD, "numbers": []}


def _receipt(spec: dict[str, Any], charge_id: Any = CHARGE_ID) -> hunt.FreezeReceipt:
    return hunt.FreezeReceipt("validate", hunt.spec_digest(spec, CARD, buy_every_rung),
                              hunt.spec_fingerprint(spec, CARD, buy_every_rung, "validate"), 1,
                              0.05, 1, [], [], charge_id)  # fmt: skip


def _run_spec() -> Any:
    import importlib.util
    import sys

    name = "hunt_run_spec"
    if name not in sys.modules:
        s = importlib.util.spec_from_file_location(name, REPO / "scripts/hunt/run_spec.py")
        assert s is not None and s.loader is not None
        mod = importlib.util.module_from_spec(s)
        sys.modules[name] = mod
        s.loader.exec_module(mod)
    return sys.modules[name]


def test_validate_reads_the_holdout_inside_the_look_and_records_the_read(
    tmp_path: Path, opens: list[str]
) -> None:
    root = _store(tmp_path)
    spec = _crypto_spec()
    r = _receipt(spec)
    db = _db(root, fp=r.fingerprint)
    sha = _manifest_sha(root)
    opens.clear()
    verdict = _run_spec()._validate_crypto(spec, CARD, buy_every_rung, r, db=db, window=WINDOW,
                                           data_base=tmp_path, k_bands=1, cadence_s=300)  # fmt: skip
    assert verdict.passed is False  # n=1 on one cluster: the judgement is not the point
    (row,) = [x for x in db.rows if x["stage"] == hunt.STAGE_VALIDATE]
    detail = json.loads(row["reason_detail"])
    assert detail[hunt.HOLDOUT_READ] == {"manifest_sha256": sha, "n_files": 3,
                                          "window_id": WINDOW, "charge_verdict_id": CHARGE_ID}  # fmt: skip
    assert detail["charge_verdict_id"] == CHARGE_ID
    # one load: the manifest is opened once, though book, outcomes and read all use it
    assert opens.count(f"open:{root / SPLIT.holdout_manifest}") == 1
    assert hunt.locked_ledger_rows(db) is None  # the look's scope ended with it


def test_a_crash_reading_the_holdout_is_the_one_bit_with_no_read_record(tmp_path: Path) -> None:
    root = _store(tmp_path)
    spec = _crypto_spec()
    r = _receipt(spec)
    db = _db(root, fp=r.fingerprint)
    (root / "stray.txt").write_text("x")  # load_holdout refuses inside the look
    verdict = _run_spec()._validate_crypto(spec, CARD, buy_every_rung, r, db=db, window=WINDOW,
                                           data_base=tmp_path, k_bands=1, cadence_s=300)  # fmt: skip
    assert verdict.public() == {"pass": False}
    (row,) = [x for x in db.rows if x["stage"] == hunt.STAGE_VALIDATE]
    assert row["outcome"] == "FAIL" and row["reason_code"] == hunt.NOT_PASSED
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_READ] is None


def test_a_validate_without_a_read_source_writes_no_holdout_read(tmp_path: Path) -> None:
    """Must-survive control: weather / file-based validates keep their row unchanged."""
    root = _store(tmp_path)
    spec = _crypto_spec()
    r = _receipt(spec)
    db = _db(root, fp=r.fingerprint)
    view = _load(db, tmp_path).view
    hunt.validate(spec, CARD, buy_every_rung, r, holdout=view.book,
                  read_holdout_outcomes=lambda: view.outcomes, db=db)  # fmt: skip
    (row,) = [x for x in db.rows if x["stage"] == hunt.STAGE_VALIDATE]
    assert hunt.HOLDOUT_READ not in json.loads(row["reason_detail"])


def test_inside_the_look_the_loader_reads_the_locked_rows_not_a_second_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A nested transaction would refuse on gmk's ledger (one psql session)."""
    root = _store(tmp_path)
    spec = _crypto_spec()
    r = _receipt(spec)
    db = _db(root, fp=r.fingerprint)
    real = db.transaction
    depth: list[int] = [0]

    @contextlib.contextmanager
    def one_at_a_time() -> Iterator[Any]:
        assert depth[0] == 0, "a nested transaction"
        depth[0] += 1
        try:
            with real() as conn:
                yield conn
        finally:
            depth[0] -= 1

    monkeypatch.setattr(db, "transaction", one_at_a_time)
    _run_spec()._validate_crypto(spec, CARD, buy_every_rung, r, db=db, window=WINDOW,
                                 data_base=tmp_path, k_bands=1, cadence_s=300)  # fmt: skip
    (row,) = [x for x in db.rows if x["stage"] == hunt.STAGE_VALIDATE]
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_READ] is not None


def test_the_cli_reads_no_holdout_byte_before_the_charge_commits(
    tmp_path: Path, opens: list[str], monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """``run_spec --validate --holdout-source crypto:<w>``: freeze (stubbed to write the
    charge row exactly as a commit would) happens before the first open under the store."""
    root = _store(tmp_path)
    spec = _crypto_spec()
    rules = tmp_path / "rules.py"
    rules.write_text("def buy_every_rung(rows):\n    return [(r.ticker, 'YES', 1) for r in rows]\n")
    rule_ref = f"{rules}:buy_every_rung"
    rs = _run_spec()
    rule = rs.load_rule(rule_ref, spec)
    fp = hunt.spec_fingerprint(spec, CARD, rule, "validate")
    db = _db(root, fp=fp)
    charge_rows = [x for x in db.rows if x["stage"] == hunt.STAGE_CHARGE]
    db.rows = [x for x in db.rows if x["stage"] != hunt.STAGE_CHARGE]  # not yet committed
    events: list[str] = []

    def freeze(spec_: Any, card: Any, rule_: Any, **_: Any) -> hunt.FreezeReceipt:
        events.append(f"charge_commit@{sum(str(root) in o for o in opens)}")
        db.rows.extend(charge_rows)
        return hunt.FreezeReceipt("validate", hunt.spec_digest(spec_, card, rule_), fp, 1, 0.05,
                                  1, [], [], CHARGE_ID)  # fmt: skip

    monkeypatch.setattr(hunt, "freeze", freeze)
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    (tmp_path / "card.json").write_text(json.dumps(CARD))
    for what in ("decisions", "snapshots", "outcomes"):
        (tmp_path / f"train_{what}.jsonl").write_text("")
    argv = ["--spec", str(tmp_path / "spec.json"), "--card", str(tmp_path / "card.json"),
            "--rule", rule_ref, "--cache", str(tmp_path / "cache.json"), "--ledger", "dev",
            "--validate", "--holdout-source", f"crypto:{WINDOW}",
            "--holdout-data-base", str(tmp_path), "--holdout-k-bands", "1",
            "--holdout-cadence-s", "300"]  # fmt: skip
    for what in ("decisions", "snapshots", "outcomes"):
        argv += [f"--train-{what}", str(tmp_path / f"train_{what}.jsonl")]
    opens.clear()
    rc = rs.main(argv, db_factory=lambda: db)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["result"] == {"pass": False}, out
    store_opens = [o for o in opens if str(root) in o]
    assert events == ["charge_commit@0"] and store_opens  # read, and only after the charge
    (row,) = [x for x in db.rows if x["stage"] == hunt.STAGE_VALIDATE]
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_READ]["n_files"] == 3


def _train_files(d: Path, *, ts: str = "2026-06-21T20:00:00Z",
                 ticker: str = "KXBTC-26JUN2117-B80350") -> dict[str, Path]:  # fmt: skip
    """TRAIN JSONL files (run_spec.load_book's schema) under ``d``, dated ``ts``."""
    d.mkdir(parents=True, exist_ok=True)
    rows = {
        "decisions": {"decision_id": "d1", "decision_ts": ts, "cluster": "c1",
                      "tickers": [ticker]},
        "snapshots": {"ticker": ticker, "observed_at": ts, "yes_bid": 40, "yes_ask": 42},
        "outcomes": {"ticker": ticker, "settled_side": "NO"},
    }  # fmt: skip
    out = {}
    for what, row in rows.items():
        out[what] = d / f"train_{what}.jsonl"
        out[what].write_text(json.dumps(row) + "\n")
    return out


def _preflight(tmp_path: Path, files: dict[str, Path], *, base: Path, spec: Any = None,
               capsys: Any) -> tuple[int, dict[str, Any]]:  # fmt: skip
    """``run_spec`` PREFLIGHT (no ledger) on ``files`` as the --train-* inputs."""
    rs = _run_spec()
    (tmp_path / "spec.json").write_text(json.dumps(spec or _crypto_spec()))
    (tmp_path / "card.json").write_text(json.dumps(CARD))
    rules = tmp_path / "rules.py"
    rules.write_text("def r(rows):\n    return []\n")
    argv = ["--spec", str(tmp_path / "spec.json"), "--card", str(tmp_path / "card.json"),
            "--rule", f"{rules}:r", "--cache", str(tmp_path / "cache.json"),
            "--holdout-data-base", str(base)]  # fmt: skip
    for what, path in files.items():
        argv += [f"--train-{what}", str(path)]

    def no_ledger() -> Any:
        raise AssertionError("a ledger session was opened")

    try:
        rc = rs.main(argv, db_factory=no_ledger)
    except Exception as exc:  # noqa: BLE001 — a later stage's failure is not this guard's
        return -1, {"refused": f"raised {type(exc).__name__}"}
    out = capsys.readouterr().out
    return rc, json.loads(out) if out.strip() else {}


def test_the_reviewers_train_paths_into_the_holdout_root_refuse_unread(
    tmp_path: Path, opens: list[str], capsys: Any
) -> None:
    """The reviewer's p4: --train-* JSONL under the holdout root (here a synthetic base).
    Preflight refuses on the path, before it opens any of them."""
    base = tmp_path / "base"
    files = _train_files(base / SPLIT.holdout_root / "x")
    opens.clear()
    rc, out = _preflight(tmp_path, files, base=base, capsys=capsys)
    assert rc == 2 and out["refused"].startswith("HOLDOUT_PATH"), out
    assert not [o for o in opens if "train_" in o and o.endswith(".jsonl")]


def test_train_paths_through_a_symlinked_holdout_root_refuse(tmp_path: Path, capsys: Any) -> None:
    base, target = _real_store(tmp_path)
    files = _train_files(target / "x")
    rc, out = _preflight(tmp_path, files, base=base, capsys=capsys)
    assert rc == 2 and out["refused"].startswith("HOLDOUT_PATH"), out


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"ts": "2026-08-10T15:00:00Z"}, "ROW_NOT_TRAIN"),  # a decision + quote in the holdout
        ({"ts": "2026-06-22T04:30:00Z"}, "ROW_NOT_TRAIN"),  # 00:30 ET on holdout_start
        ({"ts": "2026-10-21T15:00:00Z"}, "ROW_NOT_TRAIN"),  # forward-dated
        ({"ticker": "KXBTC-26AUG1012-B80350"}, "ROW_NOT_TRAIN"),  # a holdout outcome
        ({"ticker": "KXBTC-NODATE-B1"}, "ROW_UNDATED"),
    ],
)
def test_train_rows_dated_after_train_end_refuse(
    tmp_path: Path, capsys: Any, kw: dict[str, str], code: str
) -> None:
    files = _train_files(tmp_path / "train", **kw)
    rc, out = _preflight(tmp_path, files, base=tmp_path / "base", capsys=capsys)
    assert rc == 2 and out["refused"].startswith(code), out


def test_a_snapshot_dated_in_the_holdout_refuses_alone(tmp_path: Path, capsys: Any) -> None:
    files = _train_files(tmp_path / "train")
    snap = json.loads(files["snapshots"].read_text())
    files["snapshots"].write_text(json.dumps({**snap, "observed_at": "2026-07-01T15:00:00Z"}))
    rc, out = _preflight(tmp_path, files, base=tmp_path / "base", capsys=capsys)
    assert rc == 2 and out["refused"].startswith("ROW_NOT_TRAIN"), out


def test_train_rows_on_train_end_pass_the_guard(tmp_path: Path, capsys: Any) -> None:
    """Must-survive control: 23:00 ET on train_end (03:00Z the next UTC day) is TRAIN."""
    files = _train_files(tmp_path / "train", ts="2026-06-22T03:00:00Z")
    _, out = _preflight(tmp_path, files, base=tmp_path / "base", capsys=capsys)
    assert not str(out.get("refused") or "").startswith(("HOLDOUT_PATH", "ROW_")), out


def test_a_weather_spec_is_not_held_to_the_crypto_split(tmp_path: Path, capsys: Any) -> None:
    """Must-survive control: the guard is crypto's; weather's inputs are unchanged."""
    files = _train_files(tmp_path / "train", ts="2026-08-10T15:00:00Z")
    _, out = _preflight(tmp_path, files, base=tmp_path / "base", spec=_hunt_spec(),
                        capsys=capsys)  # fmt: skip
    assert not str(out.get("refused") or "").startswith(("HOLDOUT_PATH", "ROW_")), out


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        (["--holdout-source", "weather:x"], "is not crypto:<window_id>"),
        (["--holdout-source", "crypto:other"], "is not the card's window_id"),
        (["--holdout-source", f"crypto:{WINDOW}"], "no int k_bands / cadence_s"),
    ],
)
def test_the_cli_refuses_a_bad_holdout_source_before_any_ledger(
    tmp_path: Path, capsys: Any, extra: list[str], needle: str
) -> None:
    rs = _run_spec()
    (tmp_path / "spec.json").write_text(json.dumps(_crypto_spec()))
    (tmp_path / "card.json").write_text(json.dumps(CARD))
    rules = tmp_path / "rules.py"
    rules.write_text("def r(rows):\n    return []\n")
    for what in ("decisions", "snapshots", "outcomes"):
        (tmp_path / f"train_{what}.jsonl").write_text("")
    argv = ["--spec", str(tmp_path / "spec.json"), "--card", str(tmp_path / "card.json"),
            "--rule", f"{rules}:r", "--ledger", "dev", "--validate", *extra]  # fmt: skip
    for what in ("decisions", "snapshots", "outcomes"):
        argv += [f"--train-{what}", str(tmp_path / f"train_{what}.jsonl")]

    def no_ledger() -> Any:
        raise AssertionError("a ledger session was opened")

    assert rs.main(argv, db_factory=no_ledger) == 2
    assert needle in json.loads(capsys.readouterr().out)["refused"]


def test_the_cli_takes_exactly_one_holdout_form(tmp_path: Path) -> None:
    rs = _run_spec()
    (tmp_path / "spec.json").write_text(json.dumps(_crypto_spec()))
    (tmp_path / "card.json").write_text(json.dumps(CARD))
    rules = tmp_path / "rules.py"
    rules.write_text("def r(rows):\n    return []\n")
    base = ["--spec", str(tmp_path / "spec.json"), "--card", str(tmp_path / "card.json"),
            "--rule", f"{rules}:r", "--ledger", "dev", "--validate"]  # fmt: skip
    for part in ("train", "holdout"):
        for what in ("decisions", "snapshots", "outcomes"):
            (tmp_path / f"{part}_{what}.jsonl").write_text("")
    train = [a for w in ("decisions", "snapshots", "outcomes")
             for a in (f"--train-{w}", str(tmp_path / f"train_{w}.jsonl"))]  # fmt: skip
    both = [*base, *train, "--holdout-source", f"crypto:{WINDOW}",
            "--holdout-decisions", str(tmp_path / "holdout_decisions.jsonl")]  # fmt: skip
    with pytest.raises(SystemExit, match="two forms"):
        rs.main(both, db_factory=_Db)
    with pytest.raises(SystemExit, match="or --holdout-source"):
        rs.main([*base, *train], db_factory=_Db)


# ── (C) the crypto window record ─────────────────────────────────────────────────


def _season_db() -> _Db:
    db = _Db(season=None, window=None)
    db.add(domain="crypto", stage="season_open", outcome="ABANDONED", reason_code="season_open",
           idempotency_key="hunt-season:crypto:c",
           reason_detail=json.dumps({"season": "c", "clock_end": "2026-12-31"}))  # fmt: skip
    return db


def _open(db: _Db, **kw: Any) -> hunt.Window:
    args: dict[str, Any] = {"domain": "crypto", "window": WINDOW, "start": HOLD["start"],
                            "end": HOLD["end"], "season": "c", "units": 120,
                            "opened_by": "dro", "today": date(2026, 10, 29),
                            "holdout_manifest_sha": "c" * 64}  # fmt: skip
    args.update(kw)
    return hunt.open_window(db, **args)


def test_a_crypto_window_records_the_manifest_sha_and_the_split_range() -> None:
    db = _season_db()
    w = _open(db)
    assert w.holdout_manifest_sha == "c" * 64 and (w.start, w.end) == (HOLD["start"], HOLD["end"])
    (row,) = [r for r in db.rows if r["stage"] == hunt.STAGE_WINDOW]
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_MANIFEST_SHA] == "c" * 64
    assert hunt.windows_of(db.rows)[WINDOW] == w


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"holdout_manifest_sha": None}, "records the holdout manifest's sha256"),
        ({"holdout_manifest_sha": "C" * 64}, "records the holdout manifest's sha256"),
        ({"start": "2026-06-23"}, "is not the split's holdout"),
        ({"start": "2026-06-21"}, "is not the split's holdout"),
        ({"end": "2026-10-18"}, "is not the split's holdout"),
        ({"end": "2026-10-20"}, "is not the split's holdout"),
    ],
)
def test_a_crypto_window_refuses_without_the_sha_or_off_the_split(kw: dict[str, Any],
                                                                  needle: str) -> None:  # fmt: skip
    db = _season_db()
    with pytest.raises(hunt.SpecRefused, match=re.escape(needle)):
        _open(db, **kw)
    assert not [r for r in db.rows if r["stage"] == hunt.STAGE_WINDOW]


def test_a_weather_window_record_is_unchanged_and_takes_no_sha() -> None:
    """Must-survive control: the weather record's keys are exactly today's."""
    db = _Db(window=None)
    w = hunt.open_window(db, domain="weather", window="wx-2026-11", start="2026-11-01",
                         end="2026-11-10", season="wx-2026", units=55, opened_by="o",
                         today=date(2026, 10, 29))  # fmt: skip
    (row,) = [r for r in db.rows if r["stage"] == hunt.STAGE_WINDOW]
    assert set(json.loads(row["reason_detail"])) == {"window", "holdout", "season", "units",
                                                    "status", "opened"}  # fmt: skip
    assert w.holdout_manifest_sha is None
    with pytest.raises(hunt.SpecRefused, match="crypto window's record only"):
        hunt.open_window(_Db(window=None), domain="weather", window="wx-2026-12",
                         start="2026-12-01", end="2026-12-10", season="wx-2026", units=5,
                         opened_by="o", today=date(2026, 10, 29),
                         holdout_manifest_sha="c" * 64)  # fmt: skip


def test_a_malformed_manifest_sha_in_a_record_refuses_the_read() -> None:
    db = _season_db()
    db.add(domain="crypto", stage=hunt.STAGE_WINDOW, outcome="ABANDONED",
           reason_code="window_open",
           reason_detail=json.dumps({"window": "w", "holdout": HOLD, "season": "c", "units": 1,
                                     hunt.HOLDOUT_MANIFEST_SHA: "nope"}))  # fmt: skip
    with pytest.raises(hunt.SpecRefused, match="malformed window_open"):
        hunt.windows_of(db.rows)


@pytest.mark.parametrize(("count", "ok"), [(0, True), (1, False), (-1, False), (None, False),
                                           ("0", False), (True, False)])  # fmt: skip
def test_the_window_open_vd_check(count: Any, ok: bool) -> None:
    assert (hunt_crypto.holdout_vd_problem(count) is None) is ok


def test_the_vd_count_sql_names_the_split_range_and_crypto_only() -> None:
    sql = hunt_crypto.holdout_vd_count_sql(SPLIT)
    assert "DATE '2026-06-22' AND DATE '2026-10-19'" in sql
    assert "domain = 'crypto'" in sql and sql.lstrip().upper().startswith("SELECT COUNT(*)")
    assert "venue_result" not in sql and "expiration" not in sql  # a count, no outcome


def _window_argv(*extra: str) -> list[str]:
    return ["--open-window", WINDOW, "--domain", "crypto", "--start", HOLD["start"], "--end",
            HOLD["end"], "--season", "c", "--units", "120", "--opened-by", "dro", "--ledger",
            "dev", *extra]  # fmt: skip


def test_the_cli_opens_a_crypto_window_with_the_sha_and_a_zero_vd_count(capsys: Any) -> None:
    rs = _run_spec()
    db = _season_db()
    rc = rs.main(_window_argv("--holdout-manifest-sha", "d" * 64, "--holdout-vd-count", "0"),
                 db_factory=lambda: db)  # fmt: skip
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["holdout_manifest_sha"] == "d" * 64, out


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        (["--holdout-manifest-sha", "d" * 64], "HOLDOUT_VD_COUNT"),
        (["--holdout-manifest-sha", "d" * 64, "--holdout-vd-count", "3"], "HOLDOUT_VD_ROWS"),
        (["--holdout-vd-count", "0"], "records the holdout manifest's sha256"),
    ],
)
def test_the_cli_refuses_a_crypto_window_without_its_checks(
    capsys: Any, extra: list[str], needle: str
) -> None:
    rs = _run_spec()
    db = _season_db()
    assert rs.main(_window_argv(*extra), db_factory=lambda: db) == 2
    assert needle in json.loads(capsys.readouterr().out)["refused"]
    assert not [r for r in db.rows if r["stage"] == hunt.STAGE_WINDOW]


# ── (D) assert_train_only ─────────────────────────────────────────────────────────


def _row(d: date, hour_utc: int = 16) -> dict[str, Any]:
    t = datetime(d.year, d.month, d.day, hour_utc, 0, tzinfo=UTC)
    return {"ticker": "KXBTC-X-B1", "close_time": t.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _train_ok(rows: list[dict[str, Any]], paths: list[Any] = (), **kw: Any) -> None:  # type: ignore[assignment]
    hunt_crypto.assert_train_only(paths, rows, SPLIT, **kw)


def _code(fn: Any) -> str:
    with pytest.raises(hunt_crypto.TrainOnlyRefused) as exc:
        fn()
    return exc.value.code


def test_train_end_is_train_and_holdout_start_is_not() -> None:
    _train_ok([_row(SPLIT.train_end)])  # the last TRAIN day: accepted
    _train_ok([_row(SPLIT.train_start)])  # the first: accepted
    assert _code(lambda: _train_ok([_row(SPLIT.holdout_start)])) == "ROW_NOT_TRAIN"
    assert _code(lambda: _train_ok([_row(SPLIT.holdout_end)])) == "ROW_NOT_TRAIN"
    assert _code(lambda: _train_ok([_row(SPLIT.forward_start)])) == "ROW_NOT_TRAIN"
    assert _code(lambda: _train_ok([_row(SPLIT.train_start - timedelta(days=1))])) == (
        "ROW_NOT_TRAIN"
    )


def test_the_close_date_is_the_et_day_not_the_utc_day() -> None:
    """23:00 ET on train_end is 03:00Z the next UTC day: still TRAIN; 00:30 ET on
    holdout_start (04:30Z) is the holdout."""
    late = {"ticker": "x", "close_time": f"{SPLIT.holdout_start.isoformat()}T03:00:00Z"}
    _train_ok([late])
    early = {"ticker": "x", "close_time": f"{SPLIT.holdout_start.isoformat()}T04:30:00Z"}
    assert _code(lambda: _train_ok([early])) == "ROW_NOT_TRAIN"


def test_a_ticker_dated_row_is_dated_by_its_ticker() -> None:
    _train_ok([{"requested_ticker": "KXBTC-26JUN2112-B1"}])
    assert _code(lambda: _train_ok([{"requested_ticker": "KXBTC-26JUN2212-B1"}])) == (
        "ROW_NOT_TRAIN"
    )
    assert _code(lambda: _train_ok([{"ticker": "nodate"}])) == "ROW_UNDATED"


def test_the_forward_family_accepts_forward_only() -> None:
    hunt_crypto.assert_train_only((), [_row(SPLIT.forward_start)], SPLIT, family="forward")
    for d in (SPLIT.holdout_end, SPLIT.train_end):
        assert _code(lambda d=d: hunt_crypto.assert_train_only(
            (), [_row(d)], SPLIT, family="forward")) == "ROW_NOT_FORWARD"  # fmt: skip
    with pytest.raises(ValueError):
        hunt_crypto.assert_train_only((), [], SPLIT, family="holdout")


def test_a_path_into_the_holdout_store_refuses_symlinks_too(tmp_path: Path) -> None:
    store = tmp_path / SPLIT.holdout_root / "markets"
    store.mkdir(parents=True)
    (store / "a.parquet").write_bytes(b"x")
    train = tmp_path / SPLIT.train_root / "markets"
    train.mkdir(parents=True)
    (train / "ok.parquet").write_bytes(b"x")
    _train_ok([], [train / "ok.parquet"])  # control: a TRAIN path
    assert _code(lambda: _train_ok([], [store / "a.parquet"])) == "HOLDOUT_PATH"
    link = train / "link.parquet"
    link.symlink_to(store / "a.parquet")
    assert _code(lambda: _train_ok([], [link])) == "HOLDOUT_PATH"  # resolved, not named
    dirlink = tmp_path / "innocent"
    dirlink.symlink_to(tmp_path / SPLIT.holdout_root)
    assert _code(lambda: _train_ok([], [dirlink / "markets" / "a.parquet"])) == "HOLDOUT_PATH"


def test_a_path_under_a_renamed_store_refuses_given_the_data_base(tmp_path: Path) -> None:
    """With ``data_base`` the check is exact, beyond the name match."""
    (tmp_path / SPLIT.holdout_root).mkdir(parents=True)
    p = tmp_path / SPLIT.holdout_root / "x"
    assert _code(lambda: _train_ok([], [p], data_base=tmp_path)) == "HOLDOUT_PATH"


def _real_store(tmp_path: Path) -> tuple[Path, Path]:
    """A data base whose holdout root is a SYMLINK to a directory with an innocent name
    (``realpath`` of a path through the target never names the holdout root)."""
    base = tmp_path / "base"
    target = tmp_path / "elsewhere" / "store"
    (target / "markets").mkdir(parents=True)
    (target / "markets" / "a.parquet").write_bytes(b"x")
    (base / SPLIT.holdout_root).parent.mkdir(parents=True)
    (base / SPLIT.holdout_root).symlink_to(target, target_is_directory=True)
    return base, target


def test_a_path_through_a_symlinked_holdout_roots_target_refuses(tmp_path: Path) -> None:
    """The reviewer's case: the root is a symlink, the path names its target. The root is
    identified by identity (st_dev, st_ino), not by name."""
    base, target = _real_store(tmp_path)
    p = target / "markets" / "a.parquet"
    assert hcs.holdout_path_problem(p, SPLIT, data_base=base) is not None
    assert hcs.holdout_path_problem(target, SPLIT, data_base=base) is not None  # the root itself
    assert _code(lambda: _train_ok([], [p], data_base=base)) == "HOLDOUT_PATH"


def test_a_sibling_of_the_symlinked_roots_target_is_not_refused(tmp_path: Path) -> None:
    """Must-survive control: identity, not proximity."""
    base, target = _real_store(tmp_path)
    sib = target.parent / "train" / "a.parquet"
    sib.parent.mkdir()
    sib.write_bytes(b"x")
    assert hcs.holdout_path_problem(sib, SPLIT, data_base=base) is None
    assert hcs.holdout_path_problem(base / SPLIT.train_root / "x", SPLIT, data_base=base) is None


def _case_insensitive(d: Path) -> bool:
    probe = d / "CaseProbe"
    probe.write_text("x")
    try:
        return (d / "caseprobe").exists()
    finally:
        probe.unlink()


def test_a_case_variant_of_the_holdout_root_refuses(tmp_path: Path) -> None:
    if not _case_insensitive(tmp_path):
        pytest.skip("a case-sensitive filesystem: a case variant is another directory")
    base, target = _real_store(tmp_path)
    upper = Path(str(target).upper()) / "MARKETS" / "A.PARQUET"  # the same file on APFS
    assert upper.exists()
    assert hcs.holdout_path_problem(upper, SPLIT, data_base=base) is not None
    named = tmp_path / "DATA" / "CRYPTO_HOLDOUT" / "x"  # by name, case folded
    assert hcs.holdout_path_problem(named, SPLIT, data_base=tmp_path / "nowhere") is not None


def test_a_dotdot_path_into_the_holdout_root_refuses(tmp_path: Path) -> None:
    base, _ = _real_store(tmp_path)
    (base / SPLIT.train_root).mkdir(parents=True)
    p = base / SPLIT.train_root / ".." / SPLIT.holdout_root.name / "markets" / "a.parquet"
    assert hcs.holdout_path_problem(p, SPLIT, data_base=base) is not None


def test_a_relative_path_from_another_cwd_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, target = _real_store(tmp_path)
    monkeypatch.chdir(target)  # inside the root's target: "markets/a.parquet" is a holdout file
    assert hcs.holdout_path_problem("markets/a.parquet", SPLIT, data_base=base) is not None
    monkeypatch.chdir(target.parent)
    assert hcs.holdout_path_problem("store/markets/a.parquet", SPLIT, data_base=base) is not None


def test_the_data_base_defaults_to_the_repo_root() -> None:
    """Never None: an unwired caller is checked against the checkout's own root."""
    import inspect

    default = inspect.signature(hcs.holdout_path_problem).parameters["data_base"].default
    assert default == REPO and default is not None
    assert inspect.signature(hunt_crypto.assert_train_only).parameters["data_base"].default == REPO


def test_a_split_sha_mismatch_refuses() -> None:
    _train_ok([{**_row(SPLIT.train_end), "split_sha256": SPLIT.sha256}])
    assert _code(lambda: _train_ok([{**_row(SPLIT.train_end), "split_sha256": "0" * 64}])) == (
        "SPLIT_SHA_MISMATCH"
    )
    assert _code(lambda: _train_ok([], pinned_split_sha="0" * 64)) == "SPLIT_SHA_MISMATCH"
    _train_ok([], pinned_split_sha=SPLIT.sha256)


# ── (E) the allowlist, pinned against the toml and enforced over the tree ─────────


def test_the_split_toml_is_byte_frozen() -> None:
    """The running backfill stamps split_sha256 with these bytes: any edit goes red here."""
    data = (REPO / "configs/hunt/crypto_split.toml").read_bytes()
    assert hashlib.sha256(data).hexdigest() == FROZEN_SPLIT_SHA256
    assert SPLIT.sha256 == FROZEN_SPLIT_SHA256


#: The toml comment's reader phrases -> the code that IS that reader.
_READER_NAMES = {"backfill writer": "src/sibyl/research/crypto_backfill.py"}


def toml_readers(text: str) -> tuple[str, ...]:
    """The readers the toml's comment names ("Its readers are exactly the X and Y"), each
    mapped to a ``HOLDOUT_READERS`` entry: a phrase through :data:`_READER_NAMES`, a dotted
    ``module.function`` to ``src/sibyl/research/<module>.py::<function>``; the parser
    (``hunt_crypto_split``, which reads the key: the toml says it is the only parser) is the
    third entry, from the module's own file."""
    comment = " ".join(
        line.lstrip("#").strip() for line in text.splitlines() if line.lstrip().startswith("#")
    )
    m = re.search(r"Its readers are exactly the (.+?) and ([A-Za-z_][\w.]*\w)", comment)
    assert m is not None, "the toml no longer names its readers"
    out = [Path(hcs.__file__).resolve().relative_to(REPO).as_posix()]
    for phrase in m.groups():
        if phrase in _READER_NAMES:
            out.append(_READER_NAMES[phrase])
        else:
            module, _, fn = phrase.rpartition(".")
            assert module and fn, phrase
            out.append(f"src/sibyl/research/{module}.py::{fn}")
    return tuple(out)


def test_the_allowlist_is_the_tomls_reader_list() -> None:
    text = (REPO / "configs/hunt/crypto_split.toml").read_text()
    assert set(hcs.HOLDOUT_READERS) == set(toml_readers(text))
    assert len(hcs.HOLDOUT_READERS) == len(set(hcs.HOLDOUT_READERS)) == 3
    for entry in hcs.HOLDOUT_READERS:  # every entry names real code
        path, _, fn = entry.partition("::")
        tree = ast.parse((REPO / path).read_text())
        assert not fn or any(isinstance(n, ast.FunctionDef) and n.name == fn
                             for n in tree.body), entry  # fmt: skip


def test_the_toml_parser_sees_a_new_reader() -> None:
    """The parser's control: a comment naming another reader is another list."""
    text = "# Its readers are exactly the backfill writer and hunt_crypto.load_other\n"
    assert toml_readers(text)[-1] == "src/sibyl/research/hunt_crypto.py::load_other"


_NEEDLE_IDS = frozenset({_ROOT_NAME, "holdout" + "_manifest"})
_NEEDLE_TEXT = re.compile(r"crypto" + "_holdout|\\bholdout_(?:root|manifest)\\b")


def _docstring_ids(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    out.add(id(body[0].value))
    return out


def _fold_args(nodes: list[ast.expr]) -> list[str]:
    """Each node's folded text, ``""`` where it does not fold (a runtime value)."""
    return [_fold(n) or "" for n in nodes]


def _fold(node: ast.AST) -> str | None:
    """A string expression's constant text: a literal, ``a + b`` of foldable parts, an
    f-string's literal parts (and constant fields), ``"sep".join([literals])``, and (Fold 1)
    ``"tmpl" % args`` / ``"tmpl".format(...)`` on a literal template (each argument folded,
    ``""`` where it does not fold; a template that cannot take them stays as written)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _fold(node.left), _fold(node.right)
        return None if a is None or b is None else a + b
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        tmpl = _fold(node.left)
        if tmpl is None:
            return None
        r = node.right
        args: Any
        if isinstance(r, ast.Tuple):
            args = tuple(_fold_args(r.elts))
        elif isinstance(r, ast.Dict):
            args = {(_fold(k) if k is not None else ""): (_fold(v) or "")
                    for k, v in zip(r.keys, r.values, strict=True)}  # fmt: skip
        else:
            args = _fold(r) or ""
        try:
            return str(tmpl % args)
        except (TypeError, ValueError, KeyError):
            return tmpl
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format"):  # fmt: skip
        tmpl = _fold(node.func.value)
        if tmpl is None:
            return None
        pos = _fold_args(node.args)
        kws = {k.arg: (_fold(k.value) or "") for k in node.keywords if k.arg is not None}
        try:
            return tmpl.format(*pos, **kws)
        except (IndexError, KeyError, ValueError, AttributeError):
            return tmpl
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                parts.append(_fold(v.value) or "")
            else:
                parts.append(_fold(v) or "")
        return "".join(parts)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "join" and len(node.args) == 1
            and isinstance(node.args[0], ast.List | ast.Tuple)):  # fmt: skip
        sep = _fold(node.func.value)
        items = [_fold(e) for e in node.args[0].elts]
        if sep is not None and all(i is not None for i in items):
            return sep.join(i for i in items if i is not None)
    return None


_SPLIT_TYPE = "CryptoSplit"
_SPLIT_LOADER = "load_crypto_split"
#: Whole-object readers: each hands every field of a split (the holdout root among them)
#: to code that never names it.
_WHOLE_OBJECT_CALLS = frozenset({"vars", "asdict", "astuple", "getattr"})


def _names_split_type(annotation: ast.AST | None) -> bool:
    if annotation is None:
        return False
    for n in ast.walk(annotation):
        if isinstance(n, ast.Name) and n.id == _SPLIT_TYPE:
            return True
        if isinstance(n, ast.Attribute) and n.attr == _SPLIT_TYPE:
            return True
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and _SPLIT_TYPE in n.value:
            return True
    return False


def _is_split_load(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    return (isinstance(f, ast.Name) and f.id == _SPLIT_LOADER) or (
        isinstance(f, ast.Attribute) and f.attr == _SPLIT_LOADER
    )


def _split_names(tree: ast.AST) -> set[str]:
    """The names a module types as a CryptoSplit (flow-insensitive, module-wide): a
    parameter or an annotated target whose annotation names ``CryptoSplit``, and a name
    assigned ``load_crypto_split(...)``."""
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.arg) and _names_split_type(n.annotation):
            out.add(n.arg)
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            if _names_split_type(n.annotation) or (n.value is not None
                                                   and _is_split_load(n.value)):  # fmt: skip
                out.add(n.target.id)
        elif isinstance(n, ast.Assign) and _is_split_load(n.value):
            out.update(t.id for t in n.targets if isinstance(t, ast.Name))
    return out


def _whole_split_access(node: ast.AST, splits: set[str]) -> str | None:
    """``vars`` / ``dataclasses.asdict`` / ``astuple`` / ``getattr`` of, or ``.__dict__``
    on, a CryptoSplit-typed name or a ``load_crypto_split(...)`` result."""

    def is_split(e: ast.AST) -> bool:
        return (isinstance(e, ast.Name) and e.id in splits) or _is_split_load(e)

    if isinstance(node, ast.Attribute) and node.attr == "__dict__" and is_split(node.value):
        return "__dict__ of a CryptoSplit"
    if isinstance(node, ast.Call) and node.args and is_split(node.args[0]):
        f = node.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        if name in _WHOLE_OBJECT_CALLS:
            return f"{name}() of a CryptoSplit"
    return None


def holdout_references(source: str) -> list[tuple[int, str]]:
    """Every reference to the holdout root in ``source``: an identifier (a name, an
    attribute, an import alias, a keyword or parameter, a def) that IS ``holdout_root`` /
    ``holdout_manifest``, every string expression (folded, :func:`_fold`; docstrings
    excepted) whose text names ``crypto_holdout`` or either key, and (Fold 1) every
    whole-object read of a CryptoSplit (:func:`_whole_split_access`). Comments are not
    code. What a static scan cannot see is the PR's stated limit; the runtime guard
    (``hunt_crypto_split.holdout_path_problem``) is the backstop."""
    tree = ast.parse(source)
    docs = _docstring_ids(tree)
    splits = _split_names(tree)
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, ast.alias):
            names = [node.name.rsplit(".", 1)[-1], node.asname or ""]
        elif isinstance(node, ast.keyword):
            names = [node.arg or ""]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names = [node.name]
        for n in names:
            if n in _NEEDLE_IDS:
                out.append((getattr(node, "lineno", 0), f"name {n}"))
        if isinstance(node, ast.expr) and id(node) not in docs:
            text = _fold(node)
            if text is not None and _NEEDLE_TEXT.search(text):
                out.append((node.lineno, f"text {text!r}"))
            whole = _whole_split_access(node, splits)
            if whole is not None:
                out.append((node.lineno, whole))
    return out


def _allowed(rel: str, line: int, tree_cache: dict[str, ast.Module]) -> bool:
    for entry in hcs.HOLDOUT_READERS:
        path, _, fn = entry.partition("::")
        if path != rel:
            continue
        if not fn:
            return True
        tree = tree_cache.setdefault(rel, ast.parse((REPO / rel).read_text()))
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == fn:
                assert node.end_lineno is not None
                if node.lineno <= line <= node.end_lineno:
                    return True
    return False


def _py(*tops: str) -> list[Path]:
    return sorted(p for t in tops for p in (REPO / t).rglob("*.py") if "__pycache__" not in p.parts)


def test_no_code_outside_the_allowlist_names_the_holdout_root() -> None:
    cache: dict[str, ast.Module] = {}
    bad = []
    for p in _py("src", "scripts"):
        rel = p.relative_to(REPO).as_posix()
        for line, what in holdout_references(p.read_text(encoding="utf-8")):
            if not _allowed(rel, line, cache):
                bad.append(f"{rel}:{line} {what}")
    assert bad == []


def test_load_holdout_is_the_only_place_in_hunt_crypto_that_names_it() -> None:
    """Must-survive control: the reference IS there, inside load_holdout's body."""
    rel = "src/sibyl/research/hunt_crypto.py"
    refs = holdout_references((REPO / rel).read_text())
    assert refs and all(_allowed(rel, line, {}) for line, _ in refs)


#: The tests that may name the holdout root (each a synthetic fixture or a scan).
TESTS_NAMING_IT = frozenset({
    "tests/unit/research/test_hunt_crypto_holdout_firewall.py",
    "tests/unit/research/test_hunt_crypto_split.py",
    "tests/unit/scripts/test_crypto_backfill.py",
    "tests/unit/scripts/test_crypto_block_rho.py",
})  # fmt: skip


def test_only_the_listed_tests_name_the_holdout_root() -> None:
    namers = {p.relative_to(REPO).as_posix() for p in _py("tests")
              if holdout_references(p.read_text(encoding="utf-8"))}  # fmt: skip
    assert namers <= TESTS_NAMING_IT, sorted(namers - TESTS_NAMING_IT)


EVASIONS = {
    "attribute": "r = split.holdout_root\n",
    "manifest attribute": "m = split.holdout_manifest\n",
    "alias": "from sibyl.research.hunt_crypto_split import holdout_root as hr\n",
    "getattr string": "r = getattr(split, 'holdout_root')\n",
    "concatenated getattr": "r = getattr(split, 'holdout' + '_root')\n",
    "joined getattr": "r = getattr(split, '_'.join(['holdout', 'root']))\n",
    "f-string path": "p = f'{base}/data/crypto_holdout/{x}'\n",
    "f-string field": "p = f\"{'crypto_holdout'}/x\"\n",
    "os.path.join": "p = os.path.join('data', 'crypto_holdout')\n",
    "keyword": "f(holdout_root=1)\n",
    "parameter": "def f(holdout_root):\n    return 1\n",
    # Fold 1: % formatting and str.format on literals
    "percent getattr": "r = getattr(split, '%s_%s' % ('holdout', 'root'))\n",
    "percent single": "r = getattr(s, 'holdout_%s' % 'root')\n",
    "percent mapping": "r = getattr(s, '%(a)s_root' % {'a': 'holdout'})\n",
    "format getattr": "r = getattr(split, '{}_{}'.format('holdout', 'root'))\n",
    "format keywords": "r = getattr(s, '{a}_{b}'.format(a='holdout', b='manifest'))\n",
    "format path": "p = '{}/{}_{}'.format('data', 'crypto', 'holdout')\n",
    # Fold 1: whole-object access on a CryptoSplit
    "vars annotated": "def f(split: CryptoSplit):\n    return vars(split)\n",
    "vars loaded": "s = load_crypto_split()\nd = vars(s)\n",
    "vars of the call": "d = vars(hcs.load_crypto_split())\n",
    "asdict": "import dataclasses\ns = load_crypto_split()\nd = dataclasses.asdict(s)\n",
    "bare asdict": "from dataclasses import asdict\ndef f(x: CryptoSplit | None): return asdict(x)\n",
    "astuple": "from dataclasses import astuple\nt = astuple(load_crypto_split())\n",
    "getattr variable": "def f(split: 'CryptoSplit', k: str):\n    return getattr(split, k)\n",
    "dunder dict": "s: CryptoSplit = load_crypto_split()\nd = s.__dict__\n",
}


@pytest.mark.parametrize("form", sorted(EVASIONS))
def test_the_scan_flags_each_evasion_form(form: str) -> None:
    assert holdout_references(EVASIONS[form]), form


def test_the_scan_ignores_docstrings_comments_and_other_names() -> None:
    """Must-survive controls: prose is not a read, and the window record's own key
    (``holdout_manifest_sha``) is not the manifest's path."""
    src = ('"""Mentions crypto_holdout and holdout_root."""\n'
           "# split.holdout_root in a comment\n"
           "HOLDOUT_MANIFEST_SHA = 'holdout_manifest_sha'\n"
           "x = d.holdout_manifest_sha\n")  # fmt: skip
    assert holdout_references(src) == []


def test_whole_object_access_on_other_objects_is_not_flagged() -> None:
    """Must-survive controls: vars/asdict/getattr/__dict__ of anything that is not a
    CryptoSplit, and a split's other attributes, are not holdout references."""
    src = ("import dataclasses\n"
           "def f(row: dict, cfg: Config, split: CryptoSplit):\n"
           "    a = vars(row)\n"
           "    b = dataclasses.asdict(cfg)\n"
           "    c = getattr(cfg, 'name')\n"
           "    d = cfg.__dict__\n"
           "    return split.train_root, split.holdout_start, '%s-%s' % ('a', 'b')\n")  # fmt: skip
    assert holdout_references(src) == []


def test_a_new_file_naming_the_root_is_outside_the_allowlist() -> None:
    assert not _allowed("src/sibyl/research/new_reader.py", 1, {})
    assert not _allowed("src/sibyl/research/hunt_crypto.py", 1, {})  # outside load_holdout


def test_the_extract_refuses_a_range_reaching_before_the_forward_family() -> None:
    """``crypto_book_extract`` (a FORWARD reader of UTC date folders): 00:00Z is the
    previous ET evening, so the first UTC day it may read is forward_start + 1."""
    import importlib.util

    s = importlib.util.spec_from_file_location(
        "hunt_cbe", REPO / "scripts/hunt/crypto_book_extract.py"
    )
    assert s is not None and s.loader is not None
    mod = importlib.util.module_from_spec(s)
    s.loader.exec_module(mod)
    first = SPLIT.forward_start + timedelta(days=1)
    assert mod.forward_range_problem(first, first) is None
    assert mod.forward_range_problem(SPLIT.forward_start, first) is not None
    assert mod.forward_range_problem(date(2026, 8, 1), date(2026, 8, 2)) is not None
    assert mod.main(["--start", SPLIT.forward_start.isoformat(), "--end", first.isoformat(),
                     "--out", "/nonexistent/x.csv.gz"]) == 2  # fmt: skip
