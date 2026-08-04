"""A domain is an identity — never a string that merely came out of a filename.

`paper_state.json` used to parse to the literal domain `"state.json"`, because the
rule was spelled `name.removeprefix("paper_").removesuffix("_state.json")` and for
that one name the two affixes OVERLAP: the prefix strip leaves `state.json`, and the
suffix strip then finds no `_state.json` to remove.

It was written that way in FOUR places — `live_trader._process_ledger_domain`,
`cli.factory`, `scripts/paper_ledger_soak`, `monitoring.portal_routes` — so the
producer and the consumers agreed on the wrong answer and nothing ever looked
inconsistent. Measured on live gmk 2026-08-04: 257 crypto fills (136 KXETH + 121
KXBTC) sat under `domain='state.json'`, invisible to every per-domain reader.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from sibyl.learning.paper_ledger import domain_from_checkpoint_path

_REPO = Path(__file__).resolve().parents[3]


class TestTheOverlapBug:
    def test_paper_state_json_yields_no_domain(self):
        """THE regression. `paper_` + `_state.json` with nothing between them is not
        a book called "state" — it is a name this rule cannot read."""
        assert domain_from_checkpoint_path("data/equities_v8c/paper_state.json") is None

    def test_a_truthiness_guard_would_not_have_caught_it(self):
        """`cli.factory` already had `if book: return book`. It did not help, because
        the bad value is a non-empty string. Pinned so nobody 'simplifies' the length
        check back into a truthiness check."""
        name = "paper_state.json"
        naive = name.removeprefix("paper_").removesuffix("_state.json")
        assert naive == "state.json"
        assert bool(naive) is True
        assert domain_from_checkpoint_path(f"data/{name}") is None

    def test_an_empty_middle_segment_also_yields_none(self):
        assert domain_from_checkpoint_path("data/paper__state.json") is None


class TestRealBooksStillResolve:
    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("data/paper_crypto_state.json", "crypto"),
            ("data/paper_weather_ensemble_state.json", "weather_ensemble"),
            ("data/paper_equities_250d_state.json", "equities_250d"),
            ("data/paper_mlb_state.json", "mlb"),
            ("data/paper_nfl_state.json", "nfl"),
        ],
    )
    def test_known_books(self, path, expected):
        assert domain_from_checkpoint_path(path) == expected


class TestItRefusesToGuess:
    @pytest.mark.parametrize(
        "path",
        [
            "",
            None,
            "data/live_state.json",  # no `paper_` prefix
            "data/dx_paper_alpaca_checkpoint.json",  # different scheme entirely
            "data/regime/state.json",  # not a trading checkpoint at all
        ],
    )
    def test_unreadable_names_return_none(self, path):
        assert domain_from_checkpoint_path(path) is None

    def test_paper_state_X_is_NOT_inferred(self):
        """`data/paper_state_weather_v2.json` is the LIVE weather book, and its name
        is `paper_state_<X>`, not `paper_<X>_state`. Returning None sends the caller
        to per-contract resolution, which gets it right. Guessing `weather_v2` from
        the filename would be a plausible-looking answer with nothing behind it —
        and that book currently works BY LUCK, which is worth not disturbing."""
        assert domain_from_checkpoint_path("data/paper_state_weather_v2.json") is None


def _configured_checkpoints() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for cfg in sorted((_REPO / "configs").glob("*.toml")):
        try:
            data = tomllib.loads(cfg.read_text())
        except Exception:  # noqa: BLE001 — a malformed config is another test's job
            continue
        trader = data.get("trader") or {}
        cp = trader.get("checkpoint_path") or data.get("checkpoint_path")
        if isinstance(cp, str) and cp:
            out.append((cfg.name, cp))
    return out


class TestEveryConfiguredBook:
    """The check that would have caught this before it reached the ledger.

    Table-driven over the REAL configs rather than a hand-list, so a new book with an
    unreadable checkpoint name fails here instead of silently minting a phantom
    domain in production.
    """

    def test_the_sweep_finds_configs(self):
        assert _configured_checkpoints(), "no configs discovered — the sweep is inert"

    def test_no_config_resolves_to_a_filename(self):
        offenders = [
            (name, cp, got)
            for name, cp in _configured_checkpoints()
            if (got := domain_from_checkpoint_path(cp)) and "." in got
        ]
        assert not offenders, (
            "a checkpoint path resolved to something containing a dot — that is a "
            f"filename being used as a domain identity: {offenders}"
        )

    def test_no_config_resolves_to_a_path_separator(self):
        offenders = [
            (name, cp, got)
            for name, cp in _configured_checkpoints()
            if (got := domain_from_checkpoint_path(cp)) and "/" in got
        ]
        assert not offenders, offenders


class TestTheOneImplementation:
    """The duplication was the real defect: four copies cannot disagree loudly."""

    @pytest.mark.parametrize(
        "module",
        [
            "src/sibyl/execution/live_trader.py",
            "src/sibyl/cli/factory.py",
            "scripts/paper_ledger_soak.py",
        ],
    )
    def test_no_module_reimplements_the_parse(self, module):
        src = (_REPO / module).read_text()
        assert 'removeprefix("paper_")' not in src, (
            f"{module} re-implements the checkpoint→domain parse; use "
            "paper_ledger.domain_from_checkpoint_path so producer and consumer "
            "cannot drift"
        )
