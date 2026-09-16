"""The day_basis gate's own null test.

This gate exists because a check that reads the WRONG file is worse than no
check: it reports a book as guarded while the book runs on UTC. So the shapes
below are chosen to fail the two cheap implementations this could have been --
a glob over ``configs/``, and a grep for the string ``day_basis`` -- rather than
only the shape the real tree happens to have.

The sharpest pins here are the negative ones. ``--config`` (the Python CLI's
flag) must NOT be matched: Python books derive their basis from ``_DOMAIN_BASIS``
and omitting the key is correct for them, so a gate that caught them would be
wrong in the noisy direction and would train readers to ignore it. And a
``day_basis`` sitting in a COMMENT must not satisfy the gate, because every one
of these configs carries a comment block naming the key.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_day_basis_declared.py"
_spec = importlib.util.spec_from_file_location("check_day_basis_declared", _SCRIPT)
assert _spec and _spec.loader
gate = importlib.util.module_from_spec(_spec)
# Registered BEFORE exec: `dataclasses` resolves a field's type through
# `sys.modules[cls.__module__]`, so a module holding a @dataclass and loaded only
# by spec raises AttributeError on None during class creation.
sys.modules[_spec.name] = gate
_spec.loader.exec_module(gate)


_ENGINE = "/home/sibyl/sibyl/ocaml/_build/default/bin/main.exe"
_OCAML_BASENAME = "main.exe"

_DECLARED = """[general]
instruments = ["SPY"]

[risk]
day_basis = "NYSE_SESSION"
initial_balance_cents = 10000000
"""

_UNDECLARED = """[general]
instruments = ["SPY"]

