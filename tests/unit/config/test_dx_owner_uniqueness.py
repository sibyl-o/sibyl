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

import tomllib
from collections import defaultdict
from pathlib import Path

_CONFIG_DIR = Path(__file__).resolve().parents[3] / "configs"
_GLOB = "paper_alpaca_*.toml"

# Mirrors `max_owner_len` in ocaml/lib/trading/gated.ml. Keep the two in sync:
# the OCaml side truncates to this, and this test keeps truncation from ever
# actually firing on a deployed config.
_MAX_OWNER_LEN = 20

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
    """The minted id is `owner:ns:seq`, so a ':' in the owner breaks the split.

    A name with whitespace or a ':' would still produce a well-formed-LOOKING
    client_order_id that any consumer splitting on ':' would parse wrongly —
    attributing the position to a truncated owner rather than failing loudly.
    """
    offenders = {}
    for path in sorted(_CONFIG_DIR.glob(_GLOB)):
        name = _strategy_name(path)
        if name is None:
            continue  # covered by test_every_dx_config_declares_a_strategy_name
        if ":" in name or name != name.strip() or not name:
            offenders[path.name] = name
    assert not offenders, (
        "dx `[strategy] name` values that cannot round-trip through the "
        f"`owner:ns:seq` client_order_id format: {offenders}. A ':' or stray "
        "whitespace yields a tag that parses without erroring but attributes "
        "the position to the wrong owner."
    )
