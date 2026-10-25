"""The packet build's ledger reads and the cycle's generator prompt never carry forward
P&L (dro 2026-10-24, "Store it, hide from generator"; ADR-032 Amendment 2026-10-24).

The packet builder reads the hunt ledger through two committed SQL files, each projecting
NAMED ``reason_detail`` keys (``hunt_charges.sql``: ``generator_fingerprint``;
``hunt_windows.sql``: ``window``, ``holdout``), every one of them in
``verdicts.GENERATOR_REASON_DETAIL_FIELDS``. The rendered generator prompt is driven
through the real builders here, from rows seeded with distinctive P&L values.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

from sibyl.research import hunt, hunt_cycle, verdicts
from sibyl.research import hunt_packets as hp

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "hunt_build_packets", REPO / "scripts" / "hunt" / "build_packets.py"
)
assert _spec is not None and _spec.loader is not None
if "hunt_build_packets" in sys.modules:
    bp = sys.modules["hunt_build_packets"]
else:
    bp = importlib.util.module_from_spec(_spec)
    sys.modules["hunt_build_packets"] = bp
    _spec.loader.exec_module(bp)

#: The packet builder's ledger reads (generator-facing: graveyard.json feeds the prompt).
GENERATOR_SQL = ("hunt_charges.sql", "hunt_windows.sql")
SEED = {"gross_cents": 1026913, "fee_cents": 24680, "slippage_cents": 13579,
        "net_cents": 987654, "n_trades": 4321, "n_clusters": 2468, "n_contracts": 97531,
        "mean_net_per_contract": "987654/97531", "extract_sha256": "5e" * 32,
        "pnl_computed": True}  # fmt: skip


def _no_comments(sql: str) -> str:
    return "\n".join(line.split("--", 1)[0] for line in sql.splitlines())


def test_the_packet_ledger_sql_projects_only_allowlisted_detail_keys() -> None:
    for name in GENERATOR_SQL:
        body = _no_comments(bp.load_sql(name))
        uses = re.findall(r"reason_detail\s*(->>?)\s*'([a-z_]+)'", body)
        bare = len(re.findall(r"reason_detail", body))
        assert uses and bare == len(uses), (name, "reason_detail selected whole")
        assert {k for _, k in uses} <= set(verdicts.GENERATOR_REASON_DETAIL_FIELDS), name
        hidden = {*verdicts.FORWARD_PNL_FIELDS, verdicts.PNL_COMPUTED}
        assert not any(k in body for k in hidden), name
        assert "'forward'" not in body  # no forward VERDICT row is read at all


class _Session:
    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.rows = rows

    def objects(self, name: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.rows[name]]


def _cards() -> dict[str, str]:
    packet = {"sandbox": {"tables": {"wx_quotes": {"columns": [["ticker", "TEXT"]]}}}}
    return {"packet": json.dumps(packet), "data_card": "{}", "terms_card": "{}",
            "anomalies": "{}"}  # fmt: skip


def test_the_generator_prompt_carries_no_pnl_even_from_a_leaky_ledger_row() -> None:
    """A charge row (and a graveyard row) carrying every P&L field, as if a query or an
    earlier run had widened: the graveyard card and the rendered generator prompt keep
    the allowlisted identity only."""
    prompt = _prompt(leak=True)
    baseline = _prompt(leak=False)  # the same rows with no P&L: the prompt's own wording
    assert "c" * 64 in prompt and "G900" in prompt  # the rows ARE shown
    assert prompt == baseline  # byte-identical: the P&L changed nothing the generator sees
    for v in SEED.values():
        if v is not True:
            assert str(v) not in prompt, v
    for k in (*SEED, "reason_detail", "HUNT_NON_PASS"):
        # a name the prompt's own instructions use (``kalshi_fee_cents``) is no leak
        assert prompt.count(k) == baseline.count(k), k


def _prompt(*, leak: bool) -> str:
    fp = "c" * 64
    extra: dict[str, Any] = {**SEED, "reason_detail": dict(SEED)} if leak else {}
    session = _Session({bp.CHARGES_SQL: [{"verdict_id": 1, "stage": hunt.STAGE_FWD_CHARGE,
                                          hunt.GENERATOR_FINGERPRINT: fp, **extra}]})  # fmt: skip
    charged = bp.charged_fingerprints(session)
    assert charged == [fp]
    row = {"id": "G900", "domain": "weather", "mechanism": "a forward idea",
           "fingerprint": "d" * 64, "stage": "forward", "outcome": "NON_PASS",
           "reason_code": "HUNT_NON_PASS", **extra}  # fmt: skip
    graveyard = hp.GraveyardIndex([row], charged)
    text = hunt_cycle._canon(hp.graveyard_digest(graveyard, "weather"))
    return hunt_cycle._generator_prompt(_cards(), text)
