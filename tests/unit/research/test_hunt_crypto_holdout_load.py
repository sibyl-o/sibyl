"""``hunt.validate`` takes the crypto holdout ONLY through ``hunt_crypto`` (PR #2758 Part B1).

A crypto validate's ``holdout`` must be a :class:`hunt_crypto.HoldoutReader` minted by
``hunt_crypto.holdout_reader``, whose one product is the :class:`hunt_crypto.HoldoutLoad`
that ``hunt_crypto.load_holdout`` mints. ``load_holdout`` runs only inside the look of its
charge (its step 0), so no HoldoutLoad can exist before the look: the PRE-look check is on
the reader (refused HOLDOUT_LOAD_REQUIRED, no transaction opened, no row written), and the
reader's product is re-checked INSIDE the look (a product load_holdout did not mint is the
look's one non-PASS bit, with no read record). Raw rows, a Book, a dict, a lambda, a
caller's own outcomes or read record, a hand-built HoldoutLoad / HoldoutReader
(HOLDOUT_LOAD_FORGED) and a copy of a minted reader all refuse. The weather path is
unchanged.

Every store here is the firewall test's SYNTHETIC tmp-dir store: no real store is read.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_crypto
from unit.research.test_hunt import _spec as _hunt_spec
from unit.research.test_hunt_crypto_holdout_firewall import (
    CARD,
    CHARGE_ID,
    REPO,
    WINDOW,
    _crypto_spec,
    _db,
    _load,
    _receipt,
    _refused,
    _run_spec,
    _store,
    buy_every_rung,
)


def _reader(db: Any, base: Path, spec: dict[str, Any], **kw: Any) -> hunt_crypto.HoldoutReader:
    args: dict[str, Any] = {"k_bands": 1, "cadence_s": 300, "spec": spec, "data_base": base}
    args.update(kw)
    charge = args.pop("charge", CHARGE_ID)
    return hunt_crypto.holdout_reader(WINDOW, charge, db, **args)


class _Spy:
    """Counts ``db.transaction()`` opens: a refusal BEFORE the look opens none."""

    def __init__(self, db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.n = 0
        real = db.transaction

        def counted() -> Any:
            self.n += 1
            return real()

        monkeypatch.setattr(db, "transaction", counted)


def _setup(tmp_path: Path) -> tuple[dict[str, Any], hunt.FreezeReceipt, Any, Any]:
    root = _store(tmp_path)
    spec = _crypto_spec()
    r = _receipt(spec)
    return spec, r, _db(root, fp=r.fingerprint), root


def _validate_rows(db: Any) -> list[dict[str, Any]]:
    return [x for x in db.rows if x["stage"] == hunt.STAGE_VALIDATE]


# ── the reader is accepted; its product is load_holdout's ─────────────────────────


def test_the_minted_reader_is_accepted_and_its_read_is_recorded(tmp_path: Path) -> None:
    spec, r, db, _ = _setup(tmp_path)
    hunt.validate(spec, CARD, buy_every_rung, r, holdout=_reader(db, tmp_path, spec), db=db)
    (row,) = _validate_rows(db)
    read = json.loads(row["reason_detail"])[hunt.HOLDOUT_READ]
    assert read is not None and read["window_id"] == WINDOW
    assert read["charge_verdict_id"] == CHARGE_ID


def test_run_spec_validates_crypto_through_the_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, r, db, _ = _setup(tmp_path)
    seen: list[Any] = []
    real = hunt.validate

    def spy(*a: Any, **kw: Any) -> Any:
        seen.append(kw)
        return real(*a, **kw)

    monkeypatch.setattr(hunt, "validate", spy)
    _run_spec()._validate_crypto(spec, CARD, buy_every_rung, r, db=db, window=WINDOW,
                                 data_base=tmp_path, k_bands=1, cadence_s=300)  # fmt: skip
    (kw,) = seen
    assert type(kw["holdout"]) is hunt_crypto.HoldoutReader
    assert kw.get("read_holdout_outcomes") is None and kw.get("read_source") is None
    (row,) = _validate_rows(db)
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_READ] is not None


def test_load_holdouts_product_is_minted(tmp_path: Path) -> None:
    spec, r, db, root = _setup(tmp_path)
    load = _load(_db(root), tmp_path)
    assert type(load) is hunt_crypto.HoldoutLoad
    assert hunt_crypto.is_minted(load)


# ── raw rows / anything else: refused BEFORE the look ─────────────────────────────


def _not_readers(tmp_path: Path, root: Path) -> dict[str, Any]:
    load = _load(_db(root), tmp_path)
    return {
        "a Book": load.view.book,
        "raw rows": [{"ticker": "KXBTC-26AUG1012-B80350", "result": "yes"}],
        "a dict": {"book": load.view.book, "outcomes": dict(load.view.outcomes)},
        "a lambda": lambda: load.view.book,
        "a HoldoutLoad": load,  # load_holdout's product, but made outside THIS look
        "None": None,
    }


@pytest.mark.parametrize("kind", ["a Book", "raw rows", "a dict", "a lambda", "a HoldoutLoad",
                                  "None"])  # fmt: skip
def test_anything_but_a_minted_reader_refuses_before_the_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    spec, r, db, root = _setup(tmp_path)
    holdout = _not_readers(tmp_path, root)[kind]
    before = list(db.rows)
    spy = _Spy(db, monkeypatch)
    _refused(lambda: hunt.validate(spec, CARD, buy_every_rung, r, holdout=holdout,
                                   read_holdout_outcomes=lambda: {}, read_source=dict, db=db),
             hunt_crypto.HOLDOUT_LOAD_REQUIRED)  # fmt: skip
    assert spy.n == 0 and db.rows == before


def test_raw_rows_without_outcomes_or_read_source_refuse_before_the_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, r, db, root = _setup(tmp_path)
    book = _load(_db(root), tmp_path).view.book
    spy = _Spy(db, monkeypatch)
    _refused(lambda: hunt.validate(spec, CARD, buy_every_rung, r, holdout=book, db=db),
             hunt_crypto.HOLDOUT_LOAD_REQUIRED)  # fmt: skip
    assert spy.n == 0


@pytest.mark.parametrize("extra", ["read_holdout_outcomes", "read_source"])
def test_a_caller_cannot_add_its_own_outcomes_or_read_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str
) -> None:
    spec, r, db, _ = _setup(tmp_path)
    reader = _reader(db, tmp_path, spec)
    spy = _Spy(db, monkeypatch)
    fn = (lambda: {}) if extra == "read_holdout_outcomes" else dict
    _refused(lambda: hunt.validate(spec, CARD, buy_every_rung, r, holdout=reader, db=db,
                                   **{extra: fn}),
             hunt_crypto.HOLDOUT_LOAD_REQUIRED)  # fmt: skip
    assert spy.n == 0


@pytest.mark.parametrize("which", ["charge", "db", "spec"])
def test_a_reader_for_another_look_refuses_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    spec, r, db, root = _setup(tmp_path)
    if which == "charge":
        reader = _reader(db, tmp_path, spec, charge=CHARGE_ID + 1)
    elif which == "db":
        reader = _reader(_db(root, fp=r.fingerprint), tmp_path, spec)
    else:
        reader = _reader(db, tmp_path, {**spec, "name": "another"})
    spy = _Spy(db, monkeypatch)
    _refused(lambda: hunt.validate(spec, CARD, buy_every_rung, r, holdout=reader, db=db),
             hunt_crypto.HOLDOUT_LOAD_REQUIRED)  # fmt: skip
    assert spy.n == 0


# ── forged: hand-built, copied, replaced ──────────────────────────────────────────


def test_a_hand_built_holdout_load_refuses(tmp_path: Path) -> None:
    _, _, _, root = _setup(tmp_path)
    load = _load(_db(root), tmp_path)
    _refused(lambda: hunt_crypto.HoldoutLoad(load.view, dict(load.read)),
             hunt_crypto.HOLDOUT_LOAD_FORGED)  # fmt: skip
    _refused(lambda: hunt_crypto.HoldoutLoad(load.view, dict(load.read), object()),
             hunt_crypto.HOLDOUT_LOAD_FORGED)  # fmt: skip


def test_a_hand_built_reader_refuses(tmp_path: Path) -> None:
    spec, _, db, _ = _setup(tmp_path)
    _refused(lambda: hunt_crypto.HoldoutReader(WINDOW, CHARGE_ID, db, spec, 1, 300, tmp_path),
             hunt_crypto.HOLDOUT_LOAD_FORGED)  # fmt: skip


@pytest.mark.parametrize("how", ["copy", "deepcopy", "replace"])
def test_a_copy_of_a_minted_reader_refuses_before_the_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    spec, r, db, _ = _setup(tmp_path)
    reader = _reader(db, tmp_path, spec)
    if how == "copy":
        forged = copy.copy(reader)
    elif how == "deepcopy":
        forged = copy.deepcopy(reader)
    else:
        forged = dataclasses.replace(reader)
    assert forged is not reader and not hunt_crypto.is_minted(forged)
    spy = _Spy(db, monkeypatch)
    _refused(lambda: hunt.validate(spec, CARD, buy_every_rung, r, holdout=forged, db=db),
             hunt_crypto.HOLDOUT_LOAD_REQUIRED)  # fmt: skip
    assert spy.n == 0


def test_a_subclass_reader_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec, r, db, _ = _setup(tmp_path)

    class Sub(hunt_crypto.HoldoutReader):
        pass

    real = _reader(db, tmp_path, spec)
    forged = object.__new__(Sub)
    for f in dataclasses.fields(real):
        object.__setattr__(forged, f.name, getattr(real, f.name))
    spy = _Spy(db, monkeypatch)
    _refused(lambda: hunt.validate(spec, CARD, buy_every_rung, r, holdout=forged, db=db),
             hunt_crypto.HOLDOUT_LOAD_REQUIRED)  # fmt: skip
    assert spy.n == 0


# ── inside the look: the product must be load_holdout's ───────────────────────────


@pytest.mark.parametrize("how", ["replace", "copy"])
def test_a_product_load_holdout_did_not_mint_is_the_one_bit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    spec, r, db, _ = _setup(tmp_path)
    real = hunt_crypto.load_holdout

    def forging(*a: Any, **kw: Any) -> Any:
        got = real(*a, **kw)
        return dataclasses.replace(got) if how == "replace" else copy.copy(got)

    monkeypatch.setattr(hunt_crypto, "load_holdout", forging)
    verdict = hunt.validate(spec, CARD, buy_every_rung, r, holdout=_reader(db, tmp_path, spec),
                            db=db)  # fmt: skip
    assert verdict.public() == {"pass": False}
    (row,) = _validate_rows(db)
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_READ] is None


def test_the_real_product_through_a_patched_name_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Must-survive control: a pass-through wrapper returning load_holdout's own product
    is accepted (the check is on the product, not on the function's identity)."""
    spec, r, db, _ = _setup(tmp_path)
    real = hunt_crypto.load_holdout
    monkeypatch.setattr(hunt_crypto, "load_holdout", lambda *a, **kw: real(*a, **kw))
    hunt.validate(spec, CARD, buy_every_rung, r, holdout=_reader(db, tmp_path, spec), db=db)
    (row,) = _validate_rows(db)
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_READ] is not None