[risk]
initial_balance_cents = 10000000
"""


def _unit(
    exec_start: str, *, description: str = "a book", cwd: str | None = gate._DEPLOY_ROOT
) -> str:
    """A unit file.

    `cwd` defaults to the deploy checkout because a RELATIVE `-config` is only
    resolvable against the repo when the unit's WorkingDirectory is the repo —
    see `test_relative_config_under_a_foreign_cwd_is_not_judged`.
    """
    wd = f"WorkingDirectory={cwd}\n" if cwd is not None else ""
    return f"[Unit]\nDescription={description}\n\n[Service]\n{wd}ExecStart={exec_start}\n"


def _tree(tmp_path: Path, units: dict[str, str], configs: dict[str, str]) -> Path:
    """A minimal repo: deploy unit files + configs, in a real git index.

    `tracked_unit_files` asks git rather than rglob-ing, deliberately, so the
    fixture has to be a git tree for the production code path to run at all.
    Staging is enough -- `git ls-files` reads the index, not HEAD.
    """
    root = tmp_path
    for rel, text in units.items():
        p = root / "deploy" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    for rel, text in configs.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    return root


def _statuses(report) -> dict[str, str]:
    """``config basename (or ExecStart name) -> status``, for compact assertions."""
    out: dict[str, str] = {}
    for j in report.judgements + report.off_repo:
        key = Path(j.config_read).name if j.config_read else j.config_named
        out[key] = j.status
    return out


# ── the real tree ───────────────────────────────────────────────────


def test_repo_tree_is_clean() -> None:
    """Every DX book config in THIS repo declares a resolvable basis.

    The live pin. If a new OCaml unit lands naming a config without the key, or
    an existing config loses it, this goes red in CI before it reaches gmk --
    which is the whole point, since the defect that prompted this gate was found
    in a journal AFTER deploy.
    """
    report = gate.build_report(gate.ROOT)
    assert report.violations == [], gate.render(report, quiet=True)


def test_repo_tree_actually_judges_the_defect_config() -> None:
    """The gate reads the file `sibyl-dx-paper`'s ExecStart really names.

    Named explicitly because the twin it must not read --
    `ocaml/configs/paper_alpaca_delta_hedge.toml` -- has the same basename, and a
    glob-based gate would have "passed" on whichever it found first.
    """
    report = gate.build_report(gate.ROOT)
    judged = [
        j for j in report.judgements if j.unit == "sibyl-dx-paper.service" and not j.via_template
    ]
    assert len(judged) == 1
    (j,) = judged
    assert j.config_named == "configs/paper_alpaca_delta_hedge.toml"
    assert j.config_read == str(gate.ROOT / "configs" / "paper_alpaca_delta_hedge.toml")
    assert j.basis == "NYSE_SESSION"
    assert j.ok


# ── must FIRE ───────────────────────────────────────────────────────


def test_undeclared_ocaml_book_is_a_violation(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {"systemd-user/sibyl-x.service": _unit(f"{_ENGINE} paper-alpaca -config configs/b.toml")},
        {"configs/b.toml": _UNDECLARED},
    )
    report = gate.build_report(root)
    assert _statuses(report) == {"b.toml": "undeclared"}
    assert len(report.violations) == 1


def test_missing_risk_section_is_a_violation(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {"systemd/sibyl-x.service": _unit(f"{_ENGINE} paper -config configs/b.toml")},
        {"configs/b.toml": '[general]\ninstruments = ["SPY"]\n'},
    )
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.status == "undeclared"
    assert j.detail == "no [risk] section"


def test_unresolvable_basis_name_is_a_violation(tmp_path: Path) -> None:
    """A typo raises at book startup (`Civil.of_name_exn`); catch it in CI instead."""
    root = _tree(
        tmp_path,
        {"systemd/sibyl-x.service": _unit(f"{_ENGINE} paper -config configs/b.toml")},
        {"configs/b.toml": '[risk]\nday_basis = "NYSE"\n'},
    )
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.status == "invalid"
    assert j.basis == "NYSE"


def test_day_basis_in_a_comment_does_not_satisfy_the_gate(tmp_path: Path) -> None:
    """Parsed as TOML, not grepped.

    Every config in the real tree carries a comment block naming `day_basis`, so
    a grep-based gate would pass on all of them -- including the one that was
    live on UTC.
    """
    root = _tree(
        tmp_path,
        {"systemd/sibyl-x.service": _unit(f"{_ENGINE} paper -config configs/b.toml")},
        {"configs/b.toml": '[risk]\n# day_basis = "NYSE_SESSION"\ninitial_balance_cents = 1\n'},
    )
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.status == "undeclared"


def test_config_named_but_absent_is_a_violation(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {"systemd/sibyl-x.service": _unit(f"{_ENGINE} paper -config configs/gone.toml")},
        {},
    )
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.status == "missing"


def test_off_repo_config_without_a_recorded_reading_is_a_violation(tmp_path: Path) -> None:
    """A config this gate cannot read must not be a silent pass."""
    root = _tree(
        tmp_path,
        {"systemd/sibyl-new.service": _unit(f"{_ENGINE} live -config /etc/sibyl/new.toml")},
        {},
    )
    report = gate.build_report(root)
    (j,) = report.off_repo
    assert j.status == "off_repo_unrecorded"
    assert not j.ok


def test_off_repo_entry_goes_stale_at_its_expiry(tmp_path: Path, monkeypatch) -> None:
    """The recorded host reading has an expiry, and the expiry can FAIL.

    "Somebody looked once" is not a guard: the file can gain a book, or gain the
    wrong basis, long after the reading. Past the date the gate demands a fresh
    read rather than continuing to vouch for an old one.
    """
    monkeypatch.setitem(
        gate._OFF_REPO_UNITS,
        "sibyl-old.service",
        gate.OffRepoUnit(
            path="/etc/sibyl/old.toml",
            read_on_host_utc="2026-01-01",
            finding="absent",
            expires="2026-06-30",
        ),
    )
    root = _tree(
        tmp_path,
        {"systemd/sibyl-old.service": _unit(f"{_ENGINE} live -config /etc/sibyl/old.toml")},
        {},
    )
    fresh = gate.build_report(root, today=dt.date(2026, 6, 29))
    assert fresh.off_repo[0].status == "off_repo_recorded"
    assert fresh.violations == []

    stale = gate.build_report(root, today=dt.date(2026, 7, 1))
    assert stale.off_repo[0].status == "off_repo_stale"
    assert len(stale.violations) == 1


def test_off_repo_entry_fails_when_the_unit_names_a_different_path(
    tmp_path: Path, monkeypatch
) -> None:
    """The waiver is a PREDICATE: the unit must still name the file that was read."""
    monkeypatch.setitem(
        gate._OFF_REPO_UNITS,
        "sibyl-moved.service",
        gate.OffRepoUnit(
            path="/etc/sibyl/old.toml",
            read_on_host_utc="2026-09-11",
            finding="absent",
            expires="2027-03-31",
        ),
    )
    root = _tree(
        tmp_path,
        {"systemd/sibyl-moved.service": _unit(f"{_ENGINE} live -config /etc/sibyl/NEW.toml")},
        {},
    )
    report = gate.build_report(root)
    assert report.off_repo[0].status == "off_repo_moved"
    assert len(report.violations) == 1


# ── must NOT fire ───────────────────────────────────────────────────


def test_python_double_dash_config_is_not_matched(tmp_path: Path) -> None:
    """The scoping pin.

    `sibyl run --config <path> --domain crypto` resolves its basis through
    `_DOMAIN_BASIS` in src/sibyl/risk/kill_switch.py, where an unknown domain
    RAISES rather than defaulting to UTC. Omitting `day_basis` is correct for
    those books, so matching `--config` would drag ~40 configs into a gate whose
    premise is false for them.
    """
    root = _tree(
        tmp_path,
        {
            "systemd-user/sibyl-py.service": _unit(
                "/home/sibyl/sibyl/.venv/bin/sibyl run --paper "
                "--config configs/paper_crypto.toml --domain crypto --yes"
            )
        },
        {"configs/paper_crypto.toml": _UNDECLARED},
    )
    report = gate.build_report(root)
    assert report.judgements == []
    assert report.violations == []


def test_double_dash_config_never_wins_the_config_argument() -> None:
    """`--config` must not satisfy the `-config` search, even beside the engine.

    Split out from the test above after a mutation survived it: that one is
    decided by `runs_ocaml_engine` before the regex is ever reached, so it pins
    the SKIP, not the flag. Dropping the negative lookbehind left all 23 tests
    green while making the gate read a wrapper's config instead of the book's --
    the wrong-file failure this whole gate exists to prevent.
    """
    assert gate.config_argument("/usr/bin/x --config /etc/wrap.toml") is None
    assert gate.config_argument("--config=/etc/wrap.toml") is None

    mixed = f"/usr/bin/env --config /etc/wrap.toml {_ENGINE} paper -config configs/b.toml"
    assert gate.config_argument(mixed) == "configs/b.toml"


def test_a_wrapper_invocation_is_a_violation_not_a_skip(tmp_path: Path, monkeypatch) -> None:
    """A wrapper runs the book while argv[0] is the wrapper — that must be LOUD.

    The history of this one test is the whole lesson. Round 1's gate matched
    `"main.exe" in exec_text`, which judged `/bin/echo main.exe -config x`.
    The round-1 fold fixed that by reading argv[0] — and this test was written to
    assert the unit is "skipped outright", which four round-2 legs independently
    identified as a NEW fail-open: every `env` / `nice` / `sh -c` wrapper now
    vanished with no judgement, in a gate whose docstring promises that what it
    cannot read gets a status. Neither extreme is right: the command is not a
    book (so it is not judged against a config) and it is not nothing (so it is
    not silent). It is `indirect_invocation`, a violation.
    """
    monkeypatch.setitem(gate.EXPECTED_BASIS, "configs/b.toml", "NYSE_SESSION")
    root = _tree(
        tmp_path,
        {
            "systemd/sibyl-w.service": _unit(
                f"/usr/bin/env --config /etc/wrap.toml {_ENGINE} paper -config configs/b.toml"
            )
        },
        {"configs/b.toml": _DECLARED},
    )
    (j,) = gate.build_report(root).judgements
    assert j.status == "indirect_invocation"
    assert j.config_read is None
    assert not j.ok


def test_a_non_engine_command_with_no_engine_token_stays_silent(tmp_path: Path) -> None:
    """`indirect_invocation` must not fire on units that have nothing to do with DX.

    The other direction of the same guard: ~200 non-DX units exist, and turning
    every one of them into a row would bury the finding this gate is for.
    """
    root = _tree(
        tmp_path,
        {"systemd/sibyl-p.service": _unit("/usr/bin/python run.py --config configs/b.toml")},
        {"configs/b.toml": _UNDECLARED},
    )
    assert gate.build_report(root).judgements == []
    assert not gate.mentions_engine("/usr/bin/python run.py --config configs/b.toml")
    assert gate.mentions_engine(f"/usr/bin/env {_ENGINE} paper")


def test_engine_subcommand_with_no_config_is_skipped(tmp_path: Path) -> None:
    """`main.exe serve` / `festina-write` run no book, so there is no basis to assert."""
    root = _tree(
        tmp_path,
        {"systemd-user/sibyl-dx-kernel.service": _unit(f"{_ENGINE} serve -socket /tmp/s.sock")},
        {},
    )
    report = gate.build_report(root)
    assert report.judgements == []


def test_exec_start_pre_naming_the_engine_is_not_a_book(tmp_path: Path) -> None:
    """`sibyl-dx-kernel.service`'s real shape.

    Its `ExecStartPre=/usr/bin/test -x .../main.exe` mentions the engine without
    running it. Folding ExecStartPre into the scan would invent a phantom book
    whose ExecStart carries a `-config` from a different line.
    """
    unit = (
        "[Service]\n"
        f"WorkingDirectory={gate._DEPLOY_ROOT}\n"
        f"ExecStartPre=/usr/bin/test -x {_ENGINE}\n"
        "ExecStart=/bin/echo not-the-engine -config configs/b.toml\n"
    )
    root = _tree(tmp_path, {"systemd/sibyl-k.service": unit}, {"configs/b.toml": _UNDECLARED})
    report = gate.build_report(root)
    assert report.judgements == []


def test_non_engine_executable_is_skipped(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {"systemd/sibyl-o.service": _unit("/usr/bin/other -config configs/b.toml")},
        {"configs/b.toml": _UNDECLARED},
    )
    report = gate.build_report(root)
    assert report.judgements == []


def test_declared_book_passes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(gate.EXPECTED_BASIS, "configs/b.toml", "NYSE_SESSION")
    root = _tree(
        tmp_path,
        {"systemd/sibyl-x.service": _unit(f"{_ENGINE} paper -config configs/b.toml")},
        {"configs/b.toml": _DECLARED},
    )
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.ok and j.basis == "NYSE_SESSION"
    assert j.config_read == str(root / "configs" / "b.toml")


def test_recorded_off_repo_unit_is_not_counted_as_a_violation() -> None:
    """Regression pin: `ok` was `status == "ok"`, which sorted every recorded
    off-repo unit into the FAIL list and made the gate red on a clean tree."""
    j = gate.Judgement(
        unit="u",
        scope="system",
        config_named="/etc/sibyl/x.toml",
        config_read=None,
        status="off_repo_recorded",
        detail="",
    )
    assert j.ok


# ── parsing shapes ──────────────────────────────────────────────────


def test_backslash_continuations_are_joined(tmp_path: Path) -> None:
    """Every real DX unit writes ExecStart across continuation lines."""
    unit = (
        f"[Service]\nWorkingDirectory={gate._DEPLOY_ROOT}\n"
        f"ExecStart={_ENGINE} \\\n    paper-alpaca \\\n    -config configs/b.toml\n"
    )
    root = _tree(tmp_path, {"systemd-user/sibyl-c.service": unit}, {"configs/b.toml": _UNDECLARED})
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.config_named == "configs/b.toml"
    assert j.status == "undeclared"


def test_quoted_config_path_is_stripped(tmp_path: Path, monkeypatch) -> None:
    """A quoted path yielded `configs/autopilot.toml'` on the real host -- a
    distinct string from the same file unquoted, reported "unreadable"."""
    monkeypatch.setitem(gate.EXPECTED_BASIS, "configs/b.toml", "NYSE_SESSION")
    root = _tree(
        tmp_path,
        {"systemd/sibyl-q.service": _unit(f"{_ENGINE} paper -config 'configs/b.toml'")},
        {"configs/b.toml": _DECLARED},
    )
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.ok, j.detail


@pytest.mark.parametrize("spec", ["%i", "%I"])
def test_template_expands_over_every_file_its_instance_can_name(
    tmp_path: Path, spec: str, monkeypatch
) -> None:
    """`sibyl-strat@iron_condor` is a book an operator can start with one command.

    Judging only the units that happen to be running is how the original defect
    survived: four configs were fixed, the fifth was simply not looked at.
    """
    monkeypatch.setitem(gate.EXPECTED_BASIS, "configs/p_a.toml", "NYSE_SESSION")
    monkeypatch.setitem(gate.EXPECTED_BASIS, "configs/p_b.toml", "NYSE_SESSION")
    monkeypatch.setitem(gate.EXPECTED_BASIS, "configs/p_c.toml", "NYSE_SESSION")
    root = _tree(
        tmp_path,
        {
            "systemd-user/sibyl-strat@.service": _unit(
                f"{_ENGINE} paper -config configs/p_{spec}.toml"
            )
        },
        {
            "configs/p_a.toml": _DECLARED,
            "configs/p_b.toml": _UNDECLARED,
            "configs/p_c.toml": _UNDECLARED,
        },
    )
    report = gate.build_report(root)
    assert _statuses(report) == {
        "p_a.toml": "ok",
        "p_b.toml": "undeclared",
        "p_c.toml": "undeclared",
    }
    assert all(j.via_template for j in report.judgements)
    assert len(report.violations) == 2


def test_unexpandable_specifier_is_reported_not_skipped(tmp_path: Path) -> None:
    """An unresolved path means no config was read -- which must be visible."""
    root = _tree(
        tmp_path,
        {"systemd/sibyl-h.service": _unit(f"{_ENGINE} paper -config %h/books/b.toml")},
        {},
    )
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.status == "unresolved_specifier"
    assert j.config_read is None
    assert not j.ok


# ── exit code ───────────────────────────────────────────────────────


def test_main_exits_zero_on_the_real_tree(capsys) -> None:
    assert gate.main([]) == 0
    assert "OK:" in capsys.readouterr().out


def test_main_exits_one_and_names_the_file(tmp_path: Path, capsys) -> None:
    root = _tree(
        tmp_path,
        {"systemd/sibyl-x.service": _unit(f"{_ENGINE} paper -config configs/b.toml")},
        {"configs/b.toml": _UNDECLARED},
    )
    assert gate.main(["--root", str(root)]) == 1
    out = capsys.readouterr().out
    # The remediation is useless without the path it actually read.
    assert str(root / "configs" / "b.toml") in out
    assert "NYSE_SESSION" in out


# ── folded from panel round 1 (PR #2183) ────────────────────────────
#
# Every test below pins a finding the first version of this gate did NOT have.
# The adjudication and the raw legs are in
# .claude/handoff/2026-09-11/panel_adjudication_pr2183.md.


def test_discovery_failure_is_not_a_pass(tmp_path: Path) -> None:
    """A tree git cannot answer for must not render as OK.

    The first version returned `[]` here. Measured: on a non-git directory it
    printed `OK: 0 DX book config(s) declare risk.day_basis` and exited 0 — a
    gate whose whole premise is that an untrustworthy pass is worse than no gate.
    Raised by 6 of 6 responding panel legs.
    """
    with pytest.raises(gate.DiscoveryError):
        gate.build_report(tmp_path)  # not a git repo


def test_zero_units_found_is_not_a_pass(tmp_path: Path) -> None:
    """A git tree with no unit files is `DiscoveryError`, not a clean bill.

    Distinct from the case above: git answers fine, there is simply nothing under
    `deploy/systemd*`. A directory rename would produce exactly this and must not
    read as "all books guarded".
    """
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "x.toml").write_text(_DECLARED)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    with pytest.raises(gate.DiscoveryError):
        gate.build_report(tmp_path)


def test_main_exits_two_on_discovery_failure(tmp_path: Path, capsys) -> None:
    """Exit 2, distinct from 1: "could not look" is not "looked and it was fine"."""
    assert gate.main(["--root", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "DISCOVERY FAILED" in err
    assert "judged nothing" in err


@pytest.mark.parametrize("wrong", ["INTERNAL_UTC", "KALSHI_ET", "VENUE_UTC"])
def test_a_valid_but_wrong_basis_is_a_violation(tmp_path: Path, monkeypatch, wrong: str) -> None:
    """Presence is not the property that matters.

    THE panel's Q1 answer, found independently by four legs: `INTERNAL_UTC` is a
    name `Civil.of_name` resolves AND is the same calendar an empty declaration
    falls back to, so a presence-only gate would pass a US-equity book that had
    written down the exact hazard. `EXPECTED_BASIS` is what closes it.
    """
    monkeypatch.setitem(gate.EXPECTED_BASIS, "configs/b.toml", "NYSE_SESSION")
    root = _tree(
        tmp_path,
        {"systemd/sibyl-x.service": _unit(f"{_ENGINE} paper -config configs/b.toml")},
        {"configs/b.toml": f'[risk]\nday_basis = "{wrong}"\n'},
    )
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.status == "wrong_basis"
    assert j.basis == wrong
    assert not j.ok


def test_a_dx_config_with_no_expected_entry_is_a_violation(tmp_path: Path) -> None:
    """A new DX book must have its calendar chosen by a person, not by a default."""
    root = _tree(
        tmp_path,
        {"systemd/sibyl-x.service": _unit(f"{_ENGINE} paper -config configs/brand_new.toml")},
        {"configs/brand_new.toml": _DECLARED},
    )
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.status == "unexpected_book"
    assert not j.ok


def test_every_repo_config_judged_has_an_expected_basis() -> None:
    """`EXPECTED_BASIS` must cover the real tree exactly — no stale rows either.

    A row for a file no unit names is dead weight that makes the table look more
    authoritative than it is.
    """
    report = gate.build_report(gate.ROOT)
    judged = {Path(j.config_read).relative_to(gate.ROOT).as_posix() for j in report.judgements}
    assert judged == set(gate.EXPECTED_BASIS), (
        f"judged-but-unrecorded: {sorted(judged - set(gate.EXPECTED_BASIS))}; "
        f"recorded-but-unjudged: {sorted(set(gate.EXPECTED_BASIS) - judged)}"
    )


def test_the_engine_must_be_the_executable_not_a_mentioned_word(tmp_path: Path) -> None:
    """`/bin/echo main.exe -config x.toml` runs echo, not a book.

    `runs_ocaml_engine` must be False for it — but the UNIT still gets a
    judgement (`indirect_invocation`), because a command naming the engine
    somewhere other than argv[0] is one this gate cannot attribute to a config.
    Round 2 caught the first version of this fix skipping that whole class in
    silence.
    """
    assert gate.runs_ocaml_engine(f"{_ENGINE} paper -config x.toml")
    assert not gate.runs_ocaml_engine("/bin/echo main.exe -config x.toml")
    root = _tree(
        tmp_path,
        {"systemd/sibyl-e.service": _unit(f"/bin/echo {_OCAML_BASENAME} -config configs/b.toml")},
        {"configs/b.toml": _UNDECLARED},
    )
    (j,) = gate.build_report(root).judgements
    assert j.status == "indirect_invocation"
    assert not j.ok


@pytest.mark.parametrize("prefix", ["-", "@", "+", "!", "-@"])
def test_systemd_exec_prefixes_do_not_hide_the_engine(prefix: str) -> None:
    """`ExecStart=-/path/main.exe` still runs the engine."""
    assert gate.runs_ocaml_engine(f"{prefix}{_ENGINE} paper -config x.toml")


def test_each_exec_start_line_is_judged_separately(tmp_path: Path) -> None:
    """A declared first command must not vouch for an undeclared second one.

    The first version joined every ExecStart into one blob and took the FIRST
    `-config` match, so this shape went green over an undeclared book.
    """
    unit = (
        "[Service]\n"
        f"WorkingDirectory={gate._DEPLOY_ROOT}\n"
        "Type=oneshot\n"
        f"ExecStart={_ENGINE} paper -config configs/good.toml\n"
        f"ExecStart={_ENGINE} paper -config configs/bad.toml\n"
    )
    root = _tree(
        tmp_path,
        {"systemd/sibyl-two.service": unit},
        {"configs/good.toml": _DECLARED, "configs/bad.toml": _UNDECLARED},
    )
    report = gate.build_report(root)
    assert _statuses(report) == {"good.toml": "unexpected_book", "bad.toml": "undeclared"}
    assert len(report.violations) == 2


def test_an_empty_exec_start_resets_the_command_list(tmp_path: Path) -> None:
    """systemd: `ExecStart=` clears everything assigned before it."""
    unit = (
        "[Service]\n"
        f"WorkingDirectory={gate._DEPLOY_ROOT}\n"
        f"ExecStart={_ENGINE} paper -config configs/b.toml\n"
        "ExecStart=\n"
        "ExecStart=/bin/true\n"
    )
    root = _tree(tmp_path, {"systemd/sibyl-r.service": unit}, {"configs/b.toml": _UNDECLARED})
    assert gate.build_report(root).judgements == []
    assert gate.exec_start_lines(unit) == ["/bin/true"]


def test_a_repeated_config_flag_takes_the_last(tmp_path: Path) -> None:
    """OCaml `Arg.parse` applies arguments in order, so a repeat is last-wins.

    Taking the first would judge a file the engine overrides — the wrong-file
    failure in a new costume.
    """
    assert gate.config_argument(f"{_ENGINE} paper -config a.toml -config b.toml") == "b.toml"


def test_relative_config_under_a_foreign_cwd_is_not_judged(tmp_path: Path) -> None:
    """A relative path resolves against the unit's WorkingDirectory, not the repo.

    Not hypothetical: `sibyl-dx-festina-writer` and `sibyl-dx-live` already run
    with `WorkingDirectory=/home/sibyl/sibyl/ocaml`. Reading `<repo>/configs/x`
    for a unit whose cwd is elsewhere is precisely the wrong-file failure.
    """
    root = _tree(
        tmp_path,
        {
            "systemd/sibyl-cwd.service": _unit(
                f"{_ENGINE} paper -config configs/b.toml", cwd="/home/sibyl/sibyl/ocaml"
            )
        },
        {"configs/b.toml": _DECLARED},
    )
    report = gate.build_report(root)
    (j,) = report.judgements
    assert j.status == "cwd_not_repo_root"
    assert j.config_read is None
    assert not j.ok


def test_a_unit_with_no_working_directory_is_not_judged_silently(tmp_path: Path) -> None:
    """No `WorkingDirectory=` means the cwd is systemd's default, not the repo."""
    root = _tree(
        tmp_path,
        {"systemd/sibyl-nc.service": _unit(f"{_ENGINE} paper -config configs/b.toml", cwd=None)},
        {"configs/b.toml": _DECLARED},
    )
    (j,) = gate.build_report(root).judgements
    assert j.status == "cwd_not_repo_root"


