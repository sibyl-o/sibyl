"""The crypto hunt's TRAIN/HOLDOUT split parser (``sibyl.research.hunt_crypto_split``): the
committed ``configs/hunt/crypto_split.toml`` pinned, every fail-closed case, route() and
in_holdout() at each boundary day, the manifest line and its strict reader, and the static
allowlist of the files that may name the holdout root."""

from __future__ import annotations

import hashlib
import json
from dataclasses import FrozenInstanceError
from datetime import date, timedelta
from pathlib import Path

import pytest

from sibyl.research import hunt_crypto_split as hcs

_REPO = Path(__file__).resolve().parents[3]
_HOLDOUT_NAME = "holdout" + "_root"  # this test names it; it scans src/ and scripts/ only

GOOD = {
    "train_start": "2026-01-01",
    "train_end": "2026-01-10",
    "holdout_start": "2026-01-11",
    "holdout_end": "2026-01-20",
    "forward_start": "2026-01-21",
    "excluded_holdout_days": ["2026-01-15"],
    "train_root": "data/train",
    _HOLDOUT_NAME: "data/hold",
    "forward_backfill_root": "data/fwd",
    "holdout_manifest": "MANIFEST.jsonl",
    "series": ["KXBTC", "KXETH"],
}


def _toml_value(v: object) -> str:
    if isinstance(v, list):
        return "[" + ", ".join(json.dumps(x) for x in v) + "]"
    return json.dumps(v)


def write(tmp_path: Path, **over: object) -> Path:
    """GOOD with ``over`` applied; a value of None drops the key."""
    doc = {**GOOD, **over}
    text = "".join(f"{k} = {_toml_value(v)}\n" for k, v in doc.items() if v is not None)
    p = tmp_path / "split.toml"
    p.write_text(text)
    return p


# ── the committed split ────────────────────────────────────────────────────────────────────


def test_the_committed_split_parses_to_the_pre_registered_values() -> None:
    s = hcs.load_crypto_split()
    assert hcs.DEFAULT_SPLIT_PATH == _REPO / "configs" / "hunt" / "crypto_split.toml"
    assert (s.holdout_start, s.holdout_end) == (date(2026, 6, 22), date(2026, 10, 19))
    assert (s.train_start, s.train_end) == (date(2024, 10, 25), date(2026, 6, 21))
    assert s.forward_start == date(2026, 10, 20)
    assert s.excluded_holdout_days == frozenset({date(2026, 7, 15)})
    assert s.train_root == Path("data/crypto_backfill")
    assert getattr(s, _HOLDOUT_NAME) == Path("data/crypto_holdout")
    assert s.forward_backfill_root == Path("data/crypto_forward_backfill")
    assert s.holdout_manifest == "MANIFEST.jsonl"
    assert s.series == ("KXBTC", "KXETH")
    assert s.sha256 == hashlib.sha256(hcs.DEFAULT_SPLIT_PATH.read_bytes()).hexdigest()
    assert (s.holdout_end - s.holdout_start).days + 1 == 120  # H
    with pytest.raises(FrozenInstanceError):
        s.train_end = date(2026, 6, 22)  # type: ignore[misc]


def test_the_committed_split_routes_its_boundary_days() -> None:
    s = hcs.load_crypto_split()
    one = timedelta(days=1)
    with pytest.raises(hcs.CryptoSplitError):
        s.route(s.train_start - one)
    assert s.route(s.train_start) == s.route(s.train_end) == hcs.ROUTE_TRAIN
    assert s.route(s.holdout_start) == s.route(s.holdout_end) == hcs.ROUTE_HOLDOUT
    assert s.route(date(2026, 7, 15)) == hcs.ROUTE_HOLDOUT  # excluded: holdout, never train
    assert s.route(s.forward_start) == s.route(date(2027, 1, 1)) == hcs.ROUTE_FORWARD


# ── route() and in_holdout() at each boundary ─────────────────────────────────────────────


@pytest.mark.parametrize(("d", "route", "held"), [
    ("2026-01-01", "train", False), ("2026-01-10", "train", False),
    ("2026-01-11", "holdout", True), ("2026-01-15", "holdout", True),
    ("2026-01-20", "holdout", True), ("2026-01-21", "forward", False),
    ("2026-03-01", "forward", False),
])  # fmt: skip
def test_route_and_in_holdout_at_each_boundary(tmp_path: Path, d: str, route: str,
                                               held: bool) -> None:  # fmt: skip
    s = hcs.load_crypto_split(write(tmp_path))
    assert s.route(date.fromisoformat(d)) == route
    assert s.in_holdout(date.fromisoformat(d)) is held


def test_a_day_before_train_start_has_no_route(tmp_path: Path) -> None:
    s = hcs.load_crypto_split(write(tmp_path))
    with pytest.raises(hcs.CryptoSplitError, match="before the split's train_start"):
        s.route(date(2025, 12, 31))
    assert not s.in_holdout(date(2025, 12, 31))


