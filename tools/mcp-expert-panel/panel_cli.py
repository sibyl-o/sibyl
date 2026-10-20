"""JSON CLI over ``panel_consult`` for the hunt red team (sibyl PR3, PLAN §3).

The hunt cycle (``sibyl.research.hunt_cycle.LivePanelRedTeam``) runs this under the
tool's OWN uv project, so ``server.py`` is never imported into the sibyl venv:

    uv run --directory tools/mcp-expert-panel python panel_cli.py < request.json

stdin, one JSON object (no other keys):
    ``question`` (str, required), ``context``, ``state_brief``, ``providers`` (str, default
    ""), ``reasoning_effort`` (str, default "high"), ``require_all`` (bool, default true).

stdout, one JSON object:
    ``rendered``      the exact markdown ``server.panel_consult`` returns (it IS that call's
                      return value, not a re-rendering);
    ``legs``          label -> verbatim leg text, captured from the same single gather
                      (a failed leg is its ``[ERROR] ...`` text);
    ``selected``, ``models``, ``effort``, ``state_status``, ``started_at``,
    ``finished_at``, ``status`` (``server._status_payload()``: key fingerprints only).

Exit codes: 0 answered (a failed leg is data, not a failure, as long as at least one leg
answered); 2 bad input; 3 refused before spending: ``require_all`` and fewer than all
providers selected (on a host without ``codex`` the OpenAI leg is absent, so the red team
cannot run there); 4 the panel returned no legs; 5 every leg returned ``[ERROR] ...``
(the calls were made: the object still carries ``rendered`` and ``legs`` so the caller
can record them); 6 ``POST_CONSULT``: something raised AFTER the paid call started (the
render, the status probe, the metadata), and the object still carries every leg captured
so far plus ``rendered`` (``""`` when the render itself failed) and ``detail``. Every exit
prints one JSON object; errors carry ``error``. stdout is ASCII JSON (``ensure_ascii``),
so no leg text (a lone surrogate from a truncated emoji escape included) can make the
print itself fail after the legs were paid.

``server`` is imported lazily (inside the functions that need it), so the pure parts
(:func:`parse_request`, :func:`all_legs_errored`, the exit codes) load with the stdlib
only; ``tests/unit/scripts/test_panel_cli_shim.py`` exercises them from the sibyl venv,
where ``server.py`` is never importable.

The legs are captured by wrapping ``server._gather_panel`` for the duration of the one
``panel_consult`` call (restored in ``finally``), so ``server.py`` needs no refactor and the
MCP tool's output stays byte-identical. This file is standalone: it must not import sibyl.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime
from types import ModuleType
from typing import Any, TextIO

DEFAULTS: dict[str, Any] = {
    "context": "",
    "state_brief": "",
    "providers": "",
    "reasoning_effort": "high",
    "require_all": True,
}
EXIT_OK, EXIT_BAD_INPUT, EXIT_SELECTION, EXIT_NO_LEGS = 0, 2, 3, 4
EXIT_ALL_LEGS_ERRORED = 5
EXIT_AFTER_SPEND = 6
ERROR_PREFIX = "[ERROR]"


def _server() -> ModuleType:
    """The panel server, imported on first use (never at module import)."""
    import server

    return server


def all_legs_errored(legs: dict[str, str]) -> bool:
    """True when there is at least one leg and every leg is an ``[ERROR] ...`` text."""
    return bool(legs) and all(t.lstrip().startswith(ERROR_PREFIX) for t in legs.values())


class BadInput(ValueError):
    pass


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_request(text: str) -> dict[str, Any]:
    try:
        req = json.loads(text)
    except ValueError as exc:
        raise BadInput(f"stdin is not JSON: {exc}") from exc
    if not isinstance(req, dict):
        raise BadInput("stdin must be one JSON object")
    unknown = sorted(set(req) - set(DEFAULTS) - {"question"})
    if unknown:
        raise BadInput(f"unknown keys {unknown}")
    if not isinstance(req.get("question"), str) or not req["question"].strip():
        raise BadInput("question must be a non-empty string")
    out = {**DEFAULTS, **req}
    for key in ("context", "state_brief", "providers", "reasoning_effort"):
        if not isinstance(out[key], str):
            raise BadInput(f"{key} must be a string")
    if not isinstance(out["require_all"], bool):
        raise BadInput("require_all must be true or false")
    return out


def _state_status(state_brief: str) -> str:
    if not state_brief.strip():
        return "NONE"
    status, _reason, _measured, sha = _server().validate_state_brief(state_brief)
    return f"{status} {sha[:12]}" if sha else status


async def consult(
    req: dict[str, Any], captured: dict[str, str] | None = None
) -> tuple[str, dict[str, str]]:
    """ONE ``panel_consult`` call; returns (its rendered markdown, the legs it gathered).
    The legs are also written into ``captured`` as soon as the gather returns, so a
    caller still holds them if the render raises afterwards."""
    server = _server()
    captured = {} if captured is None else captured
    original = server._gather_panel

    async def capture(system, prompt, selected, models, effort):
        answers = await original(system, prompt, selected, models, effort)
        captured.update(answers)
        return answers

    server._gather_panel = capture
    try:
        rendered = await server.panel_consult(
            question=req["question"],
            context=req["context"],
            state_brief=req["state_brief"],
            providers=req["providers"],
            reasoning_effort=req["reasoning_effort"],
        )
    finally:
        server._gather_panel = original
    return rendered, captured


def main(stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout

    def emit(obj: dict[str, Any], rc: int) -> int:
        stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
        stdout.flush()
        return rc

    try:
        req = parse_request(stdin.read())
    except BadInput as exc:
        return emit({"error": "BAD_INPUT", "detail": str(exc)}, EXIT_BAD_INPUT)
    server = _server()
    selected = server._select_providers(req["providers"])
    required = list(server._PROVIDERS)
    if req["require_all"] and sorted(selected) != sorted(required):
        return emit(
            {
                "error": "SELECTION",
                "detail": "the red team needs every leg; refusing before any call",
                "selected": selected,
                "required": required,
                "status": server._status_payload(),
            },
            EXIT_SELECTION,
        )
    started = _now()
    captured: dict[str, str] = {}
    rendered = ""
    # From here on the legs may have been paid: whatever raises, they are emitted.
    try:
        rendered, legs = asyncio.run(consult(req, captured))
        finished = _now()
        if not legs:
            return emit({"error": "NO_LEGS", "detail": rendered}, EXIT_NO_LEGS)
        failed = all_legs_errored(legs)
        obj = {
            **({"error": "ALL_LEGS_ERRORED"} if failed else {}),
            "rendered": rendered,
            "legs": legs,
            "selected": selected,
            "models": {n: server._PROVIDERS[n][2] for n in selected},
            "effort": req["reasoning_effort"],
            "state_status": _state_status(req["state_brief"]),
            "started_at": started,
            "finished_at": finished,
            "status": server._status_payload(),
        }
    # BaseException, not Exception (#2635): a KeyboardInterrupt or SystemExit after the
    # gather would otherwise print nothing and lose the paid legs. It is not re-raised:
    # this process exits as soon as main() returns anyway, and re-raising would put an
    # undocumented exit code (1, 130 or the SystemExit's own) on what is a post-spend reply,
    # so the caller's record could no longer say "exit 6: paid, legs carried".
    except BaseException as exc:  # noqa: BLE001 (paid: emit, never lose, the legs)
        return emit(
            {
                "error": "POST_CONSULT",
                "detail": f"{type(exc).__name__}: {exc}",
                "rendered": rendered,
                "legs": dict(captured),
                "selected": selected,
                "started_at": started,
            },
            EXIT_AFTER_SPEND,
        )
    return emit(obj, EXIT_ALL_LEGS_ERRORED if failed else EXIT_OK)


if __name__ == "__main__":
    sys.exit(main())
