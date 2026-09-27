"""#2366: no two tracked configs may name the same checkpoint or state file.

Two books pointed at one file is #2365's failure class (one file, several writers, last
writer wins): if both of a pair ever run, they share a PnL checkpoint and, since #2365, a
signal registry beside it. Neither pair that shared one was live-live: the weather pair's
second file was the retired predecessor of gmk's config, and the alpaca pair is a template
and its target. That is precisely why this is a test and not a comment.

Every `checkpoint_path` / `state_path` value, at any depth, in every git-TRACKED `*.toml`
(configs/, deploy/, ocaml/configs/, docker/, ...), must name its own file. A path is compared
across both keys: a state file one book writes is no safer as another's checkpoint. Tracked,
not globbed: an untracked scratch TOML or a build copy is nobody's config. The one declared
exception is a staged template that is a copy-source, never run beside its target (the same
pair test_dx_owner_uniqueness.py declares as a staged replacement).

Not covered: gmk's own /etc/sibyl/*.toml, which are not in the repo.
"""

from __future__ import annotations

import subprocess
import tomllib
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
KEYS = frozenset({"checkpoint_path", "state_path"})

#: Configs allowed to share one path, each set with its reason. An exemption that no longer
#: applies (the two stopped sharing, or one is gone) fails
#: `test_every_exemption_still_applies`, so the list cannot outlive its reason.
EXEMPT: dict[frozenset[str], str] = {
    frozenset({"configs/paper_alpaca_delta_hedge.toml", "configs/paper_alpaca_dx_full.toml"}): (
        "dx_full is a staged-activation TEMPLATE whose header says `cp paper_alpaca_dx_full.toml "
        "paper_alpaca_delta_hedge.toml`: a copy-source for the one slot, never run beside it"
    ),
}


def _tracked_tomls(root: Path) -> list[str]:
    # No glob magic: git's `*` crosses `/`, so this is every tracked TOML at any depth.
    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--", "*.toml"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted(p for p in listed.split("\0") if p)


