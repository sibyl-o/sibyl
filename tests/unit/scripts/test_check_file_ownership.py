"""Tests for the ownership sweep's post-fix verification.

The sweep failed nightly with "fix incomplete: 1 files still mis-owned after
chown" on a path that rotated run to run. The cause was not a stubborn file:
``chown -R`` fixed everything it saw, then a FULL-TREE rescan ran ~6 seconds
later and caught whatever a root-owned daemon had written in the meantime. 92 of
122 system-scope units run as root and several persist state by atomic
write-then-rename every few seconds, so the second scan was answering "did any
root process write anywhere recently?" rather than "did chown do its job?".
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_module():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    mod = importlib.import_module("check_file_ownership")
    return importlib.reload(mod)


@pytest.fixture
def mod():
    return _load_module()


def _owner_name() -> str:
    import pwd

    return pwd.getpwuid(os.getuid()).pw_name


def test_paths_we_own_are_not_reported(mod, tmp_path):
    p = tmp_path / "owned.txt"
    p.write_text("x")
    assert mod.still_mis_owned([p], _owner_name()) == []


def test_vanished_path_is_not_a_chown_failure(mod, tmp_path):
    """A transient temp file that disappeared mid-sweep must not count.

    This is the common case in the real failure: the paper traders write to a
    temp name and rename over it, so the path the first scan saw may simply not
    exist by the time the check runs.
    """
    gone = tmp_path / "vanished.txt"
    assert not gone.exists()
    assert mod.still_mis_owned([gone], _owner_name()) == []


def test_wrong_uid_is_still_reported(mod, tmp_path, monkeypatch):
    """The check must not become a no-op — a genuinely mis-owned path still fails."""
    import pwd

    p = tmp_path / "wrong.txt"
    p.write_text("x")

    real = pwd.getpwnam(_owner_name())
    impostor = type(real)(
        (
            real.pw_name,
            real.pw_passwd,
            real.pw_uid + 12345,
            real.pw_gid,
            real.pw_gecos,
            real.pw_dir,
            real.pw_shell,
        )
    )
    monkeypatch.setattr(mod.pwd, "getpwnam", lambda _name: impostor)

    assert mod.still_mis_owned([p], _owner_name()) == [p]


def test_unverifiable_owner_fails_CLOSED(mod, tmp_path):
    """ "Could not check" must never render as "checked OK".

    This function is the sweep's only verification step — the full-tree second
    scan that used to catch its mistakes is gone. Returning [] on an
    unresolvable owner made the caller log "fixed" and exit 0 having verified
    nothing.

    Reachable, not theoretical: `--owner 1000` makes `chown 1000:1000` succeed
    while `getpwnam("1000")` raises, and an NSS/LDAP hiccup does the same.
    """
    p = tmp_path / "f.txt"
    p.write_text("x")
    assert mod.still_mis_owned([p], "definitely-not-a-real-user-xyzzy") == [p]


def test_unstattable_path_fails_CLOSED(mod, tmp_path, monkeypatch):
    """A path we cannot stat is a path we cannot verify."""
    p = tmp_path / "f.txt"
    p.write_text("x")

    real_lstat = Path.lstat

    def _boom(self):
        if self == p:
            raise PermissionError(13, "Permission denied")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", _boom)
    assert mod.still_mis_owned([p], _owner_name()) == [p]


def test_describe_owner_reports_identity(mod, tmp_path):
    """Without this the offending path's identity was never written anywhere."""
    p = tmp_path / "f.txt"
    p.write_text("x")
    out = mod.describe_owner(p)
    assert "uid=" in out and "gid=" in out and "inode=" in out


def test_describe_owner_tolerates_a_missing_path(mod, tmp_path):
    out = mod.describe_owner(tmp_path / "nope")
    assert "unreadable" in out


def test_main_does_not_fail_on_a_concurrent_root_write(mod, tmp_path, monkeypatch):
    """The actual nightly failure, end to end.

    ``find_drift`` is stubbed to keep reporting drift — standing in for a
    root-owned daemon writing into the tree during the ~6-second window. The
    path chown was ASKED to fix is clean afterwards, so the run must succeed.

    Against the previous implementation this returns 1: it re-ran the full-tree
    ``find_drift`` and treated the unrelated write as a chown failure.
    """
    target = tmp_path / "targeted.txt"
    target.write_text("x")

    monkeypatch.setattr(mod, "find_drift", lambda _root, _owner: [target])
    monkeypatch.setattr(mod, "chown_sweep", lambda _root, _owner: True)
    monkeypatch.setattr(mod, "maybe_alert", lambda **_kw: None)
    # shells out to journalctl, which does not exist on the dev machine
    monkeypatch.setattr(mod, "likely_culprit_unit", lambda _p: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_file_ownership.py",
            "--fix",
            "--root",
            str(tmp_path),
            "--owner",
            _owner_name(),
        ],
    )

    assert mod.main() == 0


def test_chown_sweep_passes_h_for_symlinks(mod, monkeypatch):
    """``chown -R`` without ``-h`` cannot fix a root-owned symlink.

    ``find -not -user`` reports the link itself, but a chown without ``-h``
    retargets and leaves the link's own ownership alone — so it would be
    re-reported forever. None exist today; the flag keeps that true.
    """
    seen: dict[str, list[str]] = {}

    class _Proc:
        returncode = 0
        stderr = ""

    def _fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return _Proc()

    monkeypatch.setattr(mod.subprocess, "run", _fake_run)
    assert mod.chown_sweep(Path("/tmp/whatever"), "sibyl") is True
    assert "-hR" in seen["cmd"], f"expected -hR, got {seen['cmd']}"