def test_a_longer_option_ending_in_config_is_not_matched() -> None:
    """`(?<!-)` blocked only an immediately preceding dash, so `--my-config=` matched."""
    assert gate.config_argument("/usr/bin/x --my-config=/etc/wrap.toml") is None
    assert gate.config_argument("/usr/bin/x -notconfig /etc/wrap.toml") is None


def test_a_tab_separated_config_flag_is_matched() -> None:
    """systemd allows tab separation; `[= ]` silently skipped the unit as "no book"."""
    assert gate.config_argument(f"{_ENGINE} paper -config\tconfigs/b.toml") == "configs/b.toml"


def test_escaped_percent_is_not_an_instance_specifier(tmp_path: Path) -> None:
    """systemd resolves `%%` to a literal `%`, so `%%i` is not an instance."""
    assert gate.expand_template("configs/p_%%i.toml", tmp_path) == []


# ── folded from panel round 2 ───────────────────────────────────────


def test_escaped_percent_renders_to_one_literal_percent(tmp_path: Path) -> None:
    """systemd renders `%%` as ONE `%`, so `p_%%i.toml` names `p_%i.toml`.

    The round-1 fold restored the placeholder as `%%`, so the gate looked for a
    file named `p_%%i.toml` while the engine reads `p_%i.toml`. Usually that only
    reports unresolvable — but with a `%%`-named twin on disk it reads the wrong
    file, which is this gate's own defect class rebuilt inside the gate. Asserted
    against a file that actually exists, because the round-1 test used an empty
    directory and passed under every variant of the line it was pinning.
    """
    assert gate.render_specifiers("configs/p_%%i.toml") == ("literal", "configs/p_%i.toml")
    assert gate.render_specifiers("configs/p_%i.toml") == ("glob", "configs/p_*.toml")
    assert gate.render_specifiers("configs/p_%h.toml") is None

    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "p_%i.toml").write_text(_DECLARED)
    (tmp_path / "configs" / "p_%%i.toml").write_text(_UNDECLARED)  # the twin
    root = _tree(
        tmp_path,
        {"systemd/sibyl-pc.service": _unit(f"{_ENGINE} paper -config configs/p_%%i.toml")},
        {},
    )
    (j,) = gate.build_report(root).judgements
    assert j.config_read == str(root / "configs" / "p_%i.toml"), "read the twin, not the file"


