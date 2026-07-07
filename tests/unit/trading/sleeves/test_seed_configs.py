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