def test_the_reader_loads_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec, r, db, _ = _setup(tmp_path)
    calls: list[int] = []
    real = hunt_crypto.load_holdout

    def counted(*a: Any, **kw: Any) -> Any:
        calls.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(hunt_crypto, "load_holdout", counted)
    hunt.validate(spec, CARD, buy_every_rung, r, holdout=_reader(db, tmp_path, spec), db=db)
    assert calls == [1]


# ── the weather path is unchanged ─────────────────────────────────────────────────


def test_weather_takes_a_book_and_its_outcomes_as_before(tmp_path: Path) -> None:
    """Must-survive control: a weather validate passes a Book and outcomes, no reader."""
    root = _store(tmp_path)
    spec = _hunt_spec(domain="weather")
    r = _receipt(spec)
    db = _db(root, fp=r.fingerprint, domain="weather")
    view = _load(_db(root), tmp_path).view
    hunt.validate(spec, CARD, buy_every_rung, r, holdout=view.book,
                  read_holdout_outcomes=lambda: view.outcomes, db=db)  # fmt: skip
    (row,) = _validate_rows(db)
    assert row["domain"] == "weather"
    assert hunt.HOLDOUT_READ not in json.loads(row["reason_detail"])


def test_weather_without_outcomes_refuses_before_the_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    spec = _hunt_spec(domain="weather")
    r = _receipt(spec)
    db = _db(root, fp=r.fingerprint, domain="weather")
    view = _load(_db(root), tmp_path).view
    spy = _Spy(db, monkeypatch)
    _refused(lambda: hunt.validate(spec, CARD, buy_every_rung, r, holdout=view.book, db=db),
             hunt.HOLDOUT_OUTCOMES_REQUIRED)  # fmt: skip
    assert spy.n == 0


