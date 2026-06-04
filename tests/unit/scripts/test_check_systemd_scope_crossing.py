"""Tests for scripts/check_systemd_scope_crossing.py.

The guard flags a ``deploy/systemd`` (system-scope) unit that names a
``deploy/systemd-user`` (user-scope) unit in a dependency directive — or the
reverse. Cross-manager references never resolve, so the dependency is silently
lost. These tests build small deploy trees in ``tmp_path`` to exercise both
directions, the no-op cases (same-scope / built-in references), and the
``# allow-cross-scope:`` exemption.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_systemd_scope_crossing.py"


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    mod = importlib.import_module("check_systemd_scope_crossing")
    return importlib.reload(mod)


def _write_deploy(tmp_path: Path, system: dict[str, str], user: dict[str, str]) -> Path:
    """Build a ``deploy/`` tree with the given system/user unit files."""
    deploy = tmp_path / "deploy"
    sysd = deploy / "systemd"
    usr = deploy / "systemd-user"
    sysd.mkdir(parents=True)
    usr.mkdir(parents=True)
    for name, text in system.items():
        (sysd / name).write_text(text, encoding="utf-8")
    for name, text in user.items():
        (usr / name).write_text(text, encoding="utf-8")
    return deploy


def test_parse_unit_references_splits_lists_and_flags_exemptions():
    mod = _load_module()
    text = (
        "[Unit]\n"
        "After=a.service b.service\n"
        "# allow-cross-scope: deliberate\n"
        "Wants=c.service\n"
        "Description=not a dependency\n"
    )
    refs = mod.parse_unit_references(text)
    assert (2, "After", "a.service", False) in refs
    assert (2, "After", "b.service", False) in refs
    # Wants= is exempted by the comment directly above it.
    assert (4, "Wants", "c.service", True) in refs
    # Description is not a dependency directive.
    assert all(d != "Description" for _, d, _, _ in refs)


def test_system_referencing_user_is_flagged(tmp_path):
    mod = _load_module()
    deploy = _write_deploy(
        tmp_path,
        system={"app.service": "[Unit]\nAfter=helper.service\n"},
        user={"helper.service": "[Unit]\n"},
    )
    violations = mod.scan(deploy)
    assert len(violations) == 1
    assert "system-scope unit references user-scope" in violations[0]
    assert "app.service" in violations[0]
    assert "helper.service" in violations[0]


def test_user_referencing_system_is_flagged(tmp_path):
    mod = _load_module()
    deploy = _write_deploy(
        tmp_path,
        system={"gateway.service": "[Unit]\n"},
        user={"app.service": "[Unit]\nRequires=gateway.service\n"},
    )
    violations = mod.scan(deploy)
    assert len(violations) == 1
    assert "user-scope unit references system-scope" in violations[0]
    assert "Requires=gateway.service" in violations[0]


def test_same_scope_reference_is_clean(tmp_path):
    mod = _load_module()
    deploy = _write_deploy(
        tmp_path,
        system={
            "app.service": "[Unit]\nAfter=helper.service\n",
            "helper.service": "[Unit]\n",
        },
        user={},
    )
    assert mod.scan(deploy) == []


def test_builtin_target_reference_is_ignored(tmp_path):
    mod = _load_module()
    deploy = _write_deploy(
        tmp_path,
        # network-online.target is not tracked in either repo dir → host-provided.
        system={"app.service": "[Unit]\nAfter=network-online.target\nWantedBy=multi-user.target\n"},
        user={},
    )
    assert mod.scan(deploy) == []


def test_exemption_comment_suppresses_crossing(tmp_path):
    mod = _load_module()
    deploy = _write_deploy(
        tmp_path,
        system={
            "app.service": (
                "[Unit]\n# allow-cross-scope: shared JSON producer\nAfter=helper.service\n"
            )
        },
        user={"helper.service": "[Unit]\n"},
    )
    assert mod.scan(deploy) == []


def test_unit_present_in_both_scopes_is_not_a_crossing(tmp_path):
    mod = _load_module()
    deploy = _write_deploy(
        tmp_path,
        system={
            "app.service": "[Unit]\nAfter=shared.service\n",
            "shared.service": "[Unit]\n",
        },
        user={"shared.service": "[Unit]\n"},
    )
    # The reference resolves within the system scope, so no crossing.
    assert mod.scan(deploy) == []


def test_main_returns_nonzero_on_crossing(tmp_path, monkeypatch):
    mod = _load_module()
    _write_deploy(
        tmp_path,
        system={"app.service": "[Unit]\nAfter=helper.service\n"},
        user={"helper.service": "[Unit]\n"},
    )
    monkeypatch.setattr(mod.Path, "resolve", lambda self: self, raising=False)
    # Point the module's repo_root resolution at tmp_path by patching __file__.
    monkeypatch.setattr(mod, "__file__", str(tmp_path / "scripts" / "x.py"))
    assert mod.main([]) == 1


def test_main_clean_tree_returns_zero(tmp_path, monkeypatch):
    mod = _load_module()
    _write_deploy(
        tmp_path,
        system={"app.service": "[Unit]\nAfter=network.target\n"},
        user={},
    )
    monkeypatch.setattr(mod.Path, "resolve", lambda self: self, raising=False)
    monkeypatch.setattr(mod, "__file__", str(tmp_path / "scripts" / "x.py"))
    assert mod.main([]) == 0


def test_real_repo_runs_end_to_end():
    """Smoke test: the guard runs against the live deploy/ tree without crashing."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode in (0, 1), result.stdout + "\n" + result.stderr
    assert "check-systemd-scope-crossing" in (result.stdout + result.stderr)
