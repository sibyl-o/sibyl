"""Contract tests for routine 08 (research-hypothesis).

Routine 08 drains a HYPOTHESIS ticket, asks an LLM to read a paper and
propose feature candidates, then enqueues the accepted candidates back
into the research queue.

THE BUG this suite guards against
---------------------------------
The routine used to enqueue each accepted candidate as a ``TOURNAMENT_RUN``
ticket whose payload was the raw candidate object (``feature_name``,
``extractor_target_file``, ``formula_or_method``, ``data_dependencies``,
``originality_argument`` …) with **no** ``challenger_name`` and no
registered ``ChallengerSpec``.

``scripts/tournament_round.py``'s all-active drainer reads
``payload['challenger_name']``, finds it empty, and terminally
``fail()``s the ticket with ``challenger_not_active:(missing)`` (the #663
queue-advance behavior — intentional, and NOT what we change). So every
one of these tickets was un-scoreable and dead on arrival.

THE FIX
-------
The routine must enqueue the candidates as ``HYPOTHESIS`` tickets carrying
the structured payload that ``scripts/hypothesis_to_tournament.py``'s
materializer understands (``origin`` in its SUPPORTED_ORIGINS, ``title``,
``domain``, ``feature_additions``). The materializer registers a real
ChallengerSpec and enqueues a properly-named, scoreable TOURNAMENT_RUN.

These are shell-script integrity tests (the routine is bash + jq + the
``sibyl research queue`` CLI; CI has no Postgres) — we assert on the
script's structure rather than executing the live PG path.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
ROUTINES_DIR = REPO_ROOT / "deploy" / "claude-routines"
ROUTINE_08 = ROUTINES_DIR / "08-research-hypothesis.sh"
CRONTAB = ROUTINES_DIR / "crontab.txt"


# ── Shell-script integrity ────────────────────────────────────────────────


def test_script_exists_and_executable() -> None:
    assert ROUTINE_08.exists(), f"missing {ROUTINE_08}"
    assert ROUTINE_08.stat().st_mode & 0o111, f"{ROUTINE_08} must be chmod +x"


def test_script_parses() -> None:
    """`bash -n` must succeed (no syntax errors)."""
    bash = shutil.which("bash")
    assert bash, "bash not on PATH"
    result = subprocess.run(
        [bash, "-n", str(ROUTINE_08)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, (
        f"{ROUTINE_08.name} failed bash -n:\nstdout: {result.stdout}\nstderr: {result.stderr}"
    )


def test_script_uses_pipefail() -> None:
    text = ROUTINE_08.read_text()
    assert "set -euo pipefail" in text, "must `set -euo pipefail`"


def test_script_sources_lib_lessons() -> None:
    text = ROUTINE_08.read_text()
    assert "_lib_lessons.sh" in text, "must source _lib_lessons.sh"


# ── The fix: never mint un-scoreable TOURNAMENT_RUN tickets ────────────────


def _enqueue_lines(text: str) -> list[str]:
    """Every line that runs `sibyl research queue enqueue`."""
    return [ln for ln in text.splitlines() if re.search(r"research queue enqueue", ln)]


def test_script_does_not_enqueue_tournament_run_directly() -> None:
    """The producer must NOT enqueue TOURNAMENT_RUN tickets.

    A TOURNAMENT_RUN whose payload has no ``challenger_name`` (and no
    registered ChallengerSpec) is un-scoreable — the tournament runner
    terminally fails it with ``challenger_not_active:(missing)``. The
    candidate proposals must go through the HYPOTHESIS → materializer path
    that registers a real challenger first.
    """
    enqueues = _enqueue_lines(ROUTINE_08.read_text())
    assert enqueues, "routine 08 must still enqueue follow-up tickets"
    offenders = [ln for ln in enqueues if "TOURNAMENT_RUN" in ln]
    assert not offenders, (
        "routine 08 must NOT enqueue TOURNAMENT_RUN directly — those tickets "
        "carry no challenger_name and the tournament runner terminally fails "
        "them as challenger_not_active. Route via HYPOTHESIS instead. "
        f"Offending line(s): {offenders}"
    )


def test_script_enqueues_hypothesis_tickets() -> None:
    """Accepted candidates must be routed as HYPOTHESIS tickets so the
    hypothesis_to_tournament materializer can register a ChallengerSpec."""
    enqueues = _enqueue_lines(ROUTINE_08.read_text())
    assert any("HYPOTHESIS" in ln for ln in enqueues), (
        "routine 08 must enqueue accepted candidates as HYPOTHESIS tickets "
        "(materializer registers the challenger + the scoreable TOURNAMENT_RUN)"
    )


def test_hypothesis_payload_carries_materializer_keys() -> None:
    """The HYPOTHESIS payload must carry the keys the materializer reads.

    ``scripts/hypothesis_to_tournament.py`` requires ``origin`` (in its
    SUPPORTED_ORIGINS) and reads ``title``/``domain``/``feature_additions``.
    Without them the HYPOTHESIS is itself skipped (unsupported_origin) and
    the loop never closes.
    """
    text = ROUTINE_08.read_text()
    for key in ("origin", "title", "domain", "feature_additions"):
        # jq object construction accepts bare keys (origin:) or quoted ("origin":).
        assert re.search(rf'(?:"{key}"|\b{key})\s*:', text), (
            f"HYPOTHESIS payload must set {key!r} so the materializer accepts it"
        )


def _materializer_supported_origins() -> set[str]:
    """Read SUPPORTED_ORIGINS from hypothesis_to_tournament.py via AST.

    We parse the literal rather than importing the script as a module —
    the script is a CLI under ``scripts/`` (not an importable package)
    and a frozenset({...}) literal is trivially recoverable statically.
    """
    import ast

    src = (REPO_ROOT / "scripts" / "hypothesis_to_tournament.py").read_text()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SUPPORTED_ORIGINS" for t in node.targets
        ):
            # frozenset({"a", "b"}) — the arg is a set literal of str constants.
            origins: set[str] = set()
            for sub in ast.walk(node.value):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    origins.add(sub.value)
            return origins
    raise AssertionError("could not find SUPPORTED_ORIGINS in hypothesis_to_tournament.py")


def test_hypothesis_origin_is_materializer_supported() -> None:
    """The ``origin`` must be one the materializer supports, else the
    re-routed HYPOTHESIS is skipped with unsupported_origin and dies."""
    supported = _materializer_supported_origins()
    assert supported, "expected hypothesis_to_tournament.SUPPORTED_ORIGINS to be non-empty"

    text = ROUTINE_08.read_text()
    # jq object construction accepts bare keys (origin:) or quoted ("origin":).
    origins = set(re.findall(r'(?:"origin"|\borigin)\s*:\s*"([^"]+)"', text))
    assert origins, "routine 08 must set a literal origin on the HYPOTHESIS payload"
    assert origins & supported, (
        f"routine 08 origin(s) {origins} must intersect the materializer's "
        f"SUPPORTED_ORIGINS {supported}"
    )


# ── Crontab wiring (unchanged) ─────────────────────────────────────────────


def test_crontab_wires_routine_08() -> None:
    text = CRONTAB.read_text()
    assert re.search(r"08-research-hypothesis\.sh", text), (
        "crontab.txt must still schedule 08-research-hypothesis.sh"
    )