# ── the mint is hunt_crypto's alone (a static scan) ───────────────────────────────

_MINT_IDS = frozenset({"_MINT", "_MINTED"})
_MINT_OWNER = "src/sibyl/research/hunt_crypto.py"


def mint_references(source: str) -> list[tuple[int, str]]:
    """Every identifier (name, attribute, import alias, keyword, parameter, def) that IS
    ``_MINT`` / ``_MINTED``, and every string constant whose text is one of them."""
    out: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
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
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names = [node.value]
        out += [(getattr(node, "lineno", 0), n) for n in names if n in _MINT_IDS]
    return out


def _code_files() -> list[str]:
    return sorted(p.relative_to(REPO).as_posix() for d in ("src", "scripts")
                  for p in (REPO / d).rglob("*.py"))  # fmt: skip


def test_no_code_outside_hunt_crypto_names_the_mint() -> None:
    bad = [f"{rel}:{line} {what}" for rel in _code_files() if rel != _MINT_OWNER
           for line, what in mint_references((REPO / rel).read_text())]  # fmt: skip
    assert bad == []


def test_hunt_crypto_is_where_the_mint_lives() -> None:
    """Must-survive control: the scan finds the mint in hunt_crypto.py."""
    assert {w for _, w in mint_references((REPO / _MINT_OWNER).read_text())} == set(_MINT_IDS)