def test_the_good_split_loads(tmp_path: Path) -> None:
    p = write(tmp_path)
    s = hcs.load_crypto_split(p)
    assert s.excluded_holdout_days == frozenset({date(2026, 1, 15)})
    assert s.train_root == Path("data/train") and not s.train_root.is_absolute()
    assert s.sha256 == hashlib.sha256(p.read_bytes()).hexdigest()


# ── fail closed ────────────────────────────────────────────────────────────────────────────


def test_a_missing_file_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(hcs.CryptoSplitError, match="cannot read"):
        hcs.load_crypto_split(tmp_path / "absent.toml")


def test_a_file_that_is_not_toml_fails_closed(tmp_path: Path) -> None:
    p = tmp_path / "split.toml"
    p.write_text("train_start = [unterminated\n")
    with pytest.raises(hcs.CryptoSplitError, match="not TOML"):
        hcs.load_crypto_split(p)


@pytest.mark.parametrize("key", sorted(GOOD))
def test_every_missing_key_fails_closed(tmp_path: Path, key: str) -> None:
    with pytest.raises(hcs.CryptoSplitError):
        hcs.load_crypto_split(write(tmp_path, **{key: None}))


@pytest.mark.parametrize("key", ["train_start", "train_end", "holdout_start", "holdout_end",
                                 "forward_start"])  # fmt: skip
@pytest.mark.parametrize("bad", ["2026-13-01", "2026-01-32", "yesterday", "", 20260101])
def test_an_unparsable_date_fails_closed(tmp_path: Path, key: str, bad: object) -> None:
    with pytest.raises(hcs.CryptoSplitError):
        hcs.load_crypto_split(write(tmp_path, **{key: bad}))


@pytest.mark.parametrize("bad", [["2026-02-30"], ["soon"], "2026-01-15", [20260115]])
def test_an_unparsable_excluded_day_fails_closed(tmp_path: Path, bad: object) -> None:
    with pytest.raises(hcs.CryptoSplitError):
        hcs.load_crypto_split(write(tmp_path, excluded_holdout_days=bad))


@pytest.mark.parametrize("key", ["train_root", _HOLDOUT_NAME, "forward_backfill_root"])
@pytest.mark.parametrize("bad", ["/data/x", "../x", "data/../x", "data/..", "", "\\x"])
def test_an_absolute_or_escaping_root_fails_closed(tmp_path: Path, key: str, bad: str) -> None:
    with pytest.raises(hcs.CryptoSplitError):
        hcs.load_crypto_split(write(tmp_path, **{key: bad}))


@pytest.mark.parametrize("key", ["train_root", _HOLDOUT_NAME, "forward_backfill_root"])
def test_a_relative_root_with_dots_in_names_is_fine(tmp_path: Path, key: str) -> None:
    s = hcs.load_crypto_split(write(tmp_path, **{key: "data/x.y/..z"}))
    assert str(getattr(s, key)) == "data/x.y/..z"


@pytest.mark.parametrize(("day", "ok"), [
    ("2026-01-10", False),  # the last train day: outside
    ("2026-01-11", True),  # the first holdout day
    ("2026-01-20", True),  # the last holdout day
    ("2026-01-21", False),  # forward_start: outside
])  # fmt: skip
def test_an_excluded_day_must_be_inside_the_holdout(tmp_path: Path, day: str, ok: bool) -> None:
    p = write(tmp_path, excluded_holdout_days=[day])
    if ok:
        assert hcs.load_crypto_split(p).excluded_holdout_days == {date.fromisoformat(day)}
    else:
        with pytest.raises(hcs.CryptoSplitError, match="outside the holdout"):
            hcs.load_crypto_split(p)


@pytest.mark.parametrize(("over", "ok"), [
    # train_start <= train_end (equal is fine, one past is not)
    ({"train_start": "2026-01-10"}, True),
    ({"train_start": "2026-01-11"}, False),
    # train_end + 1 == holdout_start (a gap or an overlap fails)
    ({"train_end": "2026-01-09"}, False),
    ({"train_end": "2026-01-11"}, False),
    ({"holdout_start": "2026-01-12"}, False),
    ({"holdout_start": "2026-01-10"}, False),
    # holdout_start <= holdout_end (a one-day holdout is fine)
    ({"holdout_end": "2026-01-11", "forward_start": "2026-01-12",
      "excluded_holdout_days": []}, True),
    ({"holdout_end": "2026-01-10", "forward_start": "2026-01-11",
      "excluded_holdout_days": []}, False),
    # holdout_end + 1 == forward_start
    ({"forward_start": "2026-01-22"}, False),
    ({"forward_start": "2026-01-20"}, False),
])  # fmt: skip
def test_ranges_must_be_ordered_and_contiguous(tmp_path: Path, over: dict, ok: bool) -> None:
    p = write(tmp_path, **over)
    if ok:
        hcs.load_crypto_split(p)
    else:
        with pytest.raises(hcs.CryptoSplitError):
            hcs.load_crypto_split(p)


@pytest.mark.parametrize("bad", [[], "KXBTC", [""], [1]])
def test_series_must_be_a_list_of_names(tmp_path: Path, bad: object) -> None:
    with pytest.raises(hcs.CryptoSplitError):
        hcs.load_crypto_split(write(tmp_path, series=bad))


