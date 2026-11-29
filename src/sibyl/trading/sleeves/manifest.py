"""Phase-4 pre-registration manifest — the fail-closed record of every seeded strategy.

One ``[[strategy]]`` row per strategy in ``configs/strategy_manifest.toml``:
thesis, benchmark, cost model (documents the limit-price booking assumption),
min_sample, kill criteria — recorded BEFORE the first trade (the honesty-layer
anti-forking-paths spine). ``status = "excluded"`` rows record WHY a built
strategy is not seeded (requires ``reason``).

Fail-CLOSED loader: any missing field, unknown status/runner/domain, duplicate
name, non-int/too-small min_sample, or an excluded row without a reason raises
:class:`ManifestError`. The seeder (scripts/seed_strategy_sleeves.py) refuses to
start a strategy without an ``active`` row here; the measurement oneshots use
:func:`get_active` as the pre-registered hypothesis family.

The ``name`` of an OCaml row MUST equal the arm's ``Strategy_intf.name`` (the
tag stamped on data/options_trades.jsonl lines) — e.g. the VRP arm is
``vrp_harvest`` (vrp_strategy.ml:190), not its ``vrp`` dispatch alias.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MANIFEST_PATH = Path("configs/strategy_manifest.toml")

VALID_STATUSES = frozenset({"active", "excluded"})
VALID_RUNNERS = frozenset({"ocaml", "python"})
# Must mirror sibyl.monitoring.scoreboard.STRATEGY_DOMAINS (drift-gated in tests).
VALID_DOMAINS = frozenset({"options", "futures", "commodity"})
# Must mirror write_options_sleeve_returns.CONTROL_MODEL_ID and
# scripts/write_benchmark_putwrite.BENCHMARK_MODEL_ID — synthetic benchmark /
# control series. A manifest row with one of these names would silently collide
# with that series' returns stem and let family_size count a yardstick as a
# hypothesis (Task-4 review rider R1; W2-B).
# `benchmark_putwrite` (v1) is RETIRED, not released: its engine had lookahead
# (panel audit 2026-08-19) and its 587 rows are frozen history. The name stays
# reserved so no strategy can ever claim — and thereby inherit — that record.
# `benchmark_putwrite_v2` is the live series from the repaired engine.
RESERVED_NAMES = frozenset({"control_1n", "benchmark_putwrite", "benchmark_putwrite_v2"})

_REQUIRED_FIELDS = (
    "name",
    "runner",
    "domain",
    "status",
    "thesis",
    "benchmark",
    "cost_model",
    "min_sample",
    "kill_criteria",
)


class ManifestError(ValueError):
    """The manifest is invalid — refuse to seed/measure rather than guess."""


@dataclass(frozen=True)
class ManifestRow:
    """One pre-registered strategy (see module docstring for field semantics)."""

    name: str
    runner: str
    domain: str
    status: str
    thesis: str
    benchmark: str
    cost_model: str
    min_sample: int
    kill_criteria: str
    reason: str = ""
    # Phase-5 W1-F: OPTIONAL typed kill criteria (the prose stays authoritative
    # narrative; these are the machine-evaluable subset — fail-closed types when
    # present, None when a row's prose never pre-registered that clause).
    psr_floor: float | None = None
    kill_min_obs: int | None = None
    max_drawdown_pct: float | None = None


def _opt_positive_float(e: dict, key: str, p: Path, name: str) -> float | None:
    if key not in e:
        return None
    v = e[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ManifestError(f"{p}: {name}: {key} must be a number, got {v!r}")
    f = float(v)
    if f <= 0:
        raise ManifestError(f"{p}: {name}: {key} must be > 0, got {f}")
    return f


def _opt_positive_int(e: dict, key: str, p: Path, name: str) -> int | None:
    if key not in e:
        return None
    v = e[key]
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise ManifestError(f"{p}: {name}: {key} must be an int >= 1, got {v!r}")
    return v


def load_manifest(path: Path = DEFAULT_MANIFEST_PATH) -> list[ManifestRow]:
    """Parse + validate every ``[[strategy]]`` row; raise ManifestError on any defect."""
    p = Path(path)
    raw = tomllib.loads(p.read_text())
    entries = raw.get("strategy")
    if not isinstance(entries, list) or not entries:
        raise ManifestError(f"{p}: no [[strategy]] rows")
    rows: list[ManifestRow] = []
    seen: set[str] = set()
    for i, e in enumerate(entries):
        missing = [k for k in _REQUIRED_FIELDS if k not in e]
        if missing:
            raise ManifestError(f"{p}: row {i} missing fields {missing}")
        name = str(e["name"]).strip()
        if not name:
            raise ManifestError(f"{p}: row {i} has an empty name")
        if name in seen:
            raise ManifestError(f"{p}: duplicate strategy name {name!r}")
        if name in RESERVED_NAMES:
            raise ManifestError(
                f"{p}: {name!r} is reserved for a synthetic control/benchmark series — "
                f"a manifest row with this name would collide with its returns stem"
            )
        seen.add(name)
        status = str(e["status"])
        if status not in VALID_STATUSES:
            raise ManifestError(
                f"{p}: {name}: unknown status {status!r} (want {sorted(VALID_STATUSES)})"
            )
        runner = str(e["runner"])
        if runner not in VALID_RUNNERS:
            raise ManifestError(
                f"{p}: {name}: unknown runner {runner!r} (want {sorted(VALID_RUNNERS)})"
            )
        domain = str(e["domain"])
        if domain not in VALID_DOMAINS:
            raise ManifestError(
                f"{p}: {name}: unknown domain {domain!r} (want {sorted(VALID_DOMAINS)})"
            )
        min_sample = e["min_sample"]
        if not isinstance(min_sample, int) or isinstance(min_sample, bool) or min_sample < 2:
            raise ManifestError(f"{p}: {name}: min_sample must be an int >= 2, got {min_sample!r}")
        reason = str(e.get("reason") or "").strip()
        if status == "excluded" and not reason:
            raise ManifestError(f"{p}: {name}: excluded rows require a reason")
        rows.append(
            ManifestRow(
                name=name,
                runner=runner,
                domain=domain,
                status=status,
                thesis=str(e["thesis"]),
                benchmark=str(e["benchmark"]),
                cost_model=str(e["cost_model"]),
                min_sample=min_sample,
                kill_criteria=str(e["kill_criteria"]),
                reason=reason,
                psr_floor=_opt_positive_float(e, "psr_floor", p, name),
                kill_min_obs=_opt_positive_int(e, "kill_min_obs", p, name),
                max_drawdown_pct=_opt_positive_float(e, "max_drawdown_pct", p, name),
            )
        )
    return rows


def sleeve_stem(row: ManifestRow) -> str:
    """The returns-file / look-table STEM for a manifest row.

    OCaml arms carry the ``ocaml_`` prefix their trade-log tag uses; every other
    runner uses the bare name.

    Lives HERE, beside :class:`ManifestRow`, because name→stem is the join key
    between the writers and the readers, and it had drifted (2026-07-31): SIX
    sites computed a stem, five of them bare ``f"ocaml_{name}"`` formatting that
    silently ASSUMES the ocaml runner, and only one a function that handled the
    other case. The kill path is the bug that surfaced it — the writer keyed its
    verdicts by ``row.name`` while the decision look looked them up by stem, so
    an ocaml sleeve's verdict could never be found. That was one of FOUR
    independent mismatches making the Aug-19 §4 kill path dead code.

    New code MUST call this rather than formatting the prefix inline.
    """
    return f"ocaml_{row.name}" if row.runner == "ocaml" else row.name


def get_active(
    rows: list[ManifestRow],
    *,
    runner: str | None = None,
    domain: str | None = None,
) -> list[ManifestRow]:
    """Active rows, optionally filtered by runner and/or domain."""
    out = [r for r in rows if r.status == "active"]
    if runner is not None:
        out = [r for r in out if r.runner == runner]
    if domain is not None:
        out = [r for r in out if r.domain == domain]
    return out


def family_size(rows: list[ManifestRow], *, domain: str) -> int:
    """PSR multiple-testing family size for one domain's tournament.

    The family = the pre-registered ACTIVE hypotheses in the SAME
    domain/tournament — tournaments (and thus selection) are per-domain, so
    PSR's n_trials must deflate over the domain's selection set, regardless
    of runner (futures = 1: futures_tsmom_mop). Never below 1.

    options = 9 since 2026-11-28: 8 OCaml arms + vrp_harvest_paper. It was 11 (10 OCaml
    arms + vrp_harvest_paper) until gamma_scalp and butterfly were flipped to excluded on
    their pre-registered kill criterion (drawdown > 20% of the $10k base). That LOWERS the
    deflation of every later PSR point against the wave's 11, though the survivors were
    selected from 11: a seam in the PSR series at 2026-11-28 (and in control_1n, which
    averages the active family). The decision look's n_trials is frozen separately
    (``scripts/generate_decision_look.py`` N_TRIALS_AT_PREREGISTRATION_FREEZE = 12).
    """
    return max(1, len([r for r in get_active(rows) if r.domain == domain]))