def test_an_absolute_path_inside_the_repo_is_judged_not_waived(tmp_path: Path) -> None:
    """`/home/sibyl/sibyl/configs/x.toml` IS a repo file, spelled the long way.

    Round 2 (GLM): routing it to the off-repo branch let a contributor follow
    that branch's own remediation — "read it on the host and record it" — and so
    convert a fully checkable config into an expiry-gated pass, bypassing
    EXPECTED_BASIS. The bypass is the finding; the current fail-closed status
    would have hidden it.
    """
    root = _tree(
        tmp_path,
        {
            "systemd/sibyl-abs.service": _unit(
                f"{_ENGINE} paper -config {gate._DEPLOY_ROOT}/configs/b.toml"
            )
        },
        {"configs/b.toml": '[risk]\nday_basis = "INTERNAL_UTC"\n'},
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(gate.EXPECTED_BASIS, "configs/b.toml", "NYSE_SESSION")
        report = gate.build_report(root)
    assert report.off_repo == [], "an in-repo path must not reach the off-repo waiver"
    (j,) = report.judgements
    assert j.status == "wrong_basis"
    assert j.config_read == str(root / "configs" / "b.toml")


def test_the_last_working_directory_wins(tmp_path: Path) -> None:
    """systemd is last-assignment-wins for a scalar setting.

    First-wins would judge `<repo>/configs/x` for a unit whose engine actually
    resolves the relative path under `ocaml/` — reading the wrong file while
    printing the right-looking path.
    """
    unit = (
        "[Service]\n"
        f"WorkingDirectory={gate._DEPLOY_ROOT}\n"
        f"WorkingDirectory={gate._DEPLOY_ROOT}/ocaml\n"
        f"ExecStart={_ENGINE} paper -config configs/b.toml\n"
    )
    assert gate.working_directory(unit) == f"{gate._DEPLOY_ROOT}/ocaml"
    root = _tree(tmp_path, {"systemd/sibyl-wd.service": unit}, {"configs/b.toml": _DECLARED})
    (j,) = gate.build_report(root).judgements
    assert j.status == "cwd_not_repo_root"


def test_a_template_matching_nothing_is_reported(tmp_path: Path) -> None:
    """An instance template that renders to a glob with no files read no config."""
    root = _tree(
        tmp_path,
        {"systemd/sibyl-t.service": _unit(f"{_ENGINE} paper -config configs/none_%i.toml")},
        {"configs/other.toml": _DECLARED},
    )
    (j,) = gate.build_report(root).judgements
    assert j.status == "template_matched_nothing"
    assert not j.ok
