"""panel_cli: the JSON CLI the hunt red team runs panel_consult through (PR3).

Network-free: every leg coroutine is replaced in ``server._PROVIDERS`` and provider
availability is stubbed, so no key, codex binary or HTTP call is used. Run under this
tool's own project:

    uv run --directory tools/mcp-expert-panel --with pytest python -m pytest test_panel_cli.py -q
"""

from __future__ import annotations

import asyncio
import io
import json
import pathlib
import subprocess
import sys

import panel_cli
import pytest
import server

HERE = pathlib.Path(__file__).resolve().parent
ALL = tuple(server._PROVIDERS)


@pytest.fixture
def fake_legs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every provider 'available'; each leg answers with text holding a '---' rule (the
    reason the shim returns legs instead of splitting the rendered markdown); Grok raises."""
    called: list[str] = []
    monkeypatch.setattr(server, "_available_models", lambda: list(ALL))
    for name, (env, _fn, model, cost) in list(server._PROVIDERS.items()):

        def make(n: str):
            async def leg(system, prompt, model, max_tokens, effort):
                called.append(n)
                if n == "grok":
                    raise TimeoutError("slow")
                return f"{n} answer to {prompt[:8]}\n\n---\n\nsecond part ({effort})"

            return leg

        monkeypatch.setitem(server._PROVIDERS, name, (env, make(name), model, cost))
    return called


def _run(payload: object) -> tuple[int, dict]:
    out = io.StringIO()
    text = payload if isinstance(payload, str) else json.dumps(payload)
    rc = panel_cli.main(stdin=io.StringIO(text), stdout=out)
    return rc, json.loads(out.getvalue())


PAYLOAD = {
    "question": "For each spec S1..Sk ...",
    "context": '{"specs": []}',
    "state_brief": "",
    "providers": "",
    "reasoning_effort": "high",
    "require_all": True,
}


def test_returns_every_leg_and_the_byte_identical_rendered_markdown(fake_legs) -> None:
    rc, out = _run(PAYLOAD)
    assert rc == 0
    assert list(out["legs"]) == [server._LABELS[n] for n in ALL]
    assert out["legs"]["Grok"].startswith("[ERROR] Grok raised: TimeoutError")
    assert out["legs"]["Gemini"] == "gemini answer to For each\n\n---\n\nsecond part (high)"
    golden = asyncio.run(
        server.panel_consult(
            question=PAYLOAD["question"],
            context=PAYLOAD["context"],
            state_brief="",
            providers="",
            reasoning_effort="high",
        )
    )
    assert out["rendered"] == golden
    for text in out["legs"].values():
        assert text in out["rendered"]
    assert out["selected"] == list(ALL)
    assert out["models"] == {n: server._PROVIDERS[n][2] for n in ALL}
    assert out["effort"] == "high" and out["state_status"] == "NONE"
    assert out["started_at"].endswith("Z") and out["finished_at"].endswith("Z")
    assert set(out["status"]) >= {"available", "providers"}
    # one gather: each leg ran once for the shim and once for the golden call
    assert sorted(fake_legs) == sorted(list(ALL) * 2)


def test_a_state_brief_renders_exactly_as_panel_consult_does(fake_legs) -> None:
    brief = "not a valid brief"
    rc, out = _run({**PAYLOAD, "state_brief": brief})
    assert rc == 0
    golden = asyncio.run(
        server.panel_consult(
            question=PAYLOAD["question"], context=PAYLOAD["context"], state_brief=brief,
            reasoning_effort="high",
        )
    )  # fmt: skip
    assert out["rendered"] == golden
    assert out["state_status"].split()[0] in {"INVALID", "UNAVAILABLE", "STALE", "VALID"}
    assert out["state_status"] != "NONE"


def test_refuses_before_spending_unless_all_seven_legs_are_selected(
    fake_legs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "_available_models", lambda: [n for n in ALL if n != "openai"])
    rc, out = _run(PAYLOAD)
    assert rc == 3 and out["error"] == "SELECTION"
    assert "openai" not in out["selected"] and out["required"] == list(ALL)
    assert fake_legs == []


def test_a_provider_subset_is_refused_when_all_are_required(fake_legs) -> None:
    rc, out = _run({**PAYLOAD, "providers": "gemini,openai"})
    assert rc == 3 and out["selected"] == ["gemini", "openai"]
    assert fake_legs == []


def test_a_subset_runs_only_when_require_all_is_false(fake_legs) -> None:
    rc, out = _run({**PAYLOAD, "providers": "gemini,openai", "require_all": False})
    assert rc == 0 and list(out["legs"]) == ["Gemini", "OpenAI"]
    assert sorted(fake_legs) == ["gemini", "openai"]


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        json.dumps([1]),
        json.dumps({"context": "c"}),  # no question
        json.dumps({**PAYLOAD, "question": 3}),
        json.dumps({**PAYLOAD, "surprise": 1}),
        json.dumps({**PAYLOAD, "require_all": "yes"}),
    ],
)
def test_bad_input_exits_2_and_spends_nothing(fake_legs, payload: str) -> None:
    rc, out = _run(payload)
    assert rc == 2 and out["error"] == "BAD_INPUT"
    assert fake_legs == []


def test_the_gather_hook_is_restored(fake_legs) -> None:
    original = server._gather_panel
    _run(PAYLOAD)
    assert server._gather_panel is original


def test_the_shim_never_imports_sibyl() -> None:
    import ast

    tree = ast.parse((HERE / "panel_cli.py").read_text(encoding="utf-8"))
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not any(m == "sibyl" or m.startswith("sibyl.") for m in names)
    assert "server" in names


def test_this_file_is_collected() -> None:
    import tomllib

    cfg = tomllib.loads((HERE / "pyproject.toml").read_text(encoding="utf-8"))
    assert "test_panel_cli.py" in cfg["tool"]["pytest"]["ini_options"]["testpaths"]


def test_the_script_entrypoint_speaks_json_on_stdout() -> None:
    proc = subprocess.run(
        [sys.executable, str(HERE / "panel_cli.py")],
        input="not json",
        capture_output=True,
        text=True,
        timeout=120,
        cwd=HERE,
        check=False,
    )
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["error"] == "BAD_INPUT"


def test_an_empty_selection_without_require_all_exits_4_with_no_legs(fake_legs) -> None:
    rc, out = _run({**PAYLOAD, "providers": "nosuchleg", "require_all": False})
    assert rc == 4 and out["error"] == "NO_LEGS"
    assert fake_legs == []


def test_every_leg_errored_exits_nonzero_with_the_raw_legs(
    fake_legs, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, (env, _fn, model, cost) in list(server._PROVIDERS.items()):

        async def leg(system, prompt, model, max_tokens, effort, n=name):
            raise TimeoutError(f"{n} slow")

        monkeypatch.setitem(server._PROVIDERS, name, (env, leg, model, cost))
    rc, out = _run(PAYLOAD)
    assert rc == panel_cli.EXIT_ALL_LEGS_ERRORED and out["error"] == "ALL_LEGS_ERRORED"
    assert len(out["legs"]) == 7
    assert all(t.startswith("[ERROR]") for t in out["legs"].values())
    assert out["rendered"].startswith("## External Consultation")
