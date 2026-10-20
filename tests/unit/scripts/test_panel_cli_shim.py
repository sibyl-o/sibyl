"""tools/mcp-expert-panel/panel_cli.py, from the sibyl test suite (CI coverage).

The shim's own suite (``tools/mcp-expert-panel/test_panel_cli.py``) runs under that
tool's uv project, which CI does not run. This file covers the shim's pure parts and its
``main()`` decision logic from the sibyl venv WITHOUT importing ``server.py``: the shim
imports ``server`` lazily, so it loads by file path with stdlib only, and ``main()`` is
driven against a stand-in ``server`` module injected into ``sys.modules`` for the test.
The byte-identical ``rendered`` golden against the real ``server.panel_consult`` stays
in the tool's own suite (it needs the tool's dependencies).
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]
SHIM = REPO / "tools" / "mcp-expert-panel" / "panel_cli.py"
NAMES = ("gemini", "openai", "grok", "deepseek", "glm", "kimi", "mistral")
LABELS = {n: n.capitalize() for n in NAMES}


def _load_shim() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("panel_cli_under_test", SHIM)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def shim(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    monkeypatch.delitem(sys.modules, "server", raising=False)
    return _load_shim()


def _fake_server(answers: dict[str, str], available: tuple[str, ...] = NAMES) -> Any:
    srv = types.ModuleType("server")
    srv._PROVIDERS = {n: (None, None, f"{n}-model", "paid") for n in NAMES}  # type: ignore[attr-defined]
    srv._LABELS = LABELS  # type: ignore[attr-defined]
    srv.calls = []  # type: ignore[attr-defined]

    def select(providers: str) -> list[str]:
        if not providers:
            return list(available)
        want = {p.strip() for p in providers.split(",")}
        return [n for n in available if n in want]

    async def gather(system: Any, prompt: Any, selected: Any, models: Any, effort: Any) -> Any:
        srv.calls.append(list(selected))  # type: ignore[attr-defined]
        return {LABELS[n]: answers[LABELS[n]] for n in selected}

    async def panel_consult(**kw: Any) -> str:
        legs = await srv._gather_panel("sys", kw["question"], select(kw["providers"]), {}, "high")  # type: ignore[attr-defined]
        return "## External Consultation\n\n" + "\n\n---\n\n".join(
            f"**{k}:**\n{v}" for k, v in legs.items()
        )

    srv._select_providers = select  # type: ignore[attr-defined]
    srv._gather_panel = gather  # type: ignore[attr-defined]
    srv.panel_consult = panel_consult  # type: ignore[attr-defined]
    srv._status_payload = lambda: {"available": list(available)}  # type: ignore[attr-defined]
    srv.validate_state_brief = lambda b: ("VALID", "", "", "0" * 64)  # type: ignore[attr-defined]
    return srv


def _main(shim: types.ModuleType, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    out = io.StringIO()
    rc = shim.main(stdin=io.StringIO(json.dumps(payload)), stdout=out)
    return rc, json.loads(out.getvalue())


def test_the_shim_loads_without_server_on_the_path(shim: types.ModuleType) -> None:
    assert "server" not in sys.modules
    assert shim.EXIT_ALL_LEGS_ERRORED not in (0, 2, 3, 4)


@pytest.mark.parametrize(
    "text",
    ["not json", "[1]", '{"context": "c"}', '{"question": 3}', '{"question": "q", "x": 1}',
     '{"question": "q", "require_all": "yes"}', '{"question": "q", "providers": 1}'],
)  # fmt: skip
def test_parse_request_refuses_bad_input(shim: types.ModuleType, text: str) -> None:
    with pytest.raises(shim.BadInput):
        shim.parse_request(text)


def test_parse_request_fills_defaults(shim: types.ModuleType) -> None:
    assert shim.parse_request('{"question": "q"}') == {
        "question": "q", "context": "", "state_brief": "", "providers": "",
        "reasoning_effort": "high", "require_all": True,
    }  # fmt: skip


def test_all_legs_errored(shim: types.ModuleType) -> None:
    assert shim.all_legs_errored({"A": "[ERROR] x", "B": "  [ERROR] y"})
    assert not shim.all_legs_errored({"A": "[ERROR] x", "B": "an answer"})
    assert not shim.all_legs_errored({})


def test_main_answers_with_every_leg(
    shim: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = _fake_server({LABELS[n]: f"{n} says" for n in NAMES})
    monkeypatch.setitem(sys.modules, "server", srv)
    rc, out = _main(shim, {"question": "q"})
    assert rc == 0 and list(out["legs"]) == [LABELS[n] for n in NAMES]
    assert srv._gather_panel is not None and len(srv.calls) == 1


def test_main_refuses_before_spending_without_all_seven(
    shim: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = _fake_server({LABELS[n]: "x" for n in NAMES}, available=NAMES[:-1])
    monkeypatch.setitem(sys.modules, "server", srv)
    rc, out = _main(shim, {"question": "q"})
    assert rc == shim.EXIT_SELECTION == 3 and out["error"] == "SELECTION"
    assert srv.calls == []


def test_main_exits_nonzero_when_every_leg_errored_and_keeps_the_raw(
    shim: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = _fake_server({LABELS[n]: f"[ERROR] {n} raised: timeout" for n in NAMES})
    monkeypatch.setitem(sys.modules, "server", srv)
    rc, out = _main(shim, {"question": "q"})
    assert rc == shim.EXIT_ALL_LEGS_ERRORED and out["error"] == "ALL_LEGS_ERRORED"
    assert set(out["legs"]) == set(LABELS.values()) and out["rendered"].startswith("## External")


def test_main_one_good_leg_is_an_answer(
    shim: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = {LABELS[n]: f"[ERROR] {n}" for n in NAMES}
    answers["Gemini"] = "an answer"
    monkeypatch.setitem(sys.modules, "server", _fake_server(answers))
    rc, _ = _main(shim, {"question": "q"})
    assert rc == 0


# ---- panel round 1 fold (A1c): once paid, the legs always reach stdout -----------------
def test_r1_a1c_a_lone_surrogate_leg_is_emitted_as_ascii_json(
    shim: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = {LABELS[n]: f"{n} says" for n in NAMES}
    answers["Kimi"] = "ok \ud800"  # e.g. a truncated emoji escape in a leg reply
    srv = _fake_server(answers)
    monkeypatch.setitem(sys.modules, "server", srv)
    buf = io.BytesIO()
    out = io.TextIOWrapper(buf, encoding="utf-8", errors="strict")
    rc = shim.main(stdin=io.StringIO('{"question": "q"}'), stdout=out)
    out.flush()
    text = buf.getvalue().decode("ascii")
    assert rc == 0 and json.loads(text)["legs"]["Kimi"] == "ok \ud800"
    assert len(srv.calls) == 1


def test_r1_a1c_a_failure_after_the_paid_call_still_emits_the_legs(
    shim: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = _fake_server({LABELS[n]: f"{n} says" for n in NAMES})

    def broken_status() -> dict[str, Any]:
        raise RuntimeError("status probe failed")

    srv._status_payload = broken_status  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "server", srv)
    rc, out = _main(shim, {"question": "q"})
    assert rc == shim.EXIT_AFTER_SPEND and rc not in (0, 2, 3)
    assert out["error"] == "POST_CONSULT" and "status probe failed" in out["detail"]
    assert set(out["legs"]) == set(LABELS.values()) and out["rendered"].startswith("## External")
    assert len(srv.calls) == 1


def test_r1_a1c_a_render_failure_after_the_gather_still_emits_the_legs(
    shim: types.ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = _fake_server({LABELS[n]: f"{n} says" for n in NAMES})
    inner = srv.panel_consult

    async def render_fails(**kw: Any) -> str:
        await inner(**kw)
        raise ValueError("render broke")

    srv.panel_consult = render_fails  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "server", srv)
    rc, out = _main(shim, {"question": "q"})
    assert rc == shim.EXIT_AFTER_SPEND and out["error"] == "POST_CONSULT"
    assert set(out["legs"]) == set(LABELS.values()) and out["rendered"] == ""


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt(), SystemExit(3)], ids=repr)
def test_2635_f7_a_base_exception_after_the_gather_still_emits_the_legs(
    shim: types.ModuleType, monkeypatch: pytest.MonkeyPatch, interrupt: BaseException
) -> None:
    # #2635 F7: not an Exception, still after the paid gather: exit 6 with every leg.
    srv = _fake_server({LABELS[n]: f"{n} says" for n in NAMES})

    def interrupted() -> dict[str, Any]:
        raise interrupt

    srv._status_payload = interrupted  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "server", srv)
    try:
        rc, out = _main(shim, {"question": "q"})
    except BaseException as exc:  # noqa: BLE001 (an escape would abort the whole session)
        pytest.fail(f"{type(exc).__name__} escaped main() after the paid gather")
    assert rc == shim.EXIT_AFTER_SPEND and out["error"] == "POST_CONSULT"
    assert out["detail"].startswith(type(interrupt).__name__)
    assert set(out["legs"]) == set(LABELS.values()) and out["rendered"].startswith("## External")
    assert len(srv.calls) == 1
