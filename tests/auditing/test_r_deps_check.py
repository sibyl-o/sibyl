"""Tests for sibyl.auditing.checks.r_deps."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from sibyl.auditing.checks.r_deps import (
    OPTIONAL_R_PACKAGES,
    REQUIRED_R_PACKAGES,
    _inventory_r_libraries,
    check_r_packages,
)

# ── _inventory_r_libraries (drift-detection helper) ────────────────


def test_inventory_returns_empty_when_root_missing(tmp_path: Path) -> None:
    assert _inventory_r_libraries(tmp_path / "nope") == set()


def test_inventory_picks_up_library_and_require(tmp_path: Path) -> None:
    (tmp_path / "a.R").write_text(
        "library(dplyr)\n"
        "require(loo)\n"
        "  library(brms)\n"  # leading whitespace OK
        "# library(commented) — should NOT be picked up\n"
    )
    libs = _inventory_r_libraries(tmp_path)
    assert libs == {"dplyr", "loo", "brms"}


def test_inventory_dedupes_across_files(tmp_path: Path) -> None:
    (tmp_path / "a.R").write_text("library(dplyr)\n")
    (tmp_path / "b.R").write_text("library(dplyr)\nlibrary(loo)\n")
    assert _inventory_r_libraries(tmp_path) == {"dplyr", "loo"}


def test_inventory_ignores_non_R_files(tmp_path: Path) -> None:
    (tmp_path / "x.py").write_text("library(should_not_match)\n")
    assert _inventory_r_libraries(tmp_path) == set()


# ── check_r_packages (the actual audit-check entrypoint) ───────────


def _fake_no_rscript(_cmd):  # noqa: ANN001
    return None


def test_check_returns_info_when_rscript_missing() -> None:
    with patch("sibyl.auditing.checks.r_deps.shutil.which", _fake_no_rscript):
        f = check_r_packages()
    assert f.ok is True
    assert f.severity == "info"
    assert "Rscript not on PATH" in f.summary


def test_check_returns_warn_when_packages_missing() -> None:
    """Stub the probe to simulate 2 missing packages — check fires WARN."""
    fake_probe = dict.fromkeys(REQUIRED_R_PACKAGES, "1.0.0")
    fake_probe["brms"] = None  # MISSING
    fake_probe["loo"] = None  # MISSING
    with (
        patch("sibyl.auditing.checks.r_deps.shutil.which", lambda _: "/usr/bin/Rscript"),
        patch("sibyl.auditing.checks.r_deps._probe_r_packages", return_value=fake_probe),
    ):
        f = check_r_packages()
    assert f.ok is False
    assert f.severity == "warn"
    assert "brms" in f.summary
    assert "loo" in f.summary
    assert set(f.detail["missing"]) == {"brms", "loo"}
    assert "scripts/install_gmk_r_deps.sh" in f.remediation


def test_check_skips_when_zero_installed() -> None:
    """Mac dev box has Rscript but no sibyl R deps → INFO-OK skip, not WARN.

    The check only fires drift when ≥1 of the required packages is
    already present (= host is set up to run sibyl R workflows). Without
    this heuristic the audit pipeline screams on every Mac dev box.
    """
    fake_probe = dict.fromkeys(REQUIRED_R_PACKAGES, None)
    with (
        patch("sibyl.auditing.checks.r_deps.shutil.which", lambda _: "/usr/bin/Rscript"),
        patch("sibyl.auditing.checks.r_deps._probe_r_packages", return_value=fake_probe),
    ):
        f = check_r_packages()
    assert f.ok is True
    assert f.severity == "info"
    assert "off-host" in f.summary or "not configured" in f.summary


def test_check_returns_info_when_all_present() -> None:
    fake_probe = dict.fromkeys(REQUIRED_R_PACKAGES, "1.0.0")
    with (
        patch("sibyl.auditing.checks.r_deps.shutil.which", lambda _: "/usr/bin/Rscript"),
        patch("sibyl.auditing.checks.r_deps._probe_r_packages", return_value=fake_probe),
    ):
        f = check_r_packages()
    assert f.ok is True
    assert f.severity == "info"
    assert str(len(REQUIRED_R_PACKAGES)) in f.summary


def test_check_handles_empty_probe_gracefully() -> None:
    """If Rscript runs but returns no rows (broken R install), info-skip
    rather than crash — same degraded-mode contract as the other checks."""
    with (
        patch("sibyl.auditing.checks.r_deps.shutil.which", lambda _: "/usr/bin/Rscript"),
        patch("sibyl.auditing.checks.r_deps._probe_r_packages", return_value={}),
    ):
        f = check_r_packages()
    assert f.ok is True
    assert f.severity == "info"
    assert "broken" in f.summary or "skipped" in f.summary


# ── Drift regression — keeps REQUIRED_R_PACKAGES aligned with reality ──


def test_required_packages_covers_every_library_call_in_src() -> None:
    """If a new `library(foo)` lands in an .R file under src/sibyl/
    without `foo` being added to REQUIRED_R_PACKAGES, this test fails
    and forces the operator to either add it or justify the omission."""
    referenced = _inventory_r_libraries()
    classified = set(REQUIRED_R_PACKAGES) | set(OPTIONAL_R_PACKAGES)
    new_imports = referenced - classified
    assert not new_imports, (
        f"R packages imported in src/ but not classified in r_deps.py "
        f"(add to REQUIRED_R_PACKAGES, or OPTIONAL_R_PACKAGES if a graceful-"
        f"fallback accelerator): {sorted(new_imports)}"
    )


def test_required_and_optional_tiers_are_disjoint() -> None:
    """A package is either a hard dep (WARN if missing) or a graceful
    accelerator (INFO) — never both."""
    assert not (set(REQUIRED_R_PACKAGES) & set(OPTIONAL_R_PACKAGES))


def test_optional_missing_does_not_warn_and_is_reported() -> None:
    """Accelerator (optional) packages missing → still INFO-OK, but their
    fallback state is surfaced in the summary + detail (observability, #758)."""
    fake_probe = dict.fromkeys(REQUIRED_R_PACKAGES, "1.0.0")
    fake_probe.update(dict.fromkeys(OPTIONAL_R_PACKAGES, None))  # all on fallback
    with (
        patch("sibyl.auditing.checks.r_deps.shutil.which", lambda _: "/usr/bin/Rscript"),
        patch("sibyl.auditing.checks.r_deps._probe_r_packages", return_value=fake_probe),
    ):
        f = check_r_packages()
    assert f.ok is True
    assert f.severity == "info"  # missing accelerators never WARN
    assert "fallback" in f.summary
    assert set(f.detail["accelerators_missing"]) == set(OPTIONAL_R_PACKAGES)


def test_optional_present_reported_as_live() -> None:
    """When the accelerators are installed, the check says so."""
    fake_probe = dict.fromkeys(REQUIRED_R_PACKAGES, "1.0.0")
    fake_probe.update(dict.fromkeys(OPTIONAL_R_PACKAGES, "2.0.0"))
    with (
        patch("sibyl.auditing.checks.r_deps.shutil.which", lambda _: "/usr/bin/Rscript"),
        patch("sibyl.auditing.checks.r_deps._probe_r_packages", return_value=fake_probe),
    ):
        f = check_r_packages()
    assert f.ok is True
    assert f.detail["accelerators_missing"] == []
    assert "live" in f.summary


# ── Live-repo regression ───────────────────────────────────────────


def test_live_check_runs() -> None:
    """Smoke: the real check against the live tree must not crash."""
    f = check_r_packages()
    # Either it works (info/warn) or Rscript is missing (info-skipped).
    assert f.severity in {"info", "warn"}
    if f.severity == "warn":
        assert "missing" in f.detail
