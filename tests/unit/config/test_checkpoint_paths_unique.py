"""#2366: no two tracked configs may name the same checkpoint or state file.

Two books pointed at one file is #2365's failure class (one file, several writers, last
writer wins): if both of a pair ever run, they share a PnL checkpoint and, since #2365, a
signal registry beside it. Neither pair that shared one was live-live: the weather pair's
second file was the retired predecessor of gmk's config, and the alpaca pair is a template
and its target. That is precisely why this is a test and not a comment.

Every `checkpoint_path` / `state_path` value, at any depth, in every git-TRACKED `*.toml`
(configs/, deploy/, ocaml/configs/, docker/, ...), must name its own file. A path is compared
across both keys: a state file one book writes is no safer as another's checkpoint. One
config naming one file twice (under both keys, or in two `[[books]]`) is the same class. Paths
are compared as FILES, not strings (`_canonical`). Tracked, not globbed: an untracked scratch
TOML or a build copy is nobody's config. The one declared exception is a staged template that
is a copy-source, never run beside its target (the same pair test_dx_owner_uniqueness.py
declares as a staged replacement).

Not covered: gmk's own /etc/sibyl/*.toml, which are not in the repo.
"""

from __future__ import annotations

import posixpath
import subprocess
import sys
import tomllib
from collections import defaultdict
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
KEYS = frozenset({"checkpoint_path", "state_path"})

#: Where a relative path is read from: 268 of the 279 tracked `WorkingDirectory=` lines under
#: deploy/ are `/home/sibyl/sibyl` or `%h/sibyl` (the sibyl user's home), so `data/x.json`
#: and `/home/sibyl/sibyl/data/x.json` are one file.
RUNTIME_ROOT = "/home/sibyl/sibyl/"

#: Configs allowed to share one path, each set with its reason. An exemption that no longer
#: applies (the two stopped sharing, one is gone, a third joined, or they share a second
#: path) fails `test_every_exemption_still_applies`, so the list cannot outlive its reason.
EXEMPT: dict[frozenset[str], str] = {
    frozenset({"configs/paper_alpaca_delta_hedge.toml", "configs/paper_alpaca_dx_full.toml"}): (
        "dx_full is a staged-activation TEMPLATE whose header says `cp paper_alpaca_dx_full.toml "
        "paper_alpaca_delta_hedge.toml`: a copy-source for the one slot, never run beside it"
    ),
}


def _canonical(value: str) -> str:
    """One spelling per file: the path the process opens, from the runtime root.

    A relative value is joined to the root BEFORE it is normalised, so `../outside.json`
    and `/home/sibyl/outside.json` are one file; an absolute value stands alone. A leading
    `//` is one `/` (Linux), though `normpath` keeps it. A result under the root is then
    made repo-relative, so `data/x.json` and `/home/sibyl/sibyl/data/x.json` match.

    `~` is NOT expanded, because no reader of either key expands it: live_trader opens
    `Path(checkpoint_path)` and the OCaml engine's `Checkpoint.load ~path` reads the string
    raw, so `~/x.json` names a directory literally called `~`. Not modelled: the two DX
    units whose WorkingDirectory is /home/sibyl/sibyl/ocaml read a relative path against
    ocaml/, not the repo root (the review's verify: no tracked config run from ocaml/
    names a relative path).
    """
    path = posixpath.normpath(posixpath.join(RUNTIME_ROOT, value))
    if path.startswith("//"):
        path = "/" + path.lstrip("/")
    return path.removeprefix(RUNTIME_ROOT)


def _tracked_tomls(root: Path) -> list[str]:
    # No glob magic: git's `*` crosses `/`, so this is every tracked TOML at any depth.
    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--", "*.toml"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted(p for p in listed.split("\0") if p)


