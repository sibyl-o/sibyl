"""Every dx engine's `[strategy] name` must be unique — it IS the ownership tag.

The sibyl-dx fleet shares ONE Alpaca account. `Instrument.position` has no owner
field and Alpaca aggregates positions by symbol, so the only thing that can say
which engine opened a position is the `client_order_id` tag each engine puts on
its own orders — minted as `<strategy.name>:<ns>:<seq>` by `Gated.to_order`.

That makes `[strategy] name` load-bearing in a way it was not before: two configs
declaring the same name produce two engines stamping the SAME owner, silently
re-merging the ownership the tag exists to separate. Nothing about that failure
is visible at runtime — both engines keep trading, the tags look well-formed, and
the attribution is quietly wrong.

Caught for real on 2026-07-31: `paper_alpaca_delta_hedge.toml` and
`paper_alpaca_dx_full.toml` both declare `name = "csp"`. Only `delta_hedge` is
deployed today (as `sibyl-dx-paper.service`), so the collision is latent rather
than live — which is precisely why it needs a test rather than a comment.

Deliberately NOT asserting that the name matches the filename: `delta_hedge` ->
`csp` is an intentional mismatch, and `strategy.name` is also the key the
per-strategy sleeve ledger replays (`Trade_log.append ~strategy`), so renaming
one would orphan its existing attribution history. Uniqueness is the invariant
that actually matters; identity with the filename is not.
"""

from __future__ import annotations

import re
import tomllib
from collections import defaultdict
from pathlib import Path

_CONFIG_DIR = Path(__file__).resolve().parents[3] / "configs"
_GLOB = "paper_alpaca_*.toml"

_GATED_ML = Path(__file__).resolve().parents[3] / "ocaml" / "lib" / "trading" / "gated.ml"


def _ocaml_max_owner_len() -> int:
    """Read the budget from the OCaml source, which is the source of truth.

    Deliberately NOT a mirrored constant. A hardcoded copy drifts silently in the
    dangerous direction: if OCaml's budget SHRANK and Python's did not, a config
    would pass this guard and then be REJECTED at order-mint time in production.
    Parsing the real value makes drift impossible instead of merely detectable,
    and a failed match fails closed so a rename is loud rather than skipped.
    """
    match = re.search(r"^let max_owner_len = (\d+)$", _GATED_ML.read_text(), re.MULTILINE)
    assert match, (
        f"could not find `let max_owner_len = N` in {_GATED_ML}. If it was renamed "
        "or moved, update this regex — do not delete the check, it is the only "
        "thing tying the Python guard to the budget OCaml actually enforces."
    )
    return int(match.group(1))


_MAX_OWNER_LEN = _ocaml_max_owner_len()

# Configs that are STAGED REPLACEMENTS for another config rather than a
# separate engine. They deliberately share their target's `[strategy] name`,
# because they are the same engine and the same book — a distinct tag across
# the swap would split one strategy's attribution history in two.
#
# `paper_alpaca_dx_full.toml` documents this in its own header: the activation
# step is `cp paper_alpaca_dx_full.toml paper_alpaca_delta_hedge.toml`, so the
# two never run concurrently.
#
# RESIDUAL RISK, recorded rather than silently accepted: this file lives in the
# `paper_alpaca_*` namespace that `sibyl-strat@%i.service` globs, so
# `systemctl --user enable --now sibyl-strat@dx_full` WOULD start it alongside
# sibyl-dx-paper (which pins delta_hedge) and the two would stamp the same
# owner. The seeder is the intended gate on that; see
# docs/runbooks/phase4_seed_dormant_strategies.md.
_STAGED_REPLACEMENTS = {"paper_alpaca_dx_full.toml": "paper_alpaca_delta_hedge.toml"}


def _strategy_name(path: Path) -> str | None:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    strategy = data.get("strategy")
    if not isinstance(strategy, dict):
        return None
    name = strategy.get("name")
    return name if isinstance(name, str) else None


def test_dx_configs_exist():
    """Guard the guard: a bad glob would make every assertion below vacuous."""
    configs = sorted(_CONFIG_DIR.glob(_GLOB))
    assert len(configs) >= 8, (
        f"expected the dx arm configs under {_CONFIG_DIR}, found {len(configs)}. "
        "If the configs moved, fix this glob — do not let the uniqueness test "
        "below pass on an empty set."
    )


def test_every_dx_config_declares_a_strategy_name():
    missing = [p.name for p in sorted(_CONFIG_DIR.glob(_GLOB)) if not _strategy_name(p)]
    assert not missing, (
        f"dx configs with no `[strategy] name`: {missing}. That name is the "
        "ownership tag stamped into client_order_id; without it the engine "
        "cannot claim its own positions on the shared Alpaca account."
    )


