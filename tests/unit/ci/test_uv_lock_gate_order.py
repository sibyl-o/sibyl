"""#1734 — config-validate's uv.lock gate must be ABLE to fail.

The job's own setup used to heal the very drift the gate exists to catch:
the ``setup-sibyl-venv`` composite ran a bare ``uv sync`` (which re-locks a
stale ``uv.lock`` in the checkout) and ``uv run sibyl config validate``
re-locks too, so by the time ``uv lock --check`` executed it always saw a
freshly healed lockfile — a required status check that could not go red.
Drifted locks then first broke on gmk's deploy pull (``uv sync --frozen``),
the known pull-blocker class.

These tests pin the repaired shape:

* config-validate invokes the composite with ``sync-flags: --locked`` so
  setup refuses drift instead of healing it — matched as a whole token,
  not a substring (``--locked-anything`` must not satisfy the pin);
* the recognized composite is NOT exempt from the scan: every
  lock-mutating uv line inside ``setup-sibyl-venv`` must carry a guard
  flag or the ``inputs.sync-flags`` interpolation (which the gating
  caller sets to ``--locked``) — a new unguarded step inside the
  composite would otherwise be a blind spot;
* the composite actually INTERPOLATES ``inputs.sync-flags`` into its
  ``uv sync`` line (a value passed but never used silently re-opens the
  hole), UNQUOTED (a quoted interpolation injects an empty-string argv
  element for every default caller), and its default stays empty so
  every other caller keeps the plain healing sync;
* the ``uv lock --check`` step precedes every step that could mutate the
  lock (any ``uv sync``/``uv run``/``uv export``/``uv lock`` without a
  ``--locked``/``--frozen``/``--check``/``--no-sync`` guard token);
* the gate step itself cannot be neutralized — no ``continue-on-error``
  on the step, no ``|| true`` / ``|| :`` on its run line;
* local composite actions stay FLAT: the scan resolves exactly one level
  of ``uses: ./...``, so a nested local composite anywhere fails until
  the guard is extended to recurse;
* nightly's ``setup-sibyl-venv`` callers pass ``sync-flags: --locked``
  too — a healing sync elsewhere in nightly can rewrite the on-disk lock
  a later ``--frozen`` export reads on a shared self-hosted runner
  (nightly runs on main, which config-validate keeps drift-free, so
  ``--locked`` cannot flake there);
* EVERY ``uv export`` in EVERY workflow carries ``--frozen`` so audits
  read the SHIPPED lock regardless of step order — not just the two
  files where pip-audit lives today.

Scanners join backslash-continuation lines before matching, so a guard
flag on a continuation line is honored and a mutating verb split across
lines is still caught.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO / ".github" / "workflows"
ACTIONS = REPO / ".github" / "actions"

# `uv <verb>` invocations that (re-)lock a drifted uv.lock unless guarded.
# `uv tool run` deliberately does not match (verb is `tool`, project-independent).
_MUTATING_UV = re.compile(r"\buv\s+(sync|run|export|lock)\b")
# Any of these as a whole token on the same logical command line makes the
# invocation non-mutating: --locked / --check fail on drift, --frozen /
# --no-sync never touch the lock. Token match, not substring — a flag like
# `--check-only` or `--locked-paths` must not count as a guard.
_GUARD_FLAGS = frozenset({"--locked", "--frozen", "--check", "--no-sync"})
# The composite's pass-through: a mutating line inside setup-sibyl-venv is
# guarded iff it interpolates the caller's sync-flags (set to --locked by
# every job that gates on the lock).
_SYNC_FLAGS_INTERP = re.compile(r"\$\{\{\s*inputs\.sync-flags\s*\}\}")
# Shell-level gate neutralization: `|| true` / `|| :` make a failing check
# exit 0 — the #1734 vacuity reintroduced one level up.
_NEUTRALIZED = re.compile(r"\|\|\s*(?:true\b|:)")


def _load_yaml(path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(path.read_text())
    return loaded


def _logical_lines(run: str) -> list[str]:
    """Comment-stripped logical command lines of a ``run:`` block.

    Backslash-continuation lines are joined FIRST, so a guard flag on a
    continuation line is seen (no false red) and a mutating verb split
    across lines (``uv \\`` / ``run …``) is still caught (no false green).
    """
    joined: list[str] = []
    buf = ""
    for raw in run.splitlines():
        stripped = raw.rstrip()
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
            continue
        joined.append(buf + raw)
        buf = ""
    if buf:  # trailing continuation with no successor line
        joined.append(buf)
    return [line.split("#", 1)[0].strip() for line in joined]


def _guarded(code: str) -> bool:
    """True if a guard flag appears as a whole shell token on the line."""
    return any(tok in _GUARD_FLAGS for tok in code.split())


def _mutating_lines(run: str) -> list[str]:
    """Logical command lines in a `run:` block that could rewrite uv.lock."""
    return [
        code for code in _logical_lines(run) if _MUTATING_UV.search(code) and not _guarded(code)
    ]


def _config_validate_steps() -> list[dict[str, Any]]:
    wf = _load_yaml(WORKFLOWS / "test.yml")
    steps: list[dict[str, Any]] = wf["jobs"]["config-validate"]["steps"]
    return steps


def _composite_steps(uses: str) -> list[dict[str, Any]]:
    # `uses: ./.github/actions/<name>` -> that action's own steps.
    action = _load_yaml(REPO / uses.removeprefix("./") / "action.yml")
    steps: list[dict[str, Any]] = action["runs"]["steps"]
    return steps


def _workflow_files() -> list[Path]:
    files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
    assert files, "no workflow files found — glob broken?"
    return files


class TestConfigValidateLockGate:
    def test_lock_check_step_exists(self) -> None:
        steps = _config_validate_steps()
        assert any("uv lock --check" in (s.get("run") or "") for s in steps), (
            "config-validate lost its `uv lock --check` step (#1734 gate)"
        )

    def test_lock_check_step_cannot_be_neutralized(self) -> None:
        """A gate with continue-on-error or `|| true` cannot fail (#1734 panel)."""
        steps = _config_validate_steps()
        check_steps = [s for s in steps if "uv lock --check" in (s.get("run") or "")]
        assert check_steps, "config-validate lost its `uv lock --check` step (#1734 gate)"
        for step in check_steps:
            assert not step.get("continue-on-error"), (
                "`continue-on-error` on the uv.lock gate step neutralizes the "
                "gate — a drifted lock reds the step but not the job (#1734 "
                "panel round)"
            )
            for code in _logical_lines(step.get("run") or ""):
                if "uv lock --check" in code:
                    assert not _NEUTRALIZED.search(code), (
                        f"uv.lock gate line is shell-neutralized by `|| true` "
                        f"/ `|| :` — it can never fail (#1734 panel round): "
                        f"{code!r}"
                    )

    def test_lock_check_precedes_every_lock_mutating_step(self) -> None:
        """Nothing that can heal uv.lock may run before the check (#1734)."""
        steps = _config_validate_steps()
        check_idx = next(
            i for i, s in enumerate(steps) if "uv lock --check" in (s.get("run") or "")
        )
        for step in steps[:check_idx]:
            name = step.get("name") or step.get("uses") or "<unnamed>"
            run = step.get("run")
            if run is not None:
                assert not _mutating_lines(run), (
                    f"step {name!r} runs a lock-mutating uv command BEFORE "
                    f"`uv lock --check` — it would heal the drift the gate "
                    f"exists to catch (#1734): {_mutating_lines(run)}"
                )
                continue
            uses = step.get("uses", "")
            if not uses.startswith("./"):
                continue  # marketplace actions (checkout, setup-uv) don't touch uv.lock
            if uses.rstrip("/").endswith("setup-sibyl-venv"):
                sync_flags = (step.get("with") or {}).get("sync-flags") or ""
                assert "--locked" in sync_flags.split(), (
                    "config-validate's setup-sibyl-venv runs before "
                    "`uv lock --check` and must pass `sync-flags: --locked` "
                    "as a whole token, or its bare `uv sync` heals the lock "
                    "and the gate is vacuous (#1734)"
                )
                # The recognized composite gets no free pass: scan ITS steps
                # too. A mutating line inside it is acceptable only when it
                # interpolates inputs.sync-flags (--locked from this caller)
                # or carries its own guard flag (#1734 panel round).
                unguarded = [
                    code
                    for sub in _composite_steps(uses)
                    for code in _mutating_lines(sub.get("run") or "")
                    if not _SYNC_FLAGS_INTERP.search(code)
                ]
                assert not unguarded, (
                    f"setup-sibyl-venv contains a lock-mutating uv line that "
                    f"neither carries a guard flag nor interpolates "
                    f"inputs.sync-flags — config-validate's `--locked` never "
                    f"reaches it, so it heals drift before `uv lock --check` "
                    f"(#1734 panel round): {unguarded}"
                )
            else:
                # Any other local composite before the check must not run uv
                # against the project at all.
                for sub in _composite_steps(uses):
                    sub_run = sub.get("run") or ""
                    assert not _mutating_lines(sub_run), (
                        f"composite {uses!r} runs a lock-mutating uv command "
                        f"before `uv lock --check` (#1734): "
                        f"{_mutating_lines(sub_run)}"
                    )


class TestSetupSibylVenvComposite:
    def test_sync_flags_input_is_interpolated(self) -> None:
        """A value PASSED is not a value USED — pin the interpolation."""
        action = _load_yaml(ACTIONS / "setup-sibyl-venv" / "action.yml")
        sync_steps = [
            s for s in action["runs"]["steps"] if re.search(r"\buv\s+sync\b", s.get("run") or "")
        ]
        assert sync_steps, "setup-sibyl-venv no longer runs uv sync?"
        for step in sync_steps:
            assert _SYNC_FLAGS_INTERP.search(step["run"]), (
                "setup-sibyl-venv's `uv sync` does not interpolate "
                "inputs.sync-flags — config-validate's `--locked` would be "
                "silently ignored and the lock gate vacuous again (#1734)"
            )

    def test_sync_flags_interpolation_is_unquoted(self) -> None:
        """A quoted interpolation would inject an EMPTY argv element (#1734 panel).

        `uv sync "${{ inputs.sync-flags }}" …` expands to `uv sync '' …` for
        every caller that keeps the empty default — uv treats the empty
        string as an argument and the default (healing) callers all break.
        The interpolation must sit bare on the command line.
        """
        action = _load_yaml(ACTIONS / "setup-sibyl-venv" / "action.yml")
        seen = 0
        for step in action["runs"]["steps"]:
            run = step.get("run") or ""
            for m in _SYNC_FLAGS_INTERP.finditer(run):
                seen += 1
                before = run[max(m.start() - 1, 0) : m.start()]
                after = run[m.end() : m.end() + 1]
                assert before not in {'"', "'"} and after not in {'"', "'"}, (
                    "setup-sibyl-venv QUOTES the inputs.sync-flags "
                    "interpolation — a quoted empty default becomes an empty "
                    "'' argv element and breaks every default caller "
                    "(#1734 panel round)"
                )
        assert seen, "setup-sibyl-venv no longer interpolates inputs.sync-flags?"

    def test_sync_flags_default_is_empty(self) -> None:
        """Every other job keeps the plain healing sync (no behavior change)."""
        action = _load_yaml(ACTIONS / "setup-sibyl-venv" / "action.yml")
        assert action["inputs"]["sync-flags"]["default"] == ""


class TestLocalCompositeFlatness:
    def test_no_nested_local_composites(self) -> None:
        """The lock-gate scan resolves exactly ONE composite level (#1734 panel).

        `_composite_steps` reads a composite's own steps but does not
        recurse, so a local composite that itself `uses: ./...` another
        local composite would be a blind spot. None exist today — pin the
        flatness so nesting cannot land without extending the guard.
        """
        composites = sorted(ACTIONS.glob("*/action.yml"))
        assert composites, "no local composite actions found — glob broken?"
        for action_yml in composites:
            action = _load_yaml(action_yml)
            for sub in action["runs"]["steps"]:
                nested = sub.get("uses") or ""
                assert not nested.startswith("./"), (
                    f"{action_yml.relative_to(REPO)} references nested local "
                    f"composite {nested!r} — the #1734 lock-gate scan does "
                    f"not recurse into it; extend the guard "
                    f"(_composite_steps + this test) before nesting local "
                    f"composites"
                )


class TestNightlyLockDiscipline:
    def test_nightly_setup_sibyl_venv_passes_locked(self) -> None:
        """Nightly setups must not heal the lock other jobs read (#1734 panel).

        A bare `uv sync` in full-suite/coverage rewrites the on-disk
        uv.lock on drift, and on a shared self-hosted runner that healed
        copy can be what a later `--frozen` export reads. Nightly runs on
        main, which config-validate keeps drift-free, so `--locked`
        cannot flake here.
        """
        wf = _load_yaml(WORKFLOWS / "nightly.yml")
        setups: list[str] = []
        for job_name, job in wf["jobs"].items():
            for step in job.get("steps") or []:
                uses = step.get("uses") or ""
                if uses.startswith("./") and uses.rstrip("/").endswith("setup-sibyl-venv"):
                    setups.append(job_name)
                    sync_flags = (step.get("with") or {}).get("sync-flags") or ""
                    assert "--locked" in sync_flags.split(), (
                        f"nightly job {job_name!r} invokes setup-sibyl-venv "
                        f"without `sync-flags: --locked` — its healing sync "
                        f"can rewrite the on-disk uv.lock before a --frozen "
                        f"export reads it (#1734 panel round)"
                    )
        assert setups, "nightly.yml no longer uses setup-sibyl-venv?"


class TestFrozenExportsAllWorkflows:
    """Every `uv export` in EVERY workflow must read the SHIPPED lock.

    #1734 panel round: the original rule covered only test.yml's
    config-validate and nightly.yml — a pip-audit-style export added to any
    other workflow would silently re-open the hole (a bare `uv export`
    re-locks on drift and audits a fresh resolution, not the shipped pins).
    """

    def test_every_uv_export_carries_frozen(self) -> None:
        hits: dict[str, list[str]] = {}
        for wf_path in _workflow_files():
            wf = _load_yaml(wf_path)
            for job in (wf.get("jobs") or {}).values():
                for step in job.get("steps") or []:
                    for code in _logical_lines(step.get("run") or ""):
                        if re.search(r"\buv\s+export\b", code):
                            hits.setdefault(wf_path.name, []).append(code)
                            assert "--frozen" in code.split(), (
                                f"{wf_path.name}: `uv export` without "
                                f"--frozen re-locks on drift and reads a "
                                f"fresh resolution, not the shipped uv.lock "
                                f"(#1734 panel round): {code!r}"
                            )
        # The rule must still be scanning something real: both files known
        # to export for pip-audit have to show up, or the scan went vacuous
        # (renamed job/file, changed step shape).
        assert set(hits) >= {"test.yml", "nightly.yml"}, (
            f"frozen-export scan no longer sees the known pip-audit exports "
            f"in test.yml + nightly.yml — the rule went vacuous: {hits}"
        )
