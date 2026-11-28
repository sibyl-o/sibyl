#!/usr/bin/env python3
"""Fail-closed lint: risk fraction fields must be fractions, not whole percents.

#1859. `max_position_pct` / `max_exposure_pct` and friends are FRACTIONS in both
risk paths. The OCaml parser (`ocaml/lib/config/config.ml`) does a bare
`Float.of_string` with no `/100`; `ocaml/lib/risk/position_limits.ml` multiplies
equity by the value directly, and its own default is 0.15. `config/schema.py`
agrees (0.50 / 0.10 / 0.20).

14 OCaml-consumed configs nonetheless shipped whole-number percents (`8.0`,
`40.0`, up to `70.0`), so the effective caps were 800%-7000% and the position
and exposure limits never bound at any equity value. On the shared ~$100k Alpaca
account `max_exposure_pct = 40.0` is a $4,000,000 ceiling. That is the missing
half of the M2 root cause: the frozen sleeve's -$39,886 is ~1% of what the code
actually permitted.

What let it survive review is that the two conventions are mixed WITHIN a single
`[risk]` block -- `paper_alpaca_butterfly.toml` wrote `max_position_pct = 8.0`
two lines from `max_daily_loss_pct = 0.03`, which genuinely IS a fraction. Eyes
cannot be relied on for this; a gate can.

Deliberately an ALLOWLIST, not a `*_pct` name pattern: not every `_pct` is a
fraction (`min_options_divergence_pct` defaults to 8.0 and is a real
percentage), and a lint that cries wolf gets deleted.

Exit codes follow the project vocabulary: 0 clean, 2 detected, 1 broken.
"""

from __future__ import annotations

import argparse
import math
import sys
import tomllib
from pathlib import Path

# Keys where 0.0 is a documented SENTINEL, not a disabled cap. `config/schema.py:69`
# spells it out: "max_position_pct: float = 0.0  # (0 = auto: exposure/num_contracts)".
# Rejecting it would false-red the schema's own default, and a lint that flags a
# legal value is one an operator learns to ignore.
ZERO_IS_AUTO: frozenset[str] = frozenset({"max_position_pct"})

# Sentinel for "the key was present but not a number at all" (e.g. a quoted
# "8.0"). NaN is the natural carrier: it is already the value that fails every
# ordering comparison, and the finite-check below reports it.
_NOT_A_NUMBER = float("nan")

# Keys whose value is a FRACTION of equity/bankroll in (0, 1]. Each is grounded
# in a default that is itself a fraction -- add a key here only after checking
# its default and its consumer, never on the strength of the name alone.
FRACTION_KEYS: frozenset[str] = frozenset(
    {
        # OCaml risk path (config.ml -> position_limits.ml / greeks_risk.ml)
        "max_position_pct",  # position_limits.ml default 0.15
        "max_exposure_pct",  # schema.ml default 0.50
        "max_concentration",  # greeks_risk.ml default 0.30
        "max_underlying_pct",  # position_limits.ml:17 default 0.30, used at :163
        "min_margin_reserve_pct",  # position_limits.ml:18 default 0.30, used at :221
        # Python risk path (config/schema.py)
        "max_total_exposure_pct",  # 0.50
        "max_daily_loss_pct",  # 0.10
        "max_drawdown_pct",  # 0.20
        "max_rolling_realized_loss_pct",  # 0.07
        "max_ruin_loss_pct",  # 0.50
        "max_correlation_pct",  # 0.10
        "drawdown_target_pct",  # 0.05
        "margin_warning_utilization_pct",  # 0.50
        "margin_soft_block_utilization_pct",  # 0.70
        "margin_kill_switch_utilization_pct",  # 0.85
        "margin_overnight_buffer_pct",  # 0.20
    }
)


def _in_risk_section(path: tuple[str, ...]) -> bool:
    """Only ``[risk]`` blocks carry the fraction convention.

    The SAME key name means different things in different schemas, so a
    name-only rule is wrong. ``max_drawdown_pct`` is a FRACTION under ``[risk]``
    (`config/schema.py:60` defaults 0.20) but a genuine PERCENT in
    `configs/strategy_manifest.toml`'s ``[[strategy]]`` rows, where
    `trading/sleeves/kill_criteria.py:64` divides it by 100 before use. Flagging
    the manifest's correct `20.0` would be a false alarm on 10 rows, and a lint
    that cries wolf gets deleted.
    """
    return any(part == "risk" for part in path)


