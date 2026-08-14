"""Tests for scripts/tournament_runner.py — materialize + list."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from typer.testing import CliRunner

try:
    import tomllib
except ImportError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]


# Import the module by path (scripts/ isn't a package).
_MOD_PATH = Path(__file__).resolve().parents[3] / "scripts" / "tournament_runner.py"
_spec = importlib.util.spec_from_file_location("tournament_runner", _MOD_PATH)
assert _spec and _spec.loader
tournament_runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tournament_runner)  # type: ignore[union-attr]


runner = CliRunner()


# ----------------------------------------------------------------- fixtures


@pytest.fixture()
def tournament_toml(tmp_path: Path) -> Path:
    toml = tmp_path / "tournament.toml"
    toml.write_text(
        """
[[variants.crypto]]
name = "crypto_a"
model_id = "crypto_v16b"
kelly_cap = 0.15
edge_gate_bps = 25

[[variants.crypto]]
name = "crypto_b"
model_id = "crypto_v16b"
kelly_cap = 0.30
edge_gate_bps = 5

[[variants.equities]]
name = "equities_a"
model_id = "equities_v7"
kelly_cap = 0.10
"""
    )
    return toml


# -------------------------------------------------------------------- tests


def test_materialize_writes_one_toml_per_variant(tmp_path: Path, tournament_toml: Path) -> None:
    """Each [[variants.<domain>]] row produces a matching TOML file."""
    out_dir = tmp_path / "out"
    result = runner.invoke(
        tournament_runner.app,
        ["materialize", "--output-dir", str(out_dir), "--config", str(tournament_toml)],
    )
    assert result.exit_code == 0, result.output
    assert (out_dir / "crypto_a.toml").is_file()
    assert (out_dir / "crypto_b.toml").is_file()
    assert (out_dir / "equities_a.toml").is_file()


def test_materialize_applies_overrides(tmp_path: Path, tournament_toml: Path) -> None:
    """The per-variant TOML contains the overridden Kelly cap + edge gate."""
    out_dir = tmp_path / "out"
    result = runner.invoke(
        tournament_runner.app,
        ["materialize", "--output-dir", str(out_dir), "--config", str(tournament_toml)],
    )
    assert result.exit_code == 0, result.output

    with open(out_dir / "crypto_a.toml", "rb") as f:
        variant = tomllib.load(f)
    assert variant["trader"]["model_id"] == "crypto_v16b"
    assert variant["trader"]["domain"] == "crypto"
    assert variant["strategy"]["directional"]["kelly_fraction_cap"] == pytest.approx(0.15)
    assert variant["strategy"]["directional"]["min_edge_cents"] == 25
    # Each variant gets its own checkpoint path (keyed by variant name).
    assert variant["trader"]["checkpoint_path"].endswith("crypto_a/paper_state.json")
    assert variant["tournament"]["variant_name"] == "crypto_a"


def test_list_prints_all_variants(tmp_path: Path, tournament_toml: Path) -> None:
    """`tournament_runner list` enumerates every configured variant."""
    result = runner.invoke(tournament_runner.app, ["list", "--config", str(tournament_toml)])
    assert result.exit_code == 0, result.output
    assert "crypto_a" in result.output
    assert "crypto_b" in result.output
    assert "equities_a" in result.output
    assert "3 variant(s)" in result.output


def test_missing_base_config_falls_back_to_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Materializing a variant for an unknown domain still works."""
    toml = tmp_path / "tournament.toml"
    toml.write_text(
        """
[[variants.nonexistent_domain]]
name = "ghost_variant"
model_id = "ghost_v1"
"""
    )
    # Redirect REPO_ROOT so the base-config lookup misses.
    monkeypatch.setattr(tournament_runner, "REPO_ROOT", tmp_path)
    out_dir = tmp_path / "out"
    result = runner.invoke(
        tournament_runner.app,
        ["materialize", "--output-dir", str(out_dir), "--config", str(toml)],
    )
    assert result.exit_code == 0, result.output
    assert (out_dir / "ghost_variant.toml").is_file()
    with open(out_dir / "ghost_variant.toml", "rb") as f:
        variant = tomllib.load(f)
    # Skeleton defaults are preserved.
    assert variant["trader"]["domain"] == "nonexistent_domain"
    assert variant["trader"]["model_id"] == "ghost_v1"


