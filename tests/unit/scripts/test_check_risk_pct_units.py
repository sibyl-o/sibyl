"""Tests for the risk percent-vs-fraction unit lint (#1859).

`max_position_pct` / `max_exposure_pct` and friends are FRACTIONS everywhere in
both risk paths -- the OCaml parser (`config.ml`) does a bare `Float.of_string`
with no `/100`, `position_limits.ml` multiplies equity by the value directly, and
its own default is 0.15. But 14 OCaml-consumed configs shipped whole-number
percents (`8.0`, `40.0`), so the effective caps were 800% / 4000% and position
limits never bound at any equity value.

What made it survive review is that the conventions are mixed WITHIN one
`[risk]` block: `paper_alpaca_butterfly.toml` wrote `max_position_pct = 8.0`
two lines from `max_daily_loss_pct = 0.03`, which genuinely IS a fraction.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_risk_pct_units.py"


def _run(config_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--config-dir", str(config_dir)],
        capture_output=True,
        text=True,
    )


def _write(config_dir: Path, name: str, body: str) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    p = config_dir / name
    p.write_text(body)
    return p


def test_a_whole_number_percent_is_rejected(tmp_path: Path) -> None:
    """The #1859 defect itself: 8.0 means 800% of equity."""
    _write(
        tmp_path,
        "paper_alpaca_butterfly.toml",
        "[risk]\nmax_position_pct = 8.0\nmax_exposure_pct = 40.0\n",
    )
    r = _run(tmp_path)
    assert r.returncode == 2, (
        f"expected exit 2 (detected), got {r.returncode}: {r.stdout}{r.stderr}"
    )
    assert "max_position_pct" in r.stdout
    assert "800" in r.stdout, "the message must state the effective percentage"


def test_fractions_pass(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "paper_crypto.toml",
        "[risk]\nmax_position_pct = 0.10\nmax_exposure_pct = 0.50\nmax_daily_loss_pct = 0.03\n",
    )
    r = _run(tmp_path)
    assert r.returncode == 0, f"{r.stdout}{r.stderr}"


def test_exactly_one_is_allowed(tmp_path: Path) -> None:
    """1.0 = 100% of equity. Aggressive but representable, not a unit error."""
    _write(tmp_path, "x.toml", "[risk]\nmax_exposure_pct = 1.0\n")
    assert _run(tmp_path).returncode == 0


def test_zero_and_negative_are_rejected(tmp_path: Path) -> None:
    """0 disables a cap silently; a negative one is meaningless."""
    _write(tmp_path, "neg.toml", "[risk]\nmax_exposure_pct = -0.1\n")
    assert _run(tmp_path).returncode == 2


@pytest.mark.parametrize("key", ["min_options_divergence_pct", "some_other_pct"])
def test_genuine_percent_fields_are_NOT_swept_in(tmp_path: Path, key: str) -> None:
    """Not every ``_pct`` is a fraction.

    ``min_options_divergence_pct`` defaults to 8.0 in `config/schema.py` and is a
    real percentage. A blanket "any _pct > 1.0 is wrong" rule would false-positive
    on it, and a lint that cries wolf gets deleted. The checked set is an explicit
    allowlist of the fraction-convention keys, not a name pattern.
    """
    _write(tmp_path, "x.toml", f"[risk]\n{key} = 8.0\n")
    assert _run(tmp_path).returncode == 0


def test_the_manifests_percent_convention_is_not_swept_in(tmp_path: Path) -> None:
    """The same KEY NAME carries two conventions, so scope matters.

    `max_drawdown_pct` is a fraction under `[risk]` (`config/schema.py:60`
    defaults 0.20) but a genuine PERCENT in `strategy_manifest.toml`'s
    `[[strategy]]` rows -- `trading/sleeves/kill_criteria.py:64` divides it by
    100 before use. A name-only rule flags all 10 correct manifest rows.
    """
    _write(
        tmp_path,
        "strategy_manifest.toml",
        '[[strategy]]\nname = "x"\nmax_drawdown_pct = 20.0\n',
    )
    r = _run(tmp_path)
    assert r.returncode == 0, f"manifest percent convention was flagged:\n{r.stdout}"


def test_the_real_configs_directory_is_clean() -> None:
    """The repo's own configs must pass -- this is the regression guard."""
    repo_configs = Path(__file__).resolve().parents[3] / "configs"
    r = _run(repo_configs)
    assert r.returncode == 0, f"configs/ has a percent-vs-fraction defect:\n{r.stdout}{r.stderr}"


def test_a_malformed_toml_is_reported_not_skipped(tmp_path: Path) -> None:
    """An unparseable config must fail loudly. Skipping it silently would let a
    file opt out of the gate by being broken."""
    _write(tmp_path, "bad.toml", "[risk\nmax_position_pct = 8.0\n")
    r = _run(tmp_path)
    assert r.returncode != 0
    assert "bad.toml" in r.stdout + r.stderr


