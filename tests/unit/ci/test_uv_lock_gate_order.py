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
  setup refuses drift instead of healing it;
* the composite actually INTERPOLATES ``inputs.sync-flags`` into its
  ``uv sync`` line (a value passed but never used silently re-opens the
  hole), and its default stays empty so every other caller keeps the
  plain healing sync;
* the ``uv lock --check`` step precedes every step that could mutate the
  lock (any ``uv sync``/``uv run``/``uv export``/``uv lock`` without a
  ``--locked``/``--frozen``/``--check`` guard);
* every ``uv export`` feeding pip-audit carries ``--frozen`` so the audit
  reads the SHIPPED lock regardless of step order — in config-validate's
  blocking + advisory steps and in nightly's advisory audit alike.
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
# Any of these on the same command line makes the invocation non-mutating:
# --locked / --check fail on drift, --frozen / --no-sync never touch the lock.
_GUARD_FLAGS = ("--locked", "--frozen", "--check", "--no-sync")


def _load_yaml(path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(path.read_text())
    return loaded


def _mutating_lines(run: str) -> list[str]:
    """Command lines in a `run:` block that could rewrite uv.lock."""
    bad: list[str] = []
    for raw in run.splitlines():
        code = raw.split("#", 1)[0]
        if _MUTATING_UV.search(code) and not any(f in code for f in _GUARD_FLAGS):
            bad.append(raw.strip())
    return bad


def _config_validate_steps() -> list[dict[str, Any]]:
    wf = _load_yaml(WORKFLOWS / "test.yml")
    steps: list[dict[str, Any]] = wf["jobs"]["config-validate"]["steps"]
    return steps


def _composite_steps(uses: str) -> list[dict[str, Any]]:
    # `uses: ./.github/actions/<name>` -> that action's own steps.
    action = _load_yaml(REPO / uses.removeprefix("./") / "action.yml")
    steps: list[dict[str, Any]] = action["runs"]["steps"]
    return steps


class TestConfigValidateLockGate:
    def test_lock_check_step_exists(self) -> None:
        steps = _config_validate_steps()
        assert any("uv lock --check" in (s.get("run") or "") for s in steps), (
            "config-validate lost its `uv lock --check` step (#1734 gate)"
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
                sync_flags = (step.get("with") or {}).get("sync-flags", "")
                assert "--locked" in sync_flags, (
                    "config-validate's setup-sibyl-venv runs before "
                    "`uv lock --check` and must pass `sync-flags: --locked`, "
                    "or its bare `uv sync` heals the lock and the gate is "
                    "vacuous (#1734)"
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

    def test_pip_audit_exports_are_frozen(self) -> None:
        """Both pip-audit exports must audit the SHIPPED lock (#1734)."""
        for step in _config_validate_steps():
            run = step.get("run") or ""
            for line in run.splitlines():
                code = line.split("#", 1)[0]
                if re.search(r"\buv\s+export\b", code):
                    assert "--frozen" in code or "--locked" in code, (
                        f"config-validate `uv export` without --frozen/--locked "
                        f"re-locks on drift and audits a fresh resolution, not "
                        f"the shipped uv.lock (#1734): {line.strip()!r}"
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
            assert "${{ inputs.sync-flags }}" in step["run"], (
                "setup-sibyl-venv's `uv sync` does not interpolate "
                "inputs.sync-flags — config-validate's `--locked` would be "
                "silently ignored and the lock gate vacuous again (#1734)"
            )

    def test_sync_flags_default_is_empty(self) -> None:
        """Every other job keeps the plain healing sync (no behavior change)."""
        action = _load_yaml(ACTIONS / "setup-sibyl-venv" / "action.yml")
        assert action["inputs"]["sync-flags"]["default"] == ""


class TestNightlyPipAudit:
    def test_nightly_export_is_frozen(self) -> None:
        """Nightly's advisory audit has the same hole class (#1734)."""
        wf = _load_yaml(WORKFLOWS / "nightly.yml")
        exports = []
        for job in wf["jobs"].values():
            for step in job.get("steps", []):
                run = step.get("run") or ""
                for line in run.splitlines():
                    code = line.split("#", 1)[0]
                    if re.search(r"\buv\s+export\b", code):
                        exports.append(line)
                        assert "--frozen" in code or "--locked" in code, (
                            f"nightly `uv export` must carry --frozen/--locked "
                            f"to audit the shipped lock (#1734): {line.strip()!r}"
                        )
        assert exports, "nightly.yml no longer exports for pip-audit?"
