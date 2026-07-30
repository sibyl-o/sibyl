"""Tests for the unit-scope drift audit's drop-in divergence detection.

On 2026-07-30 the audit filed ``sibyl-dx-paper-covered-call.service`` under
``safe_remove`` — user disabled+inactive, system enabled+active, which by its
model is dead weight. But the dormant USER copy held the only copy of
``alpaca-dx.conf``, the drop-in isolating that engine onto a separate broker
account after issue #1545. Following the advice would have deleted the isolation
config while the live copy carried on without it.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    mod = importlib.import_module("audit_unit_drift")
    return importlib.reload(mod)


@pytest.fixture
def mod():
    return _load_module()


def test_dropins_returns_basenames(mod, monkeypatch):
    monkeypatch.setattr(
        mod,
        "_query",
        lambda _cmd: (
            "/etc/systemd/system/x.service.d/alpaca-dx.conf "
            "/usr/lib/systemd/system/x.service.d/10-base.conf"
        ),
    )
    assert mod._dropins("sys", "x.service") == {"alpaca-dx.conf", "10-base.conf"}


def test_dropins_empty_when_none_configured(mod, monkeypatch):
    monkeypatch.setattr(mod, "_query", lambda _cmd: "")
    assert mod._dropins("user", "x.service") == set()


def test_dropins_queries_the_requested_scope(mod, monkeypatch):
    """A user-scope query must carry --user; a system query must not."""
    seen: list[list[str]] = []
    monkeypatch.setattr(mod, "_query", lambda cmd: seen.append(cmd) or "")

    mod._dropins("user", "x.service")
    mod._dropins("sys", "x.service")

    assert "--user" in seen[0]
    assert "--user" not in seen[1]


def _wire(mod, monkeypatch, *, states, user_dropins, sys_dropins, name="u.service"):
    """Drive the real ``categorize()`` over exactly one synthetic unit."""

    class _FakeUserDir:
        def is_dir(self):
            return True

        def glob(self, pattern):
            return [Path(name)] if pattern.endswith(".service") else []

    class _FakeSysDir:
        def __truediv__(self, other):
            return type("P", (), {"exists": lambda self: True})()

    monkeypatch.setattr(mod, "USER_DIR", _FakeUserDir())
    monkeypatch.setattr(mod, "SYS_DIR", _FakeSysDir())
    monkeypatch.setattr(mod, "_state", lambda scope, _n, kind: states[(scope, kind)])
    monkeypatch.setattr(
        mod, "_dropins", lambda scope, _n: user_dropins if scope == "user" else sys_dropins
    )
    return mod.categorize()


def _bucket_of(buckets, name="u.service"):
    return next(k for k, v in buckets.items() if any(e.get("name") == name for e in v))


SYSTEM_LIVE = {
    ("user", "enabled"): "disabled",
    ("user", "active"): "inactive",
    ("sys", "enabled"): "enabled",
    ("sys", "active"): "active",
}


def test_dormant_user_copy_holding_config_is_not_safe_to_remove(mod, monkeypatch):
    """The covered-call shape, run through the real categorize()."""
    buckets = _wire(
        mod,
        monkeypatch,
        states=SYSTEM_LIVE,
        user_dropins={"alpaca-dx.conf"},
        sys_dropins=set(),
    )
    assert _bucket_of(buckets) == "dropin_on_dormant_scope"
    entry = buckets["dropin_on_dormant_scope"][0]
    assert entry["orphaned_dropins"] == "alpaca-dx.conf"


def test_dormant_copy_with_no_extra_config_is_still_safe_to_remove(mod, monkeypatch):
    """The new bucket must not swallow the genuinely-dead-weight case."""
    buckets = _wire(mod, monkeypatch, states=SYSTEM_LIVE, user_dropins=set(), sys_dropins=set())
    assert _bucket_of(buckets) == "safe_remove"


def test_dropins_present_in_both_scopes_are_not_a_divergence(mod, monkeypatch):
    buckets = _wire(
        mod,
        monkeypatch,
        states=SYSTEM_LIVE,
        user_dropins={"a.conf"},
        sys_dropins={"a.conf"},
    )
    assert _bucket_of(buckets) == "safe_remove"


def test_divergence_is_detected_with_the_scopes_reversed(mod, monkeypatch):
    """User live, system dormant — the sibyl-paper-crypto shape.

    Found by this change: the dormant SYSTEM copy carried ``no-watchdog.conf``
    that the live user copy lacked. Benign in that instance (the live unit
    already had WatchdogUSec=0 by other means), which is why this bucket is for
    triage rather than automatic action.
    """
    buckets = _wire(
        mod,
        monkeypatch,
        states={
            ("user", "enabled"): "enabled",
            ("user", "active"): "active",
            ("sys", "enabled"): "disabled",
            ("sys", "active"): "inactive",
        },
        user_dropins=set(),
        sys_dropins={"no-watchdog.conf"},
    )
    assert _bucket_of(buckets) == "dropin_on_dormant_scope"
    assert buckets["dropin_on_dormant_scope"][0]["orphaned_dropins"] == "no-watchdog.conf"