def _owners(root: Path) -> dict[str, set[str]]:
    """Every checkpoint/state path in a tracked TOML under `root` -> the configs naming it."""
    owners: dict[str, set[str]] = defaultdict(set)

    def walk(node: object, config: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in KEYS and isinstance(value, str):
                    owners[value].add(config)
                walk(value, config)
        elif isinstance(node, list):
            for item in node:
                walk(item, config)

    for config in _tracked_tomls(root):
        walk(tomllib.loads((root / config).read_text()), config)
    return dict(owners)


def _shared(owners: dict[str, set[str]]) -> dict[str, list[str]]:
    return {
        value: sorted(configs)
        for value, configs in owners.items()
        if len(configs) > 1 and frozenset(configs) not in EXEMPT
    }


def _stale_exemptions(owners: dict[str, set[str]]) -> list[list[str]]:
    # EXACTLY the pair: one of it gone, or a third config joined, and it no longer applies.
    held = {frozenset(configs) for configs in owners.values()}
    return [sorted(pair) for pair in EXEMPT if pair not in held]


def test_every_checkpoint_and_state_path_has_one_owner():
    shared = _shared(_owners(REPO))
    assert shared == {}, (
        f"configs sharing a checkpoint/state file: {shared}. Point one elsewhere, retire "
        "it, or (a template never run beside its target) declare it in EXEMPT with why."
    )


def test_every_exemption_still_applies():
    stale = _stale_exemptions(_owners(REPO))
    assert stale == [], f"{stale} no longer share exactly one path; drop or fix the exemption"


def test_the_scan_sees_the_configs_it_must():
    # A bad listing or root would make the two tests above vacuous: pin that the scan
    # reaches every tree that holds a checkpoint today, at depth, including the LIVE
    # weather book's (configs/paper_weather.toml is a byte copy of gmk's /etc one).
    owners = _owners(REPO)
    assert owners.get("data/paper_state_weather_v2.json") == {"configs/paper_weather.toml"}
    assert "deploy/config.paper-crypto.toml" in owners.get(
        "/opt/sibyl/shared/state/paper_state.json", set()
    )
    assert owners.get("data/dx_paper_vol_arb_checkpoint.json") == {
        "ocaml/configs/paper_vol_arb.toml"
    }
    assert owners.get("/app/state/paper_state.json") == {"docker/config.docker.toml"}
    assert len(owners) >= 60, len(owners)


def _repo(
    tmp_path: Path, files: dict[str, str], *, untracked: dict[str, str] | None = None
) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for rel, text in {**files, **(untracked or {})}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    subprocess.run(["git", "-C", str(tmp_path), "add", "--", *files], check=True)
    return tmp_path


def test_a_shared_path_is_caught_at_any_depth_and_across_keys(tmp_path):
    # The red for the mechanism, on files it wrote itself: two configs sharing a checkpoint
    # in different sections, and one's state_path equal to a third's checkpoint_path.
    root = _repo(
        tmp_path,
        {
            "configs/a.toml": '[trader]\ncheckpoint_path = "data/x.json"\n',
            "configs/sub/b.toml": '[general]\ncheckpoint_path = "data/x.json"\n',
            "configs/c.toml": '[book]\nstate_path = "data/y.json"\n',
            "ocaml/configs/d.toml": '[[books]]\ncheckpoint_path = "data/y.json"\n',
            "configs/e.toml": '[trader]\ncheckpoint_path = "data/z.json"\n',
        },
    )
    assert _shared(_owners(root)) == {
        "data/x.json": ["configs/a.toml", "configs/sub/b.toml"],
        "data/y.json": ["configs/c.toml", "ocaml/configs/d.toml"],
    }


def test_control_an_untracked_toml_is_nobodys_config(tmp_path):
    root = _repo(
        tmp_path,
        {"configs/a.toml": '[trader]\ncheckpoint_path = "data/x.json"\n'},
        untracked={"configs/scratch.toml": '[trader]\ncheckpoint_path = "data/x.json"\n'},
    )
    assert _owners(root) == {"data/x.json": {"configs/a.toml"}}


def test_control_an_exempt_pair_is_not_reported(tmp_path):
    root = _repo(
        tmp_path,
        {
            f"configs/{name}": '[general]\ncheckpoint_path = "data/c.json"\n'
            for name in ("paper_alpaca_delta_hedge.toml", "paper_alpaca_dx_full.toml")
        },
    )
    owners = _owners(root)
    assert _shared(owners) == {}
    assert _stale_exemptions(owners) == []


_ALPACA = '[general]\ncheckpoint_path = "data/dx_paper_alpaca_checkpoint.json"\n'


def test_an_exemption_covers_its_exact_pair_and_nothing_more(tmp_path):
    # A third book on the pair's checkpoint is a new sharer, not part of the template story.
    root = _repo(
        tmp_path,
        {
            "configs/paper_alpaca_delta_hedge.toml": _ALPACA,
            "configs/paper_alpaca_dx_full.toml": _ALPACA,
            "configs/paper_alpaca_new_book.toml": _ALPACA,
        },
    )
    owners = _owners(root)
    assert _shared(owners) == {
        "data/dx_paper_alpaca_checkpoint.json": [
            "configs/paper_alpaca_delta_hedge.toml",
            "configs/paper_alpaca_dx_full.toml",
            "configs/paper_alpaca_new_book.toml",
        ]
    }
    assert _stale_exemptions(owners) == [sorted(next(iter(EXEMPT)))]


def test_an_exemption_goes_stale_when_one_of_its_pair_is_gone(tmp_path):
    root = _repo(tmp_path, {"configs/paper_alpaca_delta_hedge.toml": _ALPACA})
    assert _stale_exemptions(_owners(root)) == [
        ["configs/paper_alpaca_delta_hedge.toml", "configs/paper_alpaca_dx_full.toml"]
    ]