def _walk(node: object, path: tuple[str, ...] = ()) -> list[tuple[str, str, float, str | None]]:
    """Yield (dotted_section, key, value, raw_text) for every FRACTION_KEYS hit.

    ``raw_text`` is None for a genuine number and the ``repr`` of whatever was
    written otherwise, so the message can name it.
    """
    found: list[tuple[str, str, float, str | None]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            is_number = isinstance(value, int | float) and not isinstance(value, bool)
            if key in FRACTION_KEYS and _in_risk_section(path):
                if is_number:
                    found.append((".".join(path) or "<root>", key, float(value), None))
                else:
                    # A quoted "8.0" is not a float to any TOML reader, so the
                    # consumer gets a default or a parse error at runtime rather
                    # than the cap the author intended. Surface it here, keeping
                    # the ORIGINAL text: rendering it as "nan" would make a type
                    # error indistinguishable from a genuine NaN and strip the
                    # one detail that tells the operator what to edit.
                    found.append((".".join(path) or "<root>", key, _NOT_A_NUMBER, repr(value)))
            elif isinstance(value, dict | list):
                found.extend(_walk(value, (*path, key)))
    elif isinstance(node, list):
        for i, item in enumerate(node):
            found.extend(_walk(item, (*path, str(i))))
    return found


def check_dir(config_dir: Path, *, allow_zero_auto: bool = True) -> tuple[list[str], list[str]]:
    """Return (violations, errors) for every ``*.toml`` under ``config_dir``.

    ``allow_zero_auto`` gates the ``ZERO_IS_AUTO`` carve-out, because the
    sentinel is a property of the CONSUMER, not of the key. Python's
    `config/schema.py:69` documents ``0 = auto``; OCaml's
    `position_limits.ml:70` just multiplies equity by it, so a 0 there is a
    ZERO cap, not an auto one. False for the OCaml-native tree.

    Residual gap, stated rather than hidden: `configs/paper_alpaca_*.toml` are
    ALSO OCaml-consumed (their units pass them to `main.exe paper-alpaca`) yet
    live in the Python-default tree, so a hypothetical explicit ``0.0`` there
    would be allowed. No config writes one today; closing it properly needs a
    per-file consumer map, which is a bigger change than this lint warrants.
    """
    violations: list[str] = []
    errors: list[str] = []
    for path in sorted(config_dir.glob("*.toml")):
        try:
            data = tomllib.loads(path.read_text())
        except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as exc:
            # Never skip: an unparseable file must not be able to opt out of the
            # gate by being broken.
            errors.append(f"{path.name}: unparseable ({exc})")
            continue
        for section, key, value, raw in _walk(data):
            if raw is not None:
                violations.append(
                    f"{path.name} [{section}] {key} = {raw} -- not a number; "
                    "a quoted value is a string to every TOML reader, so the "
                    "consumer silently falls back to its default"
                )
            elif not math.isfinite(value):
                # NaN fails BOTH comparisons below (nan > 1.0 and nan <= 0.0 are
                # each False), so without this it would sail through as clean.
                violations.append(f"{path.name} [{section}] {key} = {value} -- not a finite number")
            elif value == 0.0 and key in ZERO_IS_AUTO and allow_zero_auto:
                continue
            elif value > 1.0:
                violations.append(
                    f"{path.name} [{section}] {key} = {value} "
                    f"-- reads as {value * 100:.0f}% of equity; "
                    f"a fraction was meant (did you mean {value / 100})?"
                )
            elif value <= 0.0:
                violations.append(
                    f"{path.name} [{section}] {key} = {value} "
                    "-- must be > 0; a non-positive cap disables the limit silently"
                )
    return violations, errors


def main(argv: list[str] | None = None) -> int:
    repo = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config-dir",
        type=Path,
        action="append",
        dest="config_dirs",
        help=(
            "Directory of *.toml configs to check; repeatable. "
            "Default: <repo>/configs AND <repo>/ocaml/configs"
        ),
    )
    args = parser.parse_args(argv)

    # BOTH default dirs matter: ocaml/configs holds 10 tracked TOMLs, 4 of them
    # carrying these same [risk] keys, and they are wired into live units
    # (deploy/systemd/sibyl-dx-deribit-paper.service reads
    # ocaml/configs/paper_vol_arb.toml). Scanning only configs/ left the whole
    # OCaml-native tree unguarded — the exact half where #1859 originated.
    dirs = args.config_dirs or [repo / "configs", repo / "ocaml" / "configs"]

    violations: list[str] = []
    errors: list[str] = []
    scanned = 0
    for d in dirs:
        if not d.is_dir():
            if args.config_dirs:  # explicit -> a missing dir is the caller's error
                print(f"config dir not found: {d}", file=sys.stderr)
                return 1
            continue  # a default dir may legitimately not exist in every checkout
        v, e = check_dir(d, allow_zero_auto=(d.name != "configs" or d.parent.name != "ocaml"))
        violations.extend(v)
        errors.extend(e)
        scanned += 1

    if scanned == 0:
        print(f"no config directory found among: {[str(d) for d in dirs]}", file=sys.stderr)
        return 1

    for err in errors:
        print(f"ERROR  {err}")
    for bad in violations:
        print(f"FAIL   {bad}")

    where = ", ".join(str(d) for d in dirs if d.is_dir())
    if violations or errors:
        print(f"\n{len(violations)} unit violation(s), {len(errors)} unreadable file(s) in {where}")
        print(
            "Risk fractions are in (0, 1]: 8.0 means 800% of equity, not 8%. "
            "See #1859 and scripts/check_risk_pct_units.py's docstring."
        )
        return 2

    print(f"risk pct units OK ({where})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
