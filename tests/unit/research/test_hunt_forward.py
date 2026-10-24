"""sibyl.research.hunt_forward: registration bundles and the daily look's ready gate."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt_forward as hf

FP = "e" * 64
SPEC = {"domain": "weather", "name": "s", "signal": {"rule_ref": "x"}}
CARD = {"season_id": "wx-fwd", "numbers": [{"value": 3, "cite": "P001"}]}


def _bytes(**over: Any) -> bytes:
    kw = {"fingerprint": FP, "spec": SPEC, "card": CARD,
          "rule_ref": "sibyl.research.hunt_rules:buy_low"}  # fmt: skip
    kw.update(over)
    return hf.bundle_bytes(**kw)


# ── the bundle ─────────────────────────────────────────────────────────────────


def test_a_bundle_is_canonical_bytes() -> None:
    a = _bytes()
    b = _bytes(spec=dict(reversed(list(SPEC.items()))), card=dict(reversed(list(CARD.items()))))
    assert a == b and a.endswith(b"\n") and b"\n" not in a[:-1] and b" " not in a
    body = json.loads(a)
    assert body == {"bundle_version": hf.BUNDLE_VERSION, "fingerprint": FP, "spec": SPEC,
                    "card": CARD, "rule_ref": "sibyl.research.hunt_rules:buy_low"}  # fmt: skip
    assert hf.sha256(a) == __import__("hashlib").sha256(a).hexdigest()


@pytest.mark.parametrize("over", [{"spec": {**SPEC, "name": "t"}}, {"card": {}},
                                  {"rule_ref": "sibyl.research.hunt_rules:other"},
                                  {"fingerprint": "d" * 64}])  # fmt: skip
def test_any_field_changes_the_bytes(over: dict[str, Any]) -> None:
    assert _bytes(**over) != _bytes()


@pytest.mark.parametrize("fp", ["e" * 63, "E" * 64, "", None, "g" * 64])
def test_a_bundle_needs_a_fingerprint(fp: Any) -> None:
    with pytest.raises(hf.BundleError, match="fingerprint"):
        _bytes(fingerprint=fp)
    with pytest.raises(hf.BundleError, match="fingerprint"):
        hf.bundle_path(fp)


def test_a_nan_is_refused() -> None:
    with pytest.raises(ValueError):
        _bytes(spec={**SPEC, "x": float("nan")})


def test_load_bundle_round_trips_and_refuses_anything_else(tmp_path: Path) -> None:
    p = hf.bundle_path(FP, tmp_path)
    assert p == tmp_path / f"{FP}.json"
    p.write_bytes(_bytes())
    body, sha = hf.load_bundle(p)
    assert body["fingerprint"] == FP and sha == hf.sha256(_bytes())
    for bad in (
        b"not json",
        b"[]",
        json.dumps({**body, "extra": 1}).encode(),
        json.dumps({**body, "bundle_version": "v0"}).encode(),
        json.dumps({**body, "spec": "s"}).encode(),
        json.dumps({**body, "fingerprint": "x"}).encode(),
    ):
        p.write_bytes(bad)
        with pytest.raises(hf.BundleError):
            hf.load_bundle(p)
    with pytest.raises(hf.BundleError):
        hf.load_bundle(tmp_path / "absent.json")


# ── the rule must be runnable from the repository ──────────────────────────────


def test_a_catalog_rule_is_runnable() -> None:
    assert hf.rule_ref_problem("sibyl.research.hunt_rules:buy_low",
                               is_tracked=lambda p: pytest.fail("no git")) is None  # fmt: skip


@pytest.mark.parametrize(
    ("ref", "needle"),
    [("/Users/dro/rules.py:f", "relative"), ("../rules.py:f", "relative"),
     ("scripts/../../x.py:f", "relative"), ("rules.py", "<module|file.py>"),
     (":f", "<module|file.py>"), ("some.module:f", "only the catalog"),
     ("research/untracked.py:f", "not tracked")],
)  # fmt: skip
def test_a_rule_the_look_cannot_reproduce_is_refused(ref: str, needle: str) -> None:
    assert needle in str(hf.rule_ref_problem(ref, is_tracked=lambda p: False))


def test_a_tracked_relative_file_rule_is_runnable() -> None:
    seen: list[Path] = []
    assert hf.rule_ref_problem("research/rules/r.py:f",
                               is_tracked=lambda p: seen.append(p) or True) is None  # fmt: skip
    assert seen == [Path("research/rules/r.py")]


def test_tracked_asks_git_for_real() -> None:
    assert hf.tracked(Path("src/sibyl/research/hunt.py"))
    assert not hf.tracked(Path("src/sibyl/research/no_such_module.py"))


# ── the ready gate (the timer's one condition) ─────────────────────────────────


def _census(**r: Any) -> dict[str, Any]:
    base = {"n": 50, "decisions": 900, "clusters_filled": 60, "clusters_settled": 50,
            "ready": True}  # fmt: skip
    base.update(r)
    return {"mode": "forward_look_dry_run", "readiness": base}


@pytest.mark.parametrize(
    ("rc", "out", "n", "ok"),
    [
        (0, _census(), 50, True),
        (0, _census(clusters_settled=51), 50, True),
        (0, _census(clusters_settled=49, ready=False), 50, False),
        (0, _census(clusters_settled=49), 50, False),  # the census's own ready can't override
        (0, _census(ready=False), 50, False),  # nor can the count override its ready
        (0, _census(ready="true"), 50, False),
        (0, _census(n=40, clusters_settled=40), 50, False),  # a census for another n
        (0, _census(n=0, clusters_settled=0), 0, False),
        (0, _census(clusters_settled="50"), 50, False),
        (0, _census(n=1, clusters_settled=True), 1, False),  # a bool is not a count
        (0, _census(n=True, clusters_settled=1), 1, False),
        (0, _census(n=1, clusters_settled=1), True, False),
        (0, _census(n=50.0), 50, False),
        (0, _census(), "50", False),
        (1, _census(), 50, False),
        (2, _census(), 50, False),
        (0, {**_census(), "mode": "forward_look"}, 50, False),
        (0, {"mode": "forward_look_dry_run", "refused": "x"}, 50, False),
        (0, {"mode": "forward_look_dry_run", "readiness": None}, 50, False),
        (0, None, 50, False),
        (0, [], 50, False),
    ],
)  # fmt: skip
def test_the_real_look_runs_only_at_n_settled_after_a_clean_dry_run(
    rc: int, out: Any, n: Any, ok: bool
) -> None:
    assert hf.ready_to_look(rc, out, n) is ok