def test_unsafe_variant_name_rejected(tmp_path: Path) -> None:
    """Names with `/`, spaces, or `..` must be rejected up-front."""
    toml = tmp_path / "tournament.toml"
    toml.write_text(
        """
[[variants.crypto]]
name = "bad/name"
model_id = "crypto_v16b"
"""
    )
    result = runner.invoke(
        tournament_runner.app,
        ["materialize", "--output-dir", str(tmp_path / "out"), "--config", str(toml)],
    )
    assert result.exit_code != 0
    # Typer surfaces the exception via result.exception; message is in the
    # raised ValueError (not written to stdout/stderr by default).
    assert result.exception is not None
    assert "shell-safe" in str(result.exception) or "bad/name" in str(result.exception)


def test_duplicate_variant_name_rejected(tmp_path: Path) -> None:
    """Two variants with the same name (even across domains) must fail."""
    toml = tmp_path / "tournament.toml"
    toml.write_text(
        """
[[variants.crypto]]
name = "shared_name"
model_id = "crypto_v16b"

[[variants.equities]]
name = "shared_name"
model_id = "equities_v7"
"""
    )
    result = runner.invoke(
        tournament_runner.app,
        ["materialize", "--output-dir", str(tmp_path / "out"), "--config", str(toml)],
    )
    assert result.exit_code != 0
    assert result.exception is not None
    assert "Duplicate" in str(result.exception) or "shared_name" in str(result.exception)


def test_default_output_dir_is_durable_not_tmpfs():
    """2026-08-14: /tmp is tmpfs on gmk — a reboot wiped the materialized
    variant TOMLs and the @ units raced the boot-time re-materialize timer
    (After= does not wait for a TIMER-activated unit), permanently failing on
    StartLimitBurst when boot was slow. The materialized configs must live on
    a durable path; only run-scratch belongs under /tmp."""
    assert str(tournament_runner.DEFAULT_OUTPUT_DIR) == "/var/lib/sibyl/tournament"


def test_materialize_prunes_variants_removed_from_the_spec(tmp_path):
    """Panel of #1804 (Kimi): on tmpfs, reboot was the de facto pruner — a
    variant deleted from tournament.toml never re-materialized, so its @ unit
    failed ExecStartPre and stopped. On the durable path a stale TOML persists
    and an enabled-but-retired variant would keep trading across reboots.
    Materialize owns the output dir: it must remove *.toml not in the spec."""
    toml = tmp_path / "tournament.toml"
    toml.write_text(
        """
[[variants.crypto]]
name = "keeper"
model_id = "crypto_v16b"
"""
    )
    out = tmp_path / "out"
    out.mkdir()
    (out / "retired_variant.toml").write_text("# stale\n")
    (out / "not_a_config.txt").write_text("untouched\n")

    result = runner.invoke(
        tournament_runner.app,
        ["materialize", "--output-dir", str(out), "--config", str(toml)],
    )
    assert result.exit_code == 0, result.output
    assert (out / "keeper.toml").exists()
    assert not (out / "retired_variant.toml").exists()
    assert (out / "not_a_config.txt").exists()  # only *.toml is ours to prune


def test_deploy_files_agree_on_the_durable_path():
    """The durable path lives in FOUR independently-maintained files; drift in
    any one either revives the tmpfs race or breaks the sibyl-user write
    (panel of #1804). String-pin them all to the Python constant."""
    durable = str(tournament_runner.DEFAULT_OUTPUT_DIR)
    repo = Path(__file__).resolve().parents[3]

    template = (repo / "deploy/systemd/sibyl-tournament@.service").read_text()
    assert f"{durable}/%i.toml" in template
    assert "/tmp/sibyl-tournament/%i.toml" not in template

    tmpfiles = (repo / "deploy/tmpfiles.d/sibyl.conf").read_text()
    durable_lines = [ln for ln in tmpfiles.splitlines() if ln.startswith("d ") and durable in ln]
    assert durable_lines, "tmpfiles must pre-create the durable dir (sibyl-owned)"
    assert all(
        "sibyl sibyl -" in ln.replace("  ", " ") or ln.rstrip().endswith("-")
        for ln in durable_lines
    )

    zombie = (repo / "scripts/zombie_check.sh").read_text()
    assert f'"{durable}/"' in zombie
    assert '"/tmp/sibyl-tournament/"' not in zombie