# ── the manifest ───────────────────────────────────────────────────────────────────────────


def _line(path: str, data: bytes = b"x", event: str = "KXBTC-26JUL0117") -> str:
    return hcs.manifest_line(path, data, event, "2026-07-01T21:00:00Z")


def test_a_manifest_line_is_canonical_json() -> None:
    line = hcs.manifest_line("markets/KXBTC/E.parquet", b"abc", "KXBTC-26JUL0117",
                             "2026-07-01T21:00:00Z")  # fmt: skip
    sha = hashlib.sha256(b"abc").hexdigest()
    assert line == (f'{{"close_ts":"2026-07-01T21:00:00Z","event_ticker":"KXBTC-26JUL0117",'
                    f'"path":"markets/KXBTC/E.parquet","sha256":"{sha}"}}')  # fmt: skip
    assert "\n" not in line and " " not in line


def test_parse_manifest_round_trips() -> None:
    lines = [_line("candles/KXBTC/a.parquet", b"1"), _line("markets/KXBTC/a.parquet", b"2")]
    got = hcs.parse_manifest("\n".join(lines) + "\n")
    assert [e.path for e in got] == ["candles/KXBTC/a.parquet", "markets/KXBTC/a.parquet"]
    assert got[1].sha256 == hashlib.sha256(b"2").hexdigest()
    assert got[0] == hcs.ManifestEntry("candles/KXBTC/a.parquet", hashlib.sha256(b"1").hexdigest(),
                                       "KXBTC-26JUL0117", "2026-07-01T21:00:00Z")  # fmt: skip
    assert hcs.parse_manifest("") == []


def _rec(**over: object) -> str:
    rec = json.loads(_line("markets/a.parquet"))
    rec.update(over)
    return json.dumps({k: v for k, v in rec.items() if v is not None}, sort_keys=True)


@pytest.mark.parametrize("text", [
    "not json",
    "[1, 2]",
    _rec(path=None),  # a missing key
    _rec(extra="x"),  # an extra key
    _rec(result="yes"),  # an outcome field is an extra key
    _rec(close_ts=5),  # a non-string value
    _rec(path="/abs/a.parquet"),
    _rec(path="../a.parquet"),
    _rec(path="markets/../../a.parquet"),
    _rec(sha256="A" * 64),  # upper case
    _rec(sha256="a" * 63),
    _rec(sha256="a" * 65),
    _rec(sha256="g" * 64),
])  # fmt: skip
def test_parse_manifest_fails_closed_on_a_bad_line(text: str) -> None:
    with pytest.raises(hcs.CryptoSplitError):
        hcs.parse_manifest(text + "\n")


def test_parse_manifest_refuses_unsorted_and_duplicate_paths() -> None:
    a, b = _line("candles/a.parquet"), _line("markets/a.parquet")
    hcs.parse_manifest(f"{a}\n{b}\n")  # the control: sorted, distinct
    with pytest.raises(hcs.CryptoSplitError, match="not sorted"):
        hcs.parse_manifest(f"{b}\n{a}\n")
    with pytest.raises(hcs.CryptoSplitError, match="duplicate"):
        hcs.parse_manifest(f"{a}\n{a}\n")


# ── the static allowlist ───────────────────────────────────────────────────────────────────

#: The ONLY files under src/ and scripts/ that may name the holdout root: the files of
#: ``hunt_crypto_split.HOLDOUT_READERS`` (the parser, the backfill writer and, since step 1b,
#: hunt_crypto.py for load_holdout; that test file scopes hunt_crypto.py to load_holdout's
#: body: tests/unit/research/test_hunt_crypto_holdout_firewall.py).
HOLDOUT_ROOT_ALLOWLIST = frozenset(e.partition("::")[0] for e in hcs.HOLDOUT_READERS)


def holdout_root_namers(repo: Path) -> set[str]:
    needle = _HOLDOUT_NAME.encode()
    out: set[str] = set()
    for top in ("src", "scripts"):
        for p in (repo / top).rglob("*"):
            if "__pycache__" in p.parts or not p.is_file():
                continue
            if needle in p.read_bytes():
                out.add(p.relative_to(repo).as_posix())
    return out


def test_only_the_allowlisted_files_name_the_holdout_root() -> None:
    assert HOLDOUT_ROOT_ALLOWLIST == {
        "src/sibyl/research/hunt_crypto_split.py",
        "src/sibyl/research/crypto_backfill.py",
        "src/sibyl/research/hunt_crypto.py",
    }
    namers = holdout_root_namers(_REPO)
    assert namers == HOLDOUT_ROOT_ALLOWLIST, sorted(namers ^ HOLDOUT_ROOT_ALLOWLIST)
    assert "scripts/crypto_backfill.py" not in namers  # it passes the split through


def test_the_allowlist_scan_sees_a_new_namer(tmp_path: Path) -> None:
    """The scan's control: a file naming it outside the allowlist is found."""
    (tmp_path / "src").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "x.py").write_text(f"root = split.{_HOLDOUT_NAME}\n")
    (tmp_path / "src" / "y.md").write_text("nothing here\n")
    assert holdout_root_namers(tmp_path) == {"scripts/x.py"}
