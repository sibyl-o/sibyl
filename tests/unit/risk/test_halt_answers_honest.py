"""The two operator halt paths say what they really do (#2520 side finding).

* ChatOps ``/halt`` (``sibyl risk halt``): a confirmed HALT writes the GLOBAL
  IPC ``/tmp/sibyl-dx/halt.json``, whatever strategy the payload names. Only
  the OCaml sibyl-dx traders read it; no Python trader does, so it does not
  stop the ``sibyl run`` books or the copy trader.
* Slack ``/sibyl halt`` writes ``data/kill_switches/<key>.halted``; only four
  orchestrator keys have a reader (pinned in ``test_slack_app.py``).

The notes are pinned LITERALLY. The tripwires at the bottom pin the reader
sets the notes rest on: a new reader of either halt fails them, and the
notes must be revisited before the pin is widened.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.chat_ops.actions import ChatAction
from sibyl.chat_ops.telegram_sender import render_action_body
from sibyl.chat_ops.themes import ALERT, BLOOMBERG, COMPACT
from sibyl.risk.halt_consumer import _process_halt, consume_pending_halts

_IPC_NOTE = (
    "GLOBAL IPC halt (/tmp/sibyl-dx/halt.json), whatever strategy is named: it stops "
    "the OCaml sibyl-dx traders, which poll it each cycle. No Python trader reads it, "
    "so it does not stop the `sibyl run` books or the copy trader"
)
_IPC_EFFECT = "dx_traders_only"


def _halt_action(status: str = "confirmed", payload: dict | None = None) -> ChatAction:
    now = datetime.now(UTC)
    return ChatAction(
        action_id=5,
        kind="HALT",
        payload=payload if payload is not None else {"reason": "r", "strategy": "momo_v3"},
        requested_by="host:1:user",
        requested_at=now,
        expires_at=now,
        status=status,
        resolved_at=now,
        resolved_by="telegram:1",
    )


class _FakeBridge:
    def __init__(self) -> None:
        self.reasons: list[str] = []

    def write_halt(self, reason: str) -> None:
        self.reasons.append(reason)


# ---- ChatOps producer: `sibyl risk halt` ------------------------------------


class _FakeChatActions:
    requests: list[tuple] = []

    def request(self, kind, payload, *, expires_in_seconds):
        type(self).requests.append((kind, payload, expires_in_seconds))
        return 77


def test_risk_halt_prints_the_global_ipc_effect(monkeypatch, capsys) -> None:
    from sibyl.cli.chatops_cli import risk_halt_impl

    _FakeChatActions.requests = []
    monkeypatch.setattr("sibyl.chat_ops.actions.ChatActions", _FakeChatActions)
    risk_halt_impl("  stop now  ", 120)
    out = capsys.readouterr().out
    assert f"If confirmed: {_IPC_NOTE}." in " ".join(out.split())
    record = json.loads(out.strip().splitlines()[-1])
    assert record["effect"] == _IPC_EFFECT
    assert record["note"] == _IPC_NOTE
    # Control: the request itself is unchanged (no strategy, reason only).
    assert _FakeChatActions.requests == [("HALT", {"reason": "stop now"}, 120)]
    assert (record["action_id"], record["kind"]) == (77, "HALT")


# ---- ChatOps consumer: _process_halt ----------------------------------------


def test_confirmed_outcome_and_log_state_the_global_effect(caplog) -> None:
    bridge = _FakeBridge()
    with caplog.at_level(logging.WARNING, logger="sibyl.risk.halt_consumer"):
        outcome = _process_halt(_halt_action(), bridge)
    assert outcome == {
        "halt_written": True,
        "reason": "r",
        "resolved_by": "telegram:1",
        "effect": _IPC_EFFECT,
        "note": _IPC_NOTE,
    }
    messages = [r.getMessage() for r in caplog.records]
    assert any("CONFIRMED" in m and _IPC_NOTE in m for m in messages), messages
    # Control: the named strategy does not scope the halt; one global write.
    assert bridge.reasons == ["r (action_id=5)"]


def test_denied_outcome_is_unchanged() -> None:
    bridge = _FakeBridge()
    assert _process_halt(_halt_action(status="denied"), bridge) == {"denied": True, "reason": "r"}
    assert bridge.reasons == []


def test_confirm_still_writes_the_real_halt_json(tmp_path) -> None:
    # Control: the honest text did not change what a confirmed HALT does.
    from unittest.mock import MagicMock

    from sibyl.ipc.bridge import DXBridge

    ca = MagicMock()
    ca.consumable.return_value = [_halt_action()]
    counts = consume_pending_halts(chat_actions=ca, ipc_bridge=DXBridge(base_dir=str(tmp_path)))
    assert counts["halts_written"] == 1
    halt = json.loads((tmp_path / "halt.json").read_text())
    assert halt["halted"] is True
    assert halt["reason"] == "r (action_id=5)"


# ---- ChatOps Telegram message -----------------------------------------------


def test_telegram_halt_body_states_the_effect_before_confirm() -> None:
    action = _halt_action(status="pending")
    for theme in (COMPACT, BLOOMBERG):
        body = render_action_body(action, theme)
        assert "Effect if confirmed" in body, theme.name
        assert _IPC_NOTE in body, theme.name
    alert = render_action_body(action, ALERT)
    assert ALERT.escape_input(_IPC_NOTE) in alert


def test_telegram_non_halt_body_carries_no_halt_effect() -> None:
    action = _halt_action(status="pending")
    action.kind = "TRADE"
    body = render_action_body(action, COMPACT)
    assert "Effect if confirmed" not in body
    assert "halt.json" not in body


# ---- Tripwires: the reader sets the notes rest on ---------------------------

_REPO = Path(__file__).resolve().parents[3]
_SKS = "sibyl.monitoring.strategy_kill_switch"
_SKS_READ_API = frozenset({"is_halted", "_halt_path", "_halt_dir"})

#: Files that read a strategy halt file to STOP something, with the keys they read.
_ACTING_STRATEGY_HALT_READERS = {
    "src/sibyl/cli/festina_cli.py": {"festina"},
    "src/sibyl/trading/basis/orchestrator.py": {"basis_harvest"},
    "src/sibyl/trading/funding_orchestrator.py": {"funding_harvest"},
    "src/sibyl/trading/put_write_orchestrator.py": {"put_write"},
}
#: Files that read one only to SHOW it (or, tournament_rank, to skip a re-trip).
_DISPLAY_STRATEGY_HALT_READERS = {
    "src/sibyl/cli/kill_switch_cli.py",
    "src/sibyl/monitoring/llm_tools.py",
    "src/sibyl/monitoring/metrics.py",
    "src/sibyl/monitoring/ops_dashboard.py",
    "src/sibyl/monitoring/portal_routes.py",
    "src/sibyl/supervisor/analyst.py",
    "scripts/tournament_rank.py",
}
#: Files that build the halt directory's path themselves (bypassing the API).
_PATH_LITERAL_HALT_DIR_FILES = {
    "src/sibyl/monitoring/strategy_kill_switch.py",  # the owner
    "src/sibyl/monitoring/decision_support.py",  # lists active halts for display
    "scripts/killswitch_event_dispatch.py",  # alert dispatcher, trades nothing
    "scripts/trace_worklist.py",  # builds a fixture tree
}


def _py_files() -> list[Path]:
    return [p for base in ("src", "scripts") for p in sorted((_REPO / base).rglob("*.py"))]


def _rel(path: Path) -> str:
    return path.relative_to(_REPO).as_posix()


def strategy_halt_reads(source: str) -> set[str | None] | None:
    """Keys passed to ``strategy_kill_switch``'s read API, or None if never read.

    Catches every import alias and module alias; importing a read function
    at all makes the file a reader, even before it is used. A non-literal key
    is None unless it is a module-level string constant.
    """
    tree = ast.parse(source)
    consts: dict[str, str] = {}
    for n in tree.body:
        if not isinstance(n, (ast.Assign, ast.AnnAssign)):
            continue
        if isinstance(n.value, ast.Constant) and isinstance(n.value.value, str):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            consts.update({t.id: n.value.value for t in targets if isinstance(t, ast.Name)})
    fn_alias: set[str] = set()
    mod_alias: set[str] = {_SKS}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == _SKS:
            for a in node.names:
                if a.name == "*":
                    fn_alias |= _SKS_READ_API
                elif a.name in _SKS_READ_API:
                    fn_alias.add(a.asname or a.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "sibyl.monitoring":
            mod_alias |= {
                a.asname or a.name for a in node.names if a.name == "strategy_kill_switch"
            }
        elif isinstance(node, ast.Import):
            mod_alias |= {a.asname for a in node.names if a.name == _SKS and a.asname}

    def _is_read_ref(node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in fn_alias and isinstance(node.ctx, ast.Load)
        if isinstance(node, ast.Attribute):
            return node.attr in _SKS_READ_API and ast.unparse(node.value) in mod_alias
        return False

    if not fn_alias and not any(_is_read_ref(n) for n in ast.walk(tree)):
        return None
    keys: set[str | None] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_read_ref(node.func):
            arg = node.args[0] if node.args else None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                keys.add(arg.value)
            elif isinstance(arg, ast.Name) and arg.id in consts:
                keys.add(consts[arg.id])
            else:
                keys.add(None)
    return keys


def test_scanner_control_catches_every_alias_and_skips_lookalikes() -> None:
    assert strategy_halt_reads(
        "from sibyl.monitoring.strategy_kill_switch import is_halted as h\nh('k1')\n"
    ) == {"k1"}
    assert strategy_halt_reads(
        "from sibyl.monitoring import strategy_kill_switch as s\ns._halt_path('k2')\n"
    ) == {"k2"}
    assert strategy_halt_reads(
        "import sibyl.monitoring.strategy_kill_switch as m\nK = 'k3'\nm.is_halted(K)\n"
    ) == {"k3"}
    assert strategy_halt_reads(
        "from sibyl.monitoring.strategy_kill_switch import *\nK: str = 'k4'\nis_halted(K)\n"
    ) == {"k4"}
    assert (
        strategy_halt_reads(
            "from sibyl.monitoring.strategy_kill_switch import _halt_dir\ncb = _halt_dir\n"
        )
        == set()
    )
    # An import alone already makes a reader (sweep mutant W1 survived without this).
    assert (
        strategy_halt_reads("from sibyl.monitoring.strategy_kill_switch import is_halted as _h\n")
        == set()
    )
    # Lookalikes: the data-quality halt's is_halted, and the writer.
    assert (
        strategy_halt_reads("from sibyl.risk.data_quality_halt import is_halted\nis_halted('c')\n")
        is None
    )
    assert (
        strategy_halt_reads(
            "from sibyl.monitoring.strategy_kill_switch import halt_file\nhalt_file('x', 'y')\n"
        )
        is None
    )


# Parses every Python file in the tree by design, so scoping it would weaken it; it gets
# its own budget instead of the global 60 s. Measured 2026-10-21 at -n 0 on the Mac:
# 3.3 s quiet, 10.1 s beside a concurrent pytest run. CI runners share gmk's 16 cores
# with the production fleet, so a run there is several times slower again (a sibling
# scan went past 60 s on #2623). 5x the loaded figure would not clear 60 s, hence 180.
@pytest.mark.timeout(180)
def test_tripwire_strategy_halt_file_readers_are_the_ones_the_notes_name() -> None:
    from sibyl.monitoring.slack_app import STRATEGY_HALT_FILE_READERS

    found: dict[str, set[str | None]] = {}
    for path in _py_files():
        rel = _rel(path)
        if rel == "src/sibyl/monitoring/strategy_kill_switch.py":
            continue
        keys = strategy_halt_reads(path.read_text())
        if keys is not None:
            found[rel] = keys
    expected = set(_ACTING_STRATEGY_HALT_READERS) | _DISPLAY_STRATEGY_HALT_READERS
    assert set(found) == expected, (
        "a strategy halt-file reader appeared or vanished: classify it here, and "
        "revisit slack_app.STRATEGY_HALT_FILE_READERS and its notes"
    )
    for rel, keys in _ACTING_STRATEGY_HALT_READERS.items():
        assert found[rel] == keys, rel
    acting_keys = set().union(*_ACTING_STRATEGY_HALT_READERS.values())
    assert set(STRATEGY_HALT_FILE_READERS) == acting_keys


def _path_literal_halt_dir(source: str) -> bool:
    names = {"kill_switches", "data/kill_switches"}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if isinstance(node.right, ast.Constant) and node.right.value in names:
                return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "Path"
        ):
            arg = node.args[0] if node.args else None
            if isinstance(arg, ast.Constant) and arg.value in names:
                return True
    return False


# Parses every Python file in the tree by design, so scoping it would weaken it; it gets
# its own budget instead of the global 60 s. Measured 2026-10-21 at -n 0 on the Mac:
# 2.3 s quiet, 7.0 s beside a concurrent pytest run. CI runners share gmk's 16 cores
# with the production fleet, so a run there is several times slower again (a sibling
# scan went past 60 s on #2623). 5x the loaded figure would not clear 60 s, hence 180.
@pytest.mark.timeout(180)
def test_tripwire_nothing_else_builds_the_halt_dir_path() -> None:
    found = {_rel(p) for p in _py_files() if _path_literal_halt_dir(p.read_text())}
    assert found == _PATH_LITERAL_HALT_DIR_FILES


#: Python files naming the IPC halt file: the owner and two DISPLAY readers.
_PY_IPC_HALT_FILES = {
    "src/sibyl/ipc/bridge.py",
    "src/sibyl/cli/status_cli.py",
    "src/sibyl/monitoring/ops_dashboard.py",
}
#: Shell scripts naming it: a shutdown-halt clearer, the revalidation cycle's
#: evidence check (it corroborates its own exit code, trades nothing), a snapshot.
_SH_IPC_HALT_FILES = {
    "scripts/clear_shutdown_halt.sh",
    "scripts/equities_revalidate_cycle.sh",
    "scripts/outage_snapshot.sh",
}


# Parses every Python file in the tree by design, so scoping it would weaken it; it gets
# its own budget instead of the global 60 s. Measured 2026-10-21 at -n 0 on the Mac:
# 2.3 s quiet, 7.6 s beside a concurrent pytest run. CI runners share gmk's 16 cores
# with the production fleet, so a run there is several times slower again (a sibling
# scan went past 60 s on #2623). 5x the loaded figure would not clear 60 s, hence 180.
@pytest.mark.timeout(180)
def test_tripwire_no_python_code_reads_the_ipc_halt() -> None:
    readers = set()
    named = set()
    for path in _py_files():
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and node.attr == "read_halt":
                readers.add(_rel(path))
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and (node.value == "halt.json" or node.value.endswith("sibyl-dx/halt.json"))
            ):
                named.add(_rel(path))
    assert readers == set(), "a Python IPC halt reader appeared: revisit HALT_EFFECT_NOTE"
    assert named == _PY_IPC_HALT_FILES


def test_tripwire_only_the_ocaml_trader_reads_the_ipc_halt() -> None:
    ocaml = [
        p
        for base in ("ocaml/lib", "ocaml/bin")
        for pat in ("*.ml", "*.mli")
        for p in sorted((_REPO / base).rglob(pat))
    ]
    if not ocaml:
        pytest.skip("no OCaml sources in this checkout")
    found = {
        _rel(p)
        for p in ocaml
        if _rel(p) != "ocaml/lib/ipc/bridge.ml" and re.search(r"\bread_halt\b", p.read_text())
    }
    assert found == {"ocaml/lib/trading/trader.ml"}
    shell = [p for base in ("scripts", "deploy") for p in sorted((_REPO / base).rglob("*.sh"))]
    assert {_rel(p) for p in shell if "halt.json" in p.read_text()} == _SH_IPC_HALT_FILES