def test_staged_replacements_still_exist():
    """Guard the exemption: a stale allowlist entry would mask a real collision."""
    for staged, target in _STAGED_REPLACEMENTS.items():
        assert (_CONFIG_DIR / staged).exists(), (
            f"{staged} is exempted from the uniqueness rule but no longer exists — "
            "drop the exemption rather than leaving it to excuse a future file."
        )
        assert (_CONFIG_DIR / target).exists(), (
            f"{staged} is exempted as a staged replacement for {target}, which no "
            "longer exists. Re-check whether it is now an independent engine."
        )


def test_dx_strategy_names_are_unique():
    by_name: dict[str, list[str]] = defaultdict(list)
    for path in sorted(_CONFIG_DIR.glob(_GLOB)):
        if path.name in _STAGED_REPLACEMENTS:
            continue  # same engine as its target, by design — see above
        name = _strategy_name(path)
        if name:
            by_name[name].append(path.name)

    collisions = {name: files for name, files in by_name.items() if len(files) > 1}
    assert not collisions, (
        "Two dx configs declare the same `[strategy] name`, so both engines would "
        "stamp the SAME ownership tag onto their orders and their positions would "
        "be indistinguishable on the shared Alpaca account:\n"
        + "\n".join(f"  {name!r}: {files}" for name, files in sorted(collisions.items()))
        + "\n\nGive each engine a distinct name. If one of these configs is dead, "
        "delete it rather than leaving a collision armed for whoever enables it."
    )


def test_dx_strategy_names_fit_the_owner_budget():
    """`Gated.mint_order_id` budgets owner<=20 so `owner:salt:seq` clears 48 chars.

    Alpaca's documented client_order_id cap is 48 in the stricter of its two API
    versions, and an over-length id is rejected before any trading logic runs.
    The OCaml mint bounds the OWNER rather than the finished id — truncating the
    tail would cut off the salt and counter and turn a length problem into a
    permanent duplicate-id rejection — so an over-long name here degrades the
    readability of the tag rather than breaking it. This test keeps it from
    degrading at all.
    """
    too_long = {
        p.name: name
        for p in sorted(_CONFIG_DIR.glob(_GLOB))
        if (name := _strategy_name(p)) and len(name) > _MAX_OWNER_LEN
    }
    assert not too_long, (
        f"dx `[strategy] name` values longer than {_MAX_OWNER_LEN} chars: {too_long}. "
        "Gated.mint_order_id truncates the owner to that budget, so these would be "
        "silently shortened in the client_order_id and become harder to attribute."
    )


def test_dx_strategy_names_are_parseable_as_owner_tags():
    """Names must be ASCII `[a-z0-9_]`, which also makes the length check honest.

    Two separate reasons, and the second is the subtle one:

    1. The minted id is `owner:salt:seq`. A ':' or stray whitespace yields a tag
       that parses without erroring but attributes the position to the wrong
       owner.

    2. Python's `len()` counts CODEPOINTS; OCaml's `String.length`/`String.sub`
       count BYTES. A 20-codepoint name containing non-ASCII would pass the
       length guard above and then be rejected (or, before the fix, byte-sliced
       mid-codepoint) by the OCaml mint — so the guard would be certifying an
       invariant the enforcing side does not actually hold. Restricting to ASCII
       makes byte length == codepoint length, so the two agree by construction.
    """
    pattern = re.compile(r"^[a-z0-9_]+$")
    offenders = {
        p.name: name
        for p in sorted(_CONFIG_DIR.glob(_GLOB))
        if (name := _strategy_name(p)) is not None and not pattern.fullmatch(name)
    }
    assert not offenders, (
        f"dx `[strategy] name` values outside `^[a-z0-9_]+$`: {offenders}. A ':' "
        "or whitespace corrupts the `owner:salt:seq` tag; non-ASCII makes this "
        "file's codepoint-based length check disagree with the byte-based budget "
        "OCaml enforces."
    )


def test_no_dx_strategy_is_named_the_degraded_mint_sentinel():
    """`invalid` is reserved: it is what `Gated.mint_order_id` stamps when an
    owner fails validation on the total (flatten-safe) path. A strategy actually
    NAMED "invalid" would be indistinguishable from a degraded mint in the
    attribution stream — the sentinel's whole value is that it can only mean
    "owner failed validation". `Gated.validate_owner` rejects it at engine
    startup; this guard rejects it at config-authoring time, where the fix is
    cheap. (Panel round, 2026-08-01.)
    """
    offenders = {
        p.name: name
        for p in sorted(_CONFIG_DIR.glob(_GLOB))
        if (name := _strategy_name(p)) == "invalid"
    }
    assert not offenders, (
        f"dx configs using the reserved owner sentinel as a strategy name: {offenders}"
    )
