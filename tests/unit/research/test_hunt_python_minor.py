"""The hunt's identities are stable only within one Python minor (#2721, tau 2026-10-27).

The rule identity (#2715) and the calibration cache key (#2713) hash ``ast.dump`` text,
which a Python minor upgrade may change. A forward look recomputes its fingerprint months
after the charge: under another minor it would find "no committed charge" or "the rule
changed since freeze" and strand the test, with nothing saying why. So:

(a) the minor is pinned: ``.python-version`` names it, both ``[tool.uv] environments``
    bound it, and the interpreter running the suite (CI's, gmk's) must be it;
(c) every charge row records ``python_minor``, and a forward look whose charge was
    written under another minor refuses PYTHON_MINOR_CHANGED before it reads anything.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

import pytest

from sibyl.research import hunt
from unit.research.test_hunt import REG, _Db, _dom, _freeze, _set_clock, no_sd_guard
from unit.research.test_hunt_forward_season import NO_WINDOW

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _clock_and_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_clock(monkeypatch, REG)
    no_sd_guard(monkeypatch)


@pytest.fixture()
def calibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


# ── (a) the pin ────────────────────────────────────────────────────────────────


def _pinned() -> str:
    return (REPO / ".python-version").read_text().strip()


def test_the_python_minor_is_pinned_and_is_the_one_running() -> None:
    """CI's interpreter (and gmk's, which runs the suite on deploy) is the pinned minor:
    an upgrade is a deliberate PR that moves the pin, never a silent runner change."""
    pin = _pinned()
    assert pin.count(".") == 1, f".python-version names a MINOR ({pin!r}), not a patch"
    assert f"{sys.version_info[0]}.{sys.version_info[1]}" == pin
    assert hunt.python_minor() == pin


def test_every_uv_environment_bounds_the_pinned_minor() -> None:
    """The lock resolves for the pinned minor only (``[tool.uv] environments``)."""
    pin = _pinned()
    major, minor = (int(x) for x in pin.split("."))
    envs = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["uv"]["environments"]
    assert envs
    for env in envs:
        assert f"python_version >= '{pin}'" in env, env
        assert f"python_version < '{major}.{minor + 1}'" in env, env


# ── (c) recorded on the charge, refused at the look ───────────────────────────


@pytest.mark.parametrize("kind", ["forward", "validate"])
def test_every_charge_records_the_python_minor(calibrated, kind: str) -> None:
    db = _Db(window=None) if kind == "forward" else _Db()
    _freeze(db, kind=kind, **({"card": NO_WINDOW} if kind == "forward" else {}))
    (charge,) = [r for r in db.hunt if r["stage"] in ("forward_charge", "validate_charge")]
    detail = json.loads(charge["reason_detail"])
    assert detail[hunt.PYTHON_MINOR] == hunt.python_minor() == _pinned()


def _forward_charged(calibrated_db: _Db) -> str:
    return _freeze(calibrated_db, kind="forward", card=NO_WINDOW).fingerprint


def test_a_look_under_another_minor_refuses_by_name(calibrated, monkeypatch) -> None:
    db = _Db(window=None)
    fp = _forward_charged(db)
    assert hunt.python_minor_problem(db, _dom(), fp) is None  # the same minor: no problem
    monkeypatch.setattr(hunt, "python_minor", lambda: "3.99")
    got = hunt.python_minor_problem(db, _dom(), fp)
    assert got is not None and got.startswith("PYTHON_MINOR_CHANGED:")
    assert f"under Python {_pinned()}" in got and "this is 3.99" in got


def test_no_minor_recorded_or_no_charge_is_not_this_refusal(calibrated, monkeypatch) -> None:
    """A charge written before the field (the dev canary's) and a fingerprint with no charge
    leave the look's own refusals to speak."""
    db = _Db(window=None)
    fp = _forward_charged(db)
    monkeypatch.setattr(hunt, "python_minor", lambda: "3.99")
    assert hunt.python_minor_problem(db, _dom(), "0" * 64) is None
    (charge,) = [r for r in db.hunt if r["stage"] == "forward_charge"]
    detail = json.loads(charge["reason_detail"])
    del detail[hunt.PYTHON_MINOR]
    charge["reason_detail"] = json.dumps(detail)
    assert hunt.python_minor_problem(db, _dom(), fp) is None
