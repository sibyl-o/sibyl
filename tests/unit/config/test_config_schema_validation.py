"""Static schema validation for every TOML in configs/ (P1-7).

The audit's failure mode: 41 TOML configs ship with no runtime schema
validation. A typo in a key name (e.g. ``max_total_exposure_pct`` →
``max_total_exposed_pct``) surfaces only when the service starts and
the dataclass merger silently drops the unknown key — production loads
with default values for the field that was meant to be overridden.

These tests catch the failure pre-merge:

1. Every TOML is syntactically valid (``tomllib.loads`` succeeds).
2. Every SibylConfig-shaped TOML loads cleanly under ``strict=True`` so
   unknown keys raise rather than silently drop.

Specialized TOMLs (watchlists, research sources, twitter KOL) get the
syntax check only — they're not consumed by ``load_config``.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

CONFIGS_DIR = Path(__file__).resolve().parents[3] / "configs"


def _config_files() -> list[Path]:
    return sorted(CONFIGS_DIR.glob("*.toml"))


# Configs that are NOT consumed by ``sibyl.config.loader.load_config``.
# These are domain-specific data files (watchlists, research source
# inventories, KOL handles, sector mappings) — they have their own
# loaders and parse against narrower schemas elsewhere in the codebase.
# Listing them explicitly keeps the inventory honest: if a new file is
# added that should NOT be validated against SibylConfig, the operator
# updates this set; otherwise the default is "must validate".
_NON_SIBYLCONFIG_TOMLS: frozenset[str] = frozenset(
    {
        # Watchlists — list of tickers with optional metadata
        "equities_watchlist.toml",
        "sec_watchlist.toml",
        # KOL / scout / research configs — own loaders
        "twitter_kol.toml",
        "research_sources.toml",
        # Sector / allocation utilities — narrower schemas
        "sector_rotation.toml",
        "allocation.toml",
        # Architect / autopilot / supervisor — own dispatcher loaders
        "architect.toml",
        "autopilot.toml",
        "supervisor.toml",
        "watchdog.toml",
        "tournament.toml",
        # Backtest sweep configs — domain-specific param grids
        "backtest_sweep_equities.toml",
        "backtest_sweep_nhl.toml",
        # VRP harvesting — independent strategy config
        "vrp_harvesting.toml",
        # Basis harvesting — independent strategy config (pre-registered)
        "basis_harvest.toml",
        # Phase-4 pre-registration manifest — [[strategy]] rows, own
        # fail-closed loader (sibyl.trading.sleeves.manifest) + CI drift
        # gate in tests/unit/trading/sleeves/test_manifest.py
        "strategy_manifest.toml",
        # Shadow-mode crypto config — uses a different overlay loader
        "shadow_crypto_v16b.toml",
    }
)


# ── Syntax check (every TOML) ──────────────────────────────────────


@pytest.mark.parametrize("path", _config_files(), ids=lambda p: p.name)
def test_toml_is_syntactically_valid(path: Path) -> None:
    """Every TOML in configs/ parses cleanly — catches stray quote /
    unclosed bracket / unescaped string errors that would otherwise
    surface only when the consumer tries to load the file."""
    text = path.read_text()
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise AssertionError(f"{path.name}: TOML parse error — {exc}") from exc


def test_configs_directory_is_non_empty() -> None:
    """Sanity check — protects against accidental wipe of configs/."""
    assert len(_config_files()) >= 10, (
        f"configs/ has only {len(_config_files())} TOML files; expected ≥10"
    )


# ── SibylConfig schema validation (subset that uses the loader) ────


# Known schema-drift cases — TOMLs with field names that don't match
# the SibylConfig dataclass. Marked xfail so CI passes; the test keeps
# them on the radar via xfail(strict=True): if a future fix lands and
# the file actually validates, the xfail flips to XPASS and CI fails
# loudly to notify the operator.
#
# Each entry is (filename, sample-of-drifting-keys) so the operator
# can prioritize. Catalog generated 2026-05-02 P1-7 sweep.
_KNOWN_SCHEMA_DRIFT: dict[str, str] = {
    # TraderConfig drift — `auto_discover_contracts` should be
    # `auto_generate_contracts`.
    "paper_harvester.toml": "TraderConfig: auto_discover_contracts",
    # These configs still carry residual unknown keys beyond the now-
    # recognized ``TraderConfig.exchange`` field. Each remains xfailed
    # for its residual drift.
    "paper_copy_trader.toml": "TraderConfig drift (residual)",
    "paper_deribit.toml": "TraderConfig drift (residual)",
    "paper_kraken.toml": "TraderConfig drift (residual)",
    "paper_public.toml": "TraderConfig drift (residual)",
    "paper_economics.toml": "schema-drift (mixed)",
    "paper_all_venues.toml": "schema-drift (mixed)",
}


def _sibylconfig_files() -> list[Path]:
    return [p for p in _config_files() if p.name not in _NON_SIBYLCONFIG_TOMLS]


@pytest.mark.parametrize("path", _sibylconfig_files(), ids=lambda p: p.name)
def test_sibylconfig_loads_under_strict(path: Path, request) -> None:
    """Every config consumed by ``sibyl.config.loader.load_config`` must
    load under ``strict=True``. Strict mode raises on unknown keys
    instead of silently dropping them — catches the typo class of bug
    where a renamed field still has its old name in TOML and the
    operator's intended override is silently ignored.

    Files in ``_KNOWN_SCHEMA_DRIFT`` are xfail-marked so CI stays green
    while the inventory of known drift remains visible. Fixing any
    listed file flips xfail → XPASS, which fails CI loudly so the
    inventory stays accurate.
    """
    from sibyl.config.loader import load_config

    if path.name in _KNOWN_SCHEMA_DRIFT:
        request.applymarker(
            pytest.mark.xfail(
                strict=True,
                reason=f"known drift: {_KNOWN_SCHEMA_DRIFT[path.name]}",
            )
        )

    try:
        load_config(path, strict=True)
    except Exception as exc:
        raise AssertionError(
            f"{path.name}: failed strict schema load — {type(exc).__name__}: {exc}"
        ) from exc


def test_known_schema_drift_inventory_files_exist() -> None:
    """Same hygiene check as the non-SibylConfig exemption — every entry
    in ``_KNOWN_SCHEMA_DRIFT`` must point at an actual file. If a file is
    renamed but still listed, future drift in a same-named replacement
    would silently pass."""
    actual_names = {p.name for p in _config_files()}
    stale = set(_KNOWN_SCHEMA_DRIFT.keys()) - actual_names
    assert not stale, (
        f"_KNOWN_SCHEMA_DRIFT references missing files: {stale}. "
        f"Either restore the files or remove the entries."
    )


def test_non_sibylconfig_inventory_files_actually_exist() -> None:
    """The exemption list above is only meaningful if the named files
    exist. If a file is renamed / deleted but stays in the exemption set,
    the exemption silently masks any future reuse of that filename."""
    actual_names = {p.name for p in _config_files()}
    stale = _NON_SIBYLCONFIG_TOMLS - actual_names
    assert not stale, (
        f"Exemption list refers to files that don't exist anymore: {stale}. "
        f"Update _NON_SIBYLCONFIG_TOMLS in this test."
    )