# ── Panel-review findings, 2026-08-16 (#1861/#1863 round) ────────────────────


def test_the_ocaml_config_tree_is_also_clean() -> None:
    """`ocaml/configs/` holds 10 tracked TOMLs, 4 carrying these same [risk]
    keys, and they are wired into live units (`sibyl-dx-deribit-paper.service`
    reads `ocaml/configs/paper_vol_arb.toml`). Scanning only `configs/` left
    the entire OCaml-native tree unguarded."""
    repo = Path(__file__).resolve().parents[3]
    r = _run(repo / "ocaml" / "configs")
    assert r.returncode == 0, f"ocaml/configs has a unit defect:\n{r.stdout}{r.stderr}"


@pytest.mark.parametrize("key", ["max_underlying_pct", "min_margin_reserve_pct"])
def test_the_other_ocaml_fraction_keys_are_covered(tmp_path: Path, key: str) -> None:
    """Both are real `[risk]` fractions -- declared `schema.ml:29-30` (defaults
    0.30/0.30), parsed bare at `config.ml:232-240`, multiplied by equity at
    `position_limits.ml:163`/`:221`. Missing from the allowlist, a config could
    ship `30.0` (3000% of equity) undetected."""
    _write(tmp_path, "x.toml", f"[risk]\n{key} = 30.0\n")
    r = _run(tmp_path)
    assert r.returncode == 2, f"{key} = 30.0 was not flagged:\n{r.stdout}"


def test_nan_is_rejected_not_silently_clean(tmp_path: Path) -> None:
    """NaN fails BOTH ordering comparisons (`nan > 1.0` and `nan <= 0.0` are
    each False), so without an explicit finite check it sails through as clean."""
    _write(tmp_path, "x.toml", "[risk]\nmax_position_pct = nan\n")
    assert _run(tmp_path).returncode == 2


def test_a_quoted_number_keeps_the_operators_text_in_the_message(tmp_path: Path) -> None:
    """Rendering it as `nan` made a TYPE error indistinguishable from a genuine
    NaN and stripped the one detail that says what to edit."""
    _write(tmp_path, "x.toml", '[risk]\nmax_position_pct = "8.0"\n')
    r = _run(tmp_path)
    assert r.returncode == 2
    assert "'8.0'" in r.stdout, r.stdout
    assert "nan" not in r.stdout, r.stdout


def test_zero_auto_is_allowed_for_python_but_NOT_for_the_ocaml_tree(tmp_path: Path) -> None:
    """The sentinel is a property of the CONSUMER, not of the key.

    Python's `schema.py:69` documents `max_position_pct = 0` as "auto"; OCaml's
    `position_limits.ml:70` just multiplies equity by it, so a 0 there is a ZERO
    cap that blocks every order. Same literal, opposite meaning.

    Driven through `check_dir` directly because the discriminator is the flag,
    not the CLI surface — asserting on an exit code here would pass whichever
    way the flag was wired.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("crpu", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["crpu"] = mod
    spec.loader.exec_module(mod)

    _write(tmp_path, "x.toml", "[risk]\nmax_position_pct = 0.0\n")

    allowed, _ = mod.check_dir(tmp_path, allow_zero_auto=True)
    assert allowed == [], f"python tree should accept the auto sentinel: {allowed}"

    blocked, _ = mod.check_dir(tmp_path, allow_zero_auto=False)
    assert blocked, "ocaml tree must NOT accept 0.0 — there is no auto sentinel there"
    assert "must be > 0" in blocked[0]


def test_a_quoted_number_is_rejected(tmp_path: Path) -> None:
    """A quoted "8.0" is not a float to any TOML reader, so the consumer gets a
    default or a parse error rather than the cap the author intended -- and the
    numeric check would never see it."""
    _write(tmp_path, "x.toml", '[risk]\nmax_position_pct = "8.0"\n')
    assert _run(tmp_path).returncode == 2


def test_zero_is_LEGAL_for_max_position_pct(tmp_path: Path) -> None:
    """FALSE RED the panel caught: `config/schema.py:69` documents
    `max_position_pct: float = 0.0  # (0 = auto: exposure/num_contracts)`.
    0.0 is a documented SENTINEL, not a disabled cap -- flagging it would
    false-red the schema's own default, and a lint that flags a legal value is
    one an operator learns to ignore."""
    _write(tmp_path, "x.toml", "[risk]\nmax_position_pct = 0.0\n")
    r = _run(tmp_path)
    assert r.returncode == 0, f"the documented auto-sentinel was flagged:\n{r.stdout}"


def test_zero_is_still_rejected_for_other_keys(tmp_path: Path) -> None:
    """The sentinel carve-out is per-key; elsewhere 0 disables a cap silently."""
    _write(tmp_path, "x.toml", "[risk]\nmax_exposure_pct = 0.0\n")
    assert _run(tmp_path).returncode == 2
