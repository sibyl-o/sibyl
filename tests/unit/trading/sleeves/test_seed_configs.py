"""Every active OCaml manifest row has a micro-sized paper config (drift gate)."""

import tomllib
from pathlib import Path

from sibyl.trading.sleeves.manifest import DEFAULT_MANIFEST_PATH, get_active, load_manifest

_REPO_ROOT = Path(__file__).resolve().parents[4]
MICRO_BASE_CENTS = 1_000_000  # == options_sleeve.CAPITAL_BASE_CENTS ($10k)


def _active_ocaml_names():
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    return [r.name for r in get_active(rows, runner="ocaml")]


def test_every_active_ocaml_row_has_a_config():
    missing = [
        n
        for n in _active_ocaml_names()
        if not (_REPO_ROOT / f"configs/paper_alpaca_{n}.toml").exists()
    ]
    assert not missing, f"active OCaml rows without configs: {missing}"


def test_seed_configs_are_micro_sized_with_own_checkpoint():
    seen_checkpoints = set()
    for n in _active_ocaml_names():
        cfg = tomllib.loads((_REPO_ROOT / f"configs/paper_alpaca_{n}.toml").read_text())
        assert cfg["risk"]["initial_balance_cents"] == MICRO_BASE_CENTS, n
        assert cfg["exchange"]["paper_mode"] is True, n
        assert cfg["general"]["mode"] == "paper", n
        ckpt = cfg["general"]["checkpoint_path"]
        assert ckpt == f"data/dx_paper_alpaca_{n}_checkpoint.json", n
        assert ckpt not in seen_checkpoints, f"duplicate checkpoint: {ckpt}"
        seen_checkpoints.add(ckpt)


def test_micro_base_matches_sleeve_capital_base():
    from sibyl.trading.sleeves.options_sleeve import CAPITAL_BASE_CENTS

    assert MICRO_BASE_CENTS == CAPITAL_BASE_CENTS


def test_instruments_array_is_single_line():
    """`ocaml/lib/config/config.ml::parse_toml` is line-oriented: any line
    without an `=` is silently dropped. A multi-line `instruments = [...]`
    array therefore parses through the real OCaml loader as one bogus "["
    instrument (the `[` value fails `parse_string_list`'s bracket-matched
    prefix/suffix check and falls through to `[s]`), not the intended
    ticker list — the arm then "runs healthy" trading a nonexistent symbol.
    Every seed config's `instruments = [...]` array must therefore fit on
    one line, with the closing `]` on the same line as the opening `[`.
    """
    for n in _active_ocaml_names():
        text = (_REPO_ROOT / f"configs/paper_alpaca_{n}.toml").read_text()
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("instruments") and "[" in stripped:
                assert "]" in stripped, (
                    f"{n}: multi-line `instruments = [` array — the OCaml "
                    f"parse_toml is line-oriented and would parse this as a "
                    f"single bogus '[' instrument: {line!r}"
                )