def _owners(root: Path) -> dict[str, list[str]]:
    """Every checkpoint/state file in a tracked TOML under `root` -> the configs naming it,
    once per mention, so a config naming one file twice is listed twice."""
    owners: dict[str, list[str]] = defaultdict(list)

    def walk(node: object, config: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in KEYS:
                    if not isinstance(value, str):
                        # A value no reader can open is a broken config, not a skip.
                        raise TypeError(f"{config}: {key} = {value!r} is not a path")
                    # "" is no file: live_trader.py:1725 reads it as "no checkpoint".
                    if value:
                        owners[_canonical(value)].append(config)
                walk(value, config)
        elif isinstance(node, list):
            for item in node:
                walk(item, config)

    for config in _tracked_tomls(root):
        walk(tomllib.loads((root / config).read_text()), config)
    return {path: sorted(configs) for path, configs in owners.items()}


def _is_exempt(configs: list[str]) -> bool:
    # The exact pair, each config once: a repeat or a third config is a new sharer.
    return any(configs == sorted(pair) for pair in EXEMPT)


def _shared(owners: dict[str, list[str]]) -> dict[str, list[str]]:
    return {
        path: configs
        for path, configs in owners.items()
        if len(configs) > 1 and not _is_exempt(configs)
    }


def _stale_exemptions(owners: dict[str, list[str]]) -> list[list[str]]:
    # An exemption covers ONE shared file: none (one gone, a third joined, or they stopped
    # sharing) or two (a second shared file would ride on the first's reason) is stale.
    return [
        sorted(pair)
        for pair in EXEMPT
        if sum(configs == sorted(pair) for configs in owners.values()) != 1
    ]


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
    # weather book's (configs/paper_weather.toml is what scripts/sync_configs.sh copies to
    # gmk's /etc/sibyl/).
    owners = _owners(REPO)
    assert owners.get("data/paper_state_weather_v2.json") == ["configs/paper_weather.toml"]
    assert owners.get("/opt/sibyl/shared/state/paper_state.json") == [
        "deploy/config.paper-crypto.toml"
    ]
    assert owners.get("data/dx_paper_vol_arb_checkpoint.json") == [
        "ocaml/configs/paper_vol_arb.toml"
    ]
    assert owners.get("/app/state/paper_state.json") == ["docker/config.docker.toml"]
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
    # in different sections, one at the repo root, and one's state_path equal to a third's
    # checkpoint_path.
    root = _repo(
        tmp_path,
        {
            "configs/a.toml": '[trader]\ncheckpoint_path = "data/x.json"\n',
            "configs/sub/b.toml": '[general]\ncheckpoint_path = "data/x.json"\n',
            "root.toml": 'checkpoint_path = "data/w.json"\n',
            "configs/w.toml": '[trader]\ncheckpoint_path = "data/w.json"\n',
            "configs/c.toml": '[book]\nstate_path = "data/y.json"\n',
            "ocaml/configs/d.toml": '[[books]]\ncheckpoint_path = "data/y.json"\n',
            "configs/e.toml": '[trader]\ncheckpoint_path = "data/z.json"\n',
        },
    )
    assert _shared(_owners(root)) == {
        "data/x.json": ["configs/a.toml", "configs/sub/b.toml"],
        "data/w.json": ["configs/w.toml", "root.toml"],
        "data/y.json": ["configs/c.toml", "ocaml/configs/d.toml"],
    }


_SPELLINGS = [
    "./data/x.json",
    "data//x.json",
    "data/./x.json",
    "data/../data/x.json",
    "/home/sibyl/sibyl/data/x.json",
    "/home/sibyl/sibyl/./data/../data/x.json",
    "//home/sibyl/sibyl/data/x.json",
    "../sibyl/data/x.json",  # out of the root and back in
]


@pytest.mark.parametrize("spelling", _SPELLINGS)
@pytest.mark.parametrize(
    ("key_a", "key_b"), [("checkpoint_path", "state_path"), ("state_path", "checkpoint_path")]
)
def test_one_file_spelled_two_ways_is_one_file(tmp_path, spelling, key_a, key_b):
    root = _repo(
        tmp_path,
        {
            "configs/a.toml": f'[trader]\n{key_a} = "data/x.json"\n',
            "configs/b.toml": f'[trader]\n{key_b} = "{spelling}"\n',
        },
    )
    assert _shared(_owners(root)) == {"data/x.json": ["configs/a.toml", "configs/b.toml"]}


@pytest.mark.parametrize("absolute", ["/home/sibyl/outside.json", "//home/sibyl/outside.json"])
@pytest.mark.parametrize("relative_first", [True, False], ids=["relative-a", "relative-b"])
def test_a_relative_path_out_of_the_root_is_the_absolute_file_it_names(
    tmp_path, absolute, relative_first
):
    # `../outside.json`, read from /home/sibyl/sibyl, IS /home/sibyl/outside.json: the
    # relative value is joined to the root before it is normalised, whichever config holds it.
    spellings = ["../outside.json", absolute]
    if not relative_first:
        spellings.reverse()
    root = _repo(
        tmp_path,
        {
            "configs/a.toml": f'[trader]\ncheckpoint_path = "{spellings[0]}"\n',
            "configs/b.toml": f'[book]\nstate_path = "{spellings[1]}"\n',
        },
    )
    assert _shared(_owners(root)) == {
        "/home/sibyl/outside.json": ["configs/a.toml", "configs/b.toml"]
    }


@pytest.mark.parametrize("other", ["/data/x.json", "2/data/x.json", "data/x.json"])
def test_the_root_is_stripped_only_at_a_path_boundary(tmp_path, other):
    """`/home/sibyl/sibyl2/` is not under `/home/sibyl/sibyl/`: stripping the root as a
    bare string prefix would turn it into `/data/x.json` or `2/data/x.json` and merge it
    with a config naming either."""
    assert _canonical("/home/sibyl/sibyl2/data/x.json") == "/home/sibyl/sibyl2/data/x.json"
    root = _repo(
        tmp_path,
        {
            "configs/a.toml": '[trader]\ncheckpoint_path = "/home/sibyl/sibyl2/data/x.json"\n',
            "configs/b.toml": f'[trader]\ncheckpoint_path = "{other}"\n',
        },
    )
    assert _shared(_owners(root)) == {}


@pytest.mark.parametrize(
    "other",
    [
        "~/sibyl/data/x.json",  # no reader expands `~`
        "/home/sibyl/sibyl2/data/x.json",  # the root ends at a `/`, not mid-name
        "/data/x.json",  # absolute is not repo-relative
        "ocaml/data/x.json",
    ],
)
def test_control_a_different_file_is_not_merged(tmp_path, monkeypatch, other):
    # gmk's HOME, so a `~` that were expanded would land on the runtime root and merge.
    monkeypatch.setenv("HOME", "/home/sibyl")
    root = _repo(
        tmp_path,
        {
            "configs/a.toml": '[trader]\ncheckpoint_path = "data/x.json"\n',
            "configs/b.toml": f'[trader]\ncheckpoint_path = "{other}"\n',
        },
    )
    assert _shared(_owners(root)) == {}


@pytest.mark.parametrize(
    "text",
    [
        '[trader]\ncheckpoint_path = "data/x.json"\nstate_path = "data/x.json"\n',
        '[[books]]\nstate_path = "data/x.json"\n[[books]]\nstate_path = "./data/x.json"\n',
    ],
    ids=["both-keys", "two-books"],
)
def test_one_config_naming_one_file_twice_is_two_writers(tmp_path, text):
    root = _repo(tmp_path, {"configs/a.toml": text})
    assert _shared(_owners(root)) == {"data/x.json": ["configs/a.toml", "configs/a.toml"]}


@pytest.mark.parametrize("value", ["5", "true", '["data/x.json"]', '{ path = "data/x.json" }'])
def test_a_value_that_is_not_a_path_is_a_named_failure(tmp_path, value):
    root = _repo(tmp_path, {"configs/a.toml": f"[trader]\nstate_path = {value}\n"})
    with pytest.raises(TypeError, match=r"configs/a\.toml: state_path = .* is not a path"):
        _owners(root)


def test_control_an_empty_path_is_no_file(tmp_path):
    root = _repo(
        tmp_path,
        {
            "configs/a.toml": '[trader]\ncheckpoint_path = ""\n',
            "configs/b.toml": '[trader]\ncheckpoint_path = ""\n',
        },
    )
    assert _owners(root) == {}


def test_control_an_untracked_toml_is_nobodys_config(tmp_path):
    root = _repo(
        tmp_path,
        {"configs/a.toml": '[trader]\ncheckpoint_path = "data/x.json"\n'},
        untracked={"configs/scratch.toml": '[trader]\ncheckpoint_path = "data/x.json"\n'},
    )
    assert _owners(root) == {"data/x.json": ["configs/a.toml"]}


_ALPACA = '[general]\ncheckpoint_path = "data/dx_paper_alpaca_checkpoint.json"\n'
_PAIR = ["configs/paper_alpaca_delta_hedge.toml", "configs/paper_alpaca_dx_full.toml"]


def test_control_an_exempt_pair_is_not_reported(tmp_path):
    root = _repo(tmp_path, dict.fromkeys(_PAIR, _ALPACA))
    owners = _owners(root)
    assert _shared(owners) == {}
    assert _stale_exemptions(owners) == []


def test_an_exemption_covers_its_exact_pair_and_nothing_more(tmp_path):
    # A third book on the pair's checkpoint is a new sharer, not part of the template story.
    root = _repo(
        tmp_path, {**dict.fromkeys(_PAIR, _ALPACA), "configs/paper_alpaca_new.toml": _ALPACA}
    )
    owners = _owners(root)
    assert _shared(owners) == {
        "data/dx_paper_alpaca_checkpoint.json": [*_PAIR, "configs/paper_alpaca_new.toml"]
    }
    assert _stale_exemptions(owners) == [_PAIR]


def test_an_exemption_goes_stale_when_one_of_its_pair_is_gone(tmp_path):
    root = _repo(tmp_path, {_PAIR[0]: _ALPACA})
    assert _stale_exemptions(_owners(root)) == [_PAIR]


def test_an_exemption_goes_stale_when_the_pair_stops_sharing(tmp_path):
    root = _repo(
        tmp_path,
        {_PAIR[0]: _ALPACA, _PAIR[1]: '[general]\ncheckpoint_path = "data/dx_full.json"\n'},
    )
    owners = _owners(root)
    assert _shared(owners) == {}
    assert _stale_exemptions(owners) == [_PAIR]


def test_an_exemption_covers_one_shared_file_not_two(tmp_path):
    # Both files of the pair also sharing a state file: the template story explains one
    # shared checkpoint, and a second shared file would otherwise ride on it unreported.
    both = _ALPACA + 'state_path = "data/dx_alpaca_state.json"\n'
    owners = _owners(_repo(tmp_path, dict.fromkeys(_PAIR, both)))
    assert _stale_exemptions(owners) == [_PAIR]


def test_an_exempt_pair_member_naming_the_file_twice_is_reported(tmp_path):
    # The exemption is for two books on one file, not for a third writer inside one of them.
    twice = _ALPACA + 'state_path = "data/dx_paper_alpaca_checkpoint.json"\n'
    owners = _owners(_repo(tmp_path, {_PAIR[0]: twice, _PAIR[1]: _ALPACA}))
    assert _shared(owners) == {"data/dx_paper_alpaca_checkpoint.json": [_PAIR[0], *_PAIR]}


# ── the two enforcement tests, driven: a collision in the scanned repo must fail THEM ──


def test_the_enforcement_test_fails_on_a_collision(tmp_path, monkeypatch):
    root = _repo(
        tmp_path,
        {
            "configs/a.toml": '[trader]\ncheckpoint_path = "data/x.json"\n',
            "configs/b.toml": '[book]\nstate_path = "./data/x.json"\n',
        },
    )
    monkeypatch.setattr(sys.modules[__name__], "REPO", root)
    with pytest.raises(
        AssertionError, match=r"'data/x\.json': \['configs/a\.toml', 'configs/b\.toml'\]"
    ):
        test_every_checkpoint_and_state_path_has_one_owner()


def test_the_exemption_test_fails_on_a_stale_exemption(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "REPO", _repo(tmp_path, {_PAIR[0]: _ALPACA}))
    with pytest.raises(AssertionError, match="no longer share exactly one path"):
        test_every_exemption_still_applies()
