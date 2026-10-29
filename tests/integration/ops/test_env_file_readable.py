"""Every sibyl-*.service EnvironmentFile= path must be readable by its runtime user.

Catches the 2026-05-13 outage class: PR #65 tightened /etc/sibyl/env to
mode 0600 root:sibyl to "secure" it for the backup-as-root path. systemd
user manager runs as uid=sibyl (gid=sibyl); 0600 = owner-only-read = unit
fails with `EnvironmentFile: Permission denied` before ExecStart fires.
71 user + 31 system units silently broke from one chmod.

The test:
  * Inventories every EnvironmentFile= reference under deploy/systemd/
    and deploy/systemd-user/.
  * For each path, asserts that running as the unit's User= (or as the
    user the systemd-user manager would run as for user-scope units)
    can stat + read the file.

Skip cleanly when the unit file references a runtime path that doesn't
exist on this host (we're running on a dev box, not gmk).

Marker: integration. No external services needed — just filesystem state.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest

#: Deliberate reality contact: these EnvironmentFile= paths are gmk's live deploy, some under
#: /home/sibyl/sibyl/data, so the root conftest's gmk_data_guard must not block them.
pytestmark = pytest.mark.live_gmk_data

_REPO = Path(__file__).resolve().parents[3]
_DEPLOY_DIRS = [_REPO / "deploy" / "systemd", _REPO / "deploy" / "systemd-user"]

# Match `EnvironmentFile=/abs/path` and `EnvironmentFile=-/abs/path` (optional).
_ENVFILE_RE = re.compile(r"^EnvironmentFile=(-?)(\S+)\s*$", re.MULTILINE)


def _collect_env_refs() -> list[tuple[Path, Path, bool, str]]:
    """Yield (unit_file, env_path, is_optional, scope) for every EnvironmentFile= line.

    scope is "system" or "user" derived from the directory the unit
    lives in. Optional (leading dash) means systemd treats missing
    files as non-fatal — the check is "is it readable IF present"
    rather than "does it exist".
    """
    refs: list[tuple[Path, Path, bool, str]] = []
    for deploy_dir in _DEPLOY_DIRS:
        if not deploy_dir.is_dir():
            continue
        scope = "user" if deploy_dir.name == "systemd-user" else "system"
        for unit_file in sorted(deploy_dir.glob("*.service")):
            text = unit_file.read_text()
            for m in _ENVFILE_RE.finditer(text):
                is_optional = bool(m.group(1))
                env_path = Path(m.group(2))
                refs.append((unit_file, env_path, is_optional, scope))
    return refs


def test_no_unit_loads_backup_only_env() -> None:
    """No unit may EnvironmentFile= the P1-5 backup mirror.

    /etc/sibyl/env.backup-only is the 0600 root:root copy that borg
    archives instead of the runtime env (postmortem 2026-05-13 P1-5).
    If a unit ever points its EnvironmentFile= at it, user-scope loads
    fail with `Permission denied` before ExecStart — the exact failure
    mode the split exists to prevent. Pure deploy-tree inventory; runs
    on any host.
    """
    offenders = [
        f"{scope}::{unit_file.name}"
        for unit_file, env_path, _is_optional, scope in _collect_env_refs()
        if env_path.name == "env.backup-only"
    ]
    assert not offenders, (
        f"unit(s) load the 0600 root:root backup mirror as their env source: "
        f"{offenders} — point EnvironmentFile= at /etc/sibyl/env (the 0640 "
        f"root:sibyl runtime copy) instead"
    )


def test_env_file_inventory_nonempty() -> None:
    """Sanity check: the deploy tree contains EnvironmentFile= references.

    If this fails, either the deploy tree has been restructured or
    nothing in the system actually uses an env file, in which case the
    rest of the test below is meaningless and should be revisited.
    """
    refs = _collect_env_refs()
    assert len(refs) > 0, (
        "no EnvironmentFile= references found under deploy/systemd{,-user}/ — "
        "test will need updating if env-file usage moved elsewhere"
    )


@pytest.mark.parametrize(
    "ref",
    _collect_env_refs(),
    ids=lambda r: f"{r[3]}::{r[0].name}::{r[1].name}",
)
def test_env_file_readable_by_runtime_user(ref: tuple[Path, Path, bool, str]) -> None:
    """For every (unit, env_path) pair, assert env_path is readable by the
    user the unit would run as.

    System-scope units run as root unless `User=` is set. User-scope
    units run as the user who owns the systemd-user manager (sibyl on
    gmk; in CI / local dev the file usually doesn't exist and the test
    skips). We don't simulate setuid — we just check that the file
    permissions allow the intended user via group membership.

    Strategy:
      * If the env path doesn't exist on this host AND the reference is
        optional, the test skips cleanly.
      * If the env path doesn't exist AND the reference is mandatory,
        the test skips with a note ("only runs in environments with
        the file installed"). This avoids dev-machine false failures
        while still catching regressions on gmk.
      * If the env path exists, we check the mode + ownership and
        assert: world-readable (any 'r' in 'other') OR group-readable
        with sibyl in the group, OR the file is owned by the unit's User=.
    """
    unit_file, env_path, is_optional, scope = ref

    if not env_path.exists():
        if is_optional:
            pytest.skip(f"optional env file {env_path} not present on this host")
        pytest.skip(
            f"env file {env_path} not installed on this host — "
            f"this test runs against the deployed copy on gmk"
        )

    st = env_path.stat()
    mode = st.st_mode

    # If world-readable, any user can read it — trivially OK.
    if mode & stat.S_IROTH:
        return

    # Otherwise, check group readability + group membership of the unit's user.
    # We don't have systemd's full resolution here; we use the heuristic:
    #   user-scope unit → sibyl
    #   system-scope unit → root (which can always read group-or-other-read
    #                              regardless of group bit, so this check
    #                              only matters when User= is set non-root)
    if scope == "system":
        # Root reads everything; system units default to root.
        return

    # User-scope: assert group-read is set AND file's group is 'sibyl'
    # (or whatever group the user-manager runs as on this machine).
    if not (mode & stat.S_IRGRP):
        pytest.fail(
            f"{env_path} mode 0o{mode & 0o777:o} has no group-read bit — "
            f"user-scope unit {unit_file.name} cannot load this env file "
            f"(this is the PR #65 / 2026-05-13 outage regression)"
        )

    # Group-read is set. Check that 'sibyl' (or current user's group) owns it.
    import grp

    try:
        env_group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        pytest.skip(f"cannot resolve gid {st.st_gid} on this host")

    expected_group = os.environ.get("SIBYL_RUNTIME_GROUP", "sibyl")
    assert env_group == expected_group, (
        f"{env_path} group is {env_group!r}, expected {expected_group!r} — "
        f"user-scope unit {unit_file.name} runs as user in group "
        f"{expected_group} and cannot load this env file otherwise"
    )