@pytest.mark.parametrize("src", ["from sibyl.research.hunt_crypto import _MINT\n",
                                 "t = hunt_crypto._MINTED\n",
                                 "t = getattr(hunt_crypto, '_MINT')\n",
                                 "f(_MINT=1)\n"])  # fmt: skip
def test_the_mint_scan_flags_each_form(src: str) -> None:
    assert mint_references(src)


def test_the_mint_scan_ignores_other_names() -> None:
    """Must-survive control: ``_MINTS``, ``MINT``, prose."""
    assert mint_references("_MINTS = 1\nMINT = 2\ns = 'the _MINT token'\n") == []


def test_a_minted_holdout_load_alone_is_not_a_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """load_holdout's own product, passed with nothing else: still not the validate's
    holdout (it was made in ANOTHER look; only a reader loads inside this one)."""
    spec, r, db, root = _setup(tmp_path)
    load = _load(_db(root), tmp_path)
    assert hunt_crypto.is_minted(load)
    spy = _Spy(db, monkeypatch)
    _refused(lambda: hunt.validate(spec, CARD, buy_every_rung, r, holdout=load, db=db),
             hunt_crypto.HOLDOUT_LOAD_REQUIRED)  # fmt: skip
    assert spy.n == 0


# ── fold 2 (tau m4): the reader's product is ITS OWN load_holdout call's ─────────────────


def _failing_load(*_a: Any, **_kw: Any) -> Any:
    raise hunt.SpecRefused("HOLDOUT_TEST_FAIL: this look's own read fails")


def test_a_pre_seeded_cache_is_never_scored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A minted HoldoutLoad of ANOTHER look, planted in the reader's cache before the look:
    the reader never consults a cache it did not fill in this look, so the look's own
    (failing) read is the one bit and no read record is stored."""
    spec, r, db, root = _setup(tmp_path)
    foreign = _load(_db(root), tmp_path)
    assert hunt_crypto.is_minted(foreign)
    reader = _reader(db, tmp_path, spec)
    object.__setattr__(reader, "_loaded", [foreign])
    monkeypatch.setattr(hunt_crypto, "load_holdout", _failing_load)
    verdict = hunt.validate(spec, CARD, buy_every_rung, r, holdout=reader, db=db)
    assert verdict.public() == {"pass": False}
    (row,) = _validate_rows(db)
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_READ] is None


def test_a_product_minted_before_the_readers_call_is_the_one_bit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``load_holdout`` (patched) hands back a minted HoldoutLoad made BEFORE this call (a
    foreign look's): the reader's per-call stamp refuses it inside the look."""
    spec, r, db, root = _setup(tmp_path)
    foreign = _load(_db(root), tmp_path)
    monkeypatch.setattr(hunt_crypto, "load_holdout", lambda *a, **kw: foreign)
    verdict = hunt.validate(spec, CARD, buy_every_rung, r, holdout=_reader(db, tmp_path, spec),
                            db=db)  # fmt: skip
    assert verdict.public() == {"pass": False}
    (row,) = _validate_rows(db)
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_READ] is None


def test_a_product_for_another_charge_is_the_one_bit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A product minted DURING the call but read for another charge (its read record names
    it) is refused: the product must be the read of this reader's own arguments."""
    spec, r, db, root = _setup(tmp_path)
    real = hunt_crypto.load_holdout

    def other_charge(*a: Any, **kw: Any) -> Any:
        got = real(*a, **kw)
        got.read["charge_verdict_id"] = CHARGE_ID + 9  # the minted object, its record changed
        return got

    monkeypatch.setattr(hunt_crypto, "load_holdout", other_charge)
    verdict = hunt.validate(spec, CARD, buy_every_rung, r, holdout=_reader(db, tmp_path, spec),
                            db=db)  # fmt: skip
    assert verdict.public() == {"pass": False}
    (row,) = _validate_rows(db)
    assert json.loads(row["reason_detail"])[hunt.HOLDOUT_READ] is None
