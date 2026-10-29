"""The DRY hunt cycle (PILOT PR3, PLAN §3): packets -> generator -> validate -> kill
queries -> red team -> adjudication -> report + graveyard rows.

DRY means: no alpha is spent and nothing is written to ``research_verdicts`` (that comes
with PR1's ledger). The only outputs are files in one run directory.

Stages, in order:

1. **packets**: one packet directory (``packets/<week>/<domain>/``, ``hunt_packets``) is
   loaded and integrity-checked; its cards are copied into the run dir.
2. **generate**: the committed generator prompt (``hunt_spec.load_prompt``) is the system
   text; the data card, terms card, graveyard digest (seed + earlier runs' rows), anomaly
   prompts and the decision-time block rendered from the harness
   (``hunt_spec.decision_time_block``) are the user text. The LLM's reply is saved verbatim.
3. **spec_validate**: ``hunt_spec.parse_generator_output`` + ``batch_problems`` (V9) +
   ``spec_problems`` (V1-V8), then :data:`EXAMPLE_COPY`: a spec whose ``signal.rule_ref``
   and ``signal.params`` equal the prompt's format example (:func:`format_example`, read
   from the system text sent) is refused. A spec with any refusal is VOID (unburied).
4. **kill_query**: each valid spec's own ``kill_query`` runs in the TRAIN sandbox
   (``hunt_sandbox.TrainSandbox``). It must return exactly ONE row with an integer column
   :data:`KILL_COLUMN` (``killed``): 1 = the TRAIN data falsifies the spec, 0 = it does not.
   Any other shape, or a sandbox refusal, voids the spec (fail closed). The row also carries
   the integer :data:`UNITS_COLUMN` (``n_units``, the clusters the population covers): a
   missing, NULL or non-integer ``n_units``, or one below ``hunt_spec.CLUSTER_FLOOR_N``,
   stops the spec before ``killed`` is read (audit #10: over an empty population
   ``CASE WHEN AVG(..) .. ELSE 0`` is ``killed = 0``, which survived). None of those stops
   buries the fingerprint: an unpowered population says nothing about the trade.
   ``hunt_spec`` V7 refuses a ``signal.rule_ref`` outside the :mod:`hunt_rules` catalog
   (``RULE_REF:<reason>``); its params bind in train_check. The catalog is rendered into
   the generator prompt.
4b. **train_check** (:func:`train_check`): each kill-query survivor's catalog rule runs
   once on TRAIN and its fills must be EXACTLY the kill query's population (``n_rows``
   rows and ``n_units`` clusters), else ``POPULATION_MISMATCH``; only then is R_train
   (``hunt.train_estimate``) computed and the cap ``min(5, 0.5 R_train)`` written to the
   report. R_train None or <= 0 stops the spec, and so does a ``target_effect_c`` above the
   cap (``TARGET_ABOVE_CAP``: a DRY survivor must be freeze-viable). Independently of the
   population gate (every domain), :func:`power_floor_check` refuses a decidable
   ``detectable_effect`` row whose ``n_for_target`` is below :func:`n_floor` at that row's
   own alpha (``N_FOR_TARGET_UNDERPOWERED``, reported first). report.md also prints a
   report-only reach line (:func:`reach_line`: the largest declared n, its floor and the
   date it is reached from the run date at the TRAIN cluster rate). :func:`calendar_check`
   is DORMANT: :data:`TIMEBOX_DECISION_DATE` is None (dro 2026-10-23, no firm deadline),
   so it only reports the smallest decidable n's reach date; set to a date, it refuses a
   spec whose smallest decidable n is reached after it (``CALENDAR_INFEASIBLE``, the last
   stop reason after the floor and the population/R_train/cap codes). No alpha is spent;
   no stop here buries.
4c. **respec** (:func:`respec`, ``scripts/hunt/respec.py``; tau 2026-10-23): a finished
   cycle's spec_validate-passed specs re-read against ANOTHER packet's sandbox (the same
   TRAIN cut under another cluster partition): the kill query and the TRAIN stage above,
   at the cycle's run date, through the same :func:`_kill_stage` / :func:`_train_stage`.
   No generator, no panel, nothing written to the run dir: sensitivity only.
5. **red_team**: the survivors are anonymised (``name``/``rank``/``provenance`` dropped)
   and shuffled to ``S1..Sk`` (the map stays in ``redteam/anon_map.json``, never in the
   payload). One ``panel_consult`` call, preceded by its intent record
   ``redteam/shim/attempt-<k>.intent.json``. The backend's RAW reply (the shim's stdout,
   verbatim, then its exit code + stderr) is written, fsync'd and sha-recorded under
   ``redteam/shim/attempt-<k>.*`` BEFORE anything parses it; ``redteam/panel_raw.md``, one
   file per leg and ``redteam/legs.json`` are then DERIVED from that stdout (so a crash
   between those writes resumes from the recorded stdout without calling again). The red
   team fails closed: fewer than :data:`MIN_PARSEABLE_LEGS` parseable legs (an
   ``[ERROR] ...`` leg never parses) is ``PANEL_QUORUM_FAILED`` and NO spec survives. That
   is a panel OUTAGE, not a verdict: those specs are not graveyard rows (never NON_PASS)
   and may be retried in a new run dir; the report says outage, not "no survivors".
6. **adjudicate**: refuses to start unless ``panel_raw.md`` and every leg file match the
   manifest, and (with the default 7 required legs) the legs are exactly
   :data:`PANEL_LABELS` (:class:`AdjudicationRefused` ``RAW_TAMPERED`` /
   ``LEGS_INCOMPLETE``). Legs are parsed from the files on disk. Each objection that claims
   a kill with a ``confirming_query`` has its SQL run BY THE HARNESS in the sandbox
   (identical SQL text from several legs runs once; at most
   :data:`MAX_OBJECTIONS_PER_LEG` objections per leg and :data:`MAX_DISTINCT_QUERIES`
   distinct queries, the rest recorded as ``OVER_LEG_CAP`` / ``OVER_QUERY_CAP``); the
   verbatim result goes to the adjudicator, a bare LLM
   that only labels CONFIRMED / REFUTED / INCONCLUSIVE and must quote one result line. A
   quote that is not a DATA row of that result (the column header and the ``(N rows)``
   footer do not count; a refused query has no data row) downgrades the ruling to
   INCONCLUSIVE. This is a deliberate deviation from PLAN §3's "fresh Claude runs each
   cited query" (INVOKE §2.2): the query is still the evidence, and the stage is
   replayable.
7. **report**: ``report.md`` (every stage as X of N, the red team's parseable legs as
   X of 7, and the line ``k confirmed, r refuted, u other of n``), ``survivors.jsonl``
   (:func:`_survivor_row`: one row per dry survivor, what freeze is handed) and
   ``graveyard.jsonl``:
   one row per spec that did NOT survive (a ``PANEL_QUORUM_FAILED`` spec is neither a
   survivor nor a row: it was never judged), with the single outcome ``NON_PASS`` and the
   stage it stopped at, loadable by ``hunt_packets.GraveyardIndex``. A dry survivor is not
   a graveyard row (it is listed in the report as ``dry_survivor``). A row's
   ``fingerprint`` is set (buried: V2 refuses the same trade forever) only when the TRADE
   was falsified on data: its own kill query killed it, or a CONFIRMED objection did.
   Every other stop (a validation refusal such as an uncited number, a bad kill-query
   shape) records the mechanism with ``fingerprint: null`` and the
   spec's fingerprint under ``unburied_fingerprint``, so fixing the prose is not refused.

Graveyard inputs: the committed seed, every ``graveyard_extra`` file, and with
``graveyard_root`` (the CLI's default :data:`DEFAULT_GRAVEYARD_ROOT`) every earlier run
dir's ``graveyard.jsonl`` under it (:func:`prior_graveyards`), so a dead idea is not
regenerated. The root's files are listed in ``run.json``, and a resume reads that list,
never a fresh glob.

Run dir (:class:`RunDir`): every file is created exclusively (``O_EXCL``), fsync'd, chmod
0o444, and its sha256 appended to ``manifest.jsonl`` (the ordering oracle). Every read
re-verifies the sha. A cycle holds an exclusive ``flock`` on ``<run dir>/run.lock`` for its
whole run, so a second cycle on the same run dir refuses (``RUN_DIR_LOCKED``) before any
call. Every model or panel call is preceded by an INTENT record (request digest, backend,
time; write-once and manifested): ``generate/intent.json``, ``adjudicate/intent.json``,
``redteam/shim/attempt-<k>.intent.json``. Re-running into an existing run dir RESUMES: a
stage whose reply is on disk is reused, never called again (a recorded panel attempt with
exit 0 is re-parsed; one that exited after the panel may have spent is
``PANEL_ALREADY_CALLED``); a stage with an intent but no reply (the process died during
the call, which may have been paid) refuses (``GENERATOR_ATTEMPT_INCOMPLETE``,
``ADJUDICATOR_ATTEMPT_INCOMPLETE``, ``PANEL_ATTEMPT_INCOMPLETE``) and is never called
again from that run dir. So no call is made twice from one run dir; the one exception is
a panel attempt the shim refused BEFORE spending (exit 2 or 3), which is retried as
attempt k+1. A recomputed file must equal the one on disk.

Backends: :class:`HuntLLM` (generator/adjudicator) and :class:`RedTeam` (panel) are
Protocols with Fake, Recorded (fixtures keyed by the request digest; a miss raises
:class:`FixtureMiss`) and Live implementations. :class:`LiveHuntLLM` is
``ClaudeCliClient(bare=True, strict_budget=True)`` in a fresh empty cwd per call (its
subprocess env is the client's allowlist), with ``SIBYL_CLAUDE_CLI_TIMEOUT`` set to
:data:`GENERATOR_TIMEOUT_S` for the call only. cliauth #2620 (the claude CLI auth fix) is
on main, but PR3 makes no live generator call: only the Fake and Recorded backends are
exercised here, and cycle 1 is the first live use.
:class:`LivePanelRedTeam` runs ``tools/mcp-expert-panel/panel_cli.py`` under that tool's
own uv project with JSON on stdin/stdout and an ALLOWLISTED env (:func:`panel_env`: the
base names in :data:`PANEL_ENV_BASE` plus the six provider keys in
:data:`PANEL_KEY_NAMES`; never ``ANTHROPIC_API_KEY``, ``OPENAI_API_KEY`` or a trading
secret); the shim refuses to spend unless all 7 legs are selected, and exits non-zero when
every leg errored.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import random
import re
import shutil
import signal
import sqlite3
import statistics
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from sibyl.research import hunt, hunt_rules, hunt_weather
from sibyl.research import hunt_crypto_steering as steering
from sibyl.research import hunt_spec as hs
from sibyl.research.hunt_packets import (
    SEED_PATH,
    GraveyardIndex,
    PacketIndex,
    canonical_json,
    graveyard_digest,
)
from sibyl.research.hunt_sandbox import SandboxRefused, TrainSandbox

CYCLE_SCHEMA = "hunt-cycle-1"
#: The panel's seven legs (``server._LABELS``); the cycle refuses fewer.
PANEL_LABELS = ("Gemini", "OpenAI", "Grok", "DeepSeek", "GLM", "Kimi", "Mistral")
REQUIRED_LEGS = len(PANEL_LABELS)
#: The red team fails closed below this many PARSEABLE legs (of :data:`REQUIRED_LEGS`):
#: the batch is :data:`PANEL_QUORUM_FAILED` and no spec survives.
MIN_PARSEABLE_LEGS = 5
#: A red team below quorum is an outage: the specs are unjudged and retryable, never
#: graveyard rows and never NON_PASS.
PANEL_QUORUM_FAILED = "PANEL_QUORUM_FAILED"
#: A leg text starting with this is a failed call, never a parseable answer.
LEG_ERROR_PREFIX = "[ERROR]"
#: A kill query returns one row with this integer column (1 = falsified).
KILL_COLUMN = "killed"
#: ... and this integer column: the independent units (clusters) the population covers.
UNITS_COLUMN = "n_units"
#: The kill-query stop codes (a ``None`` code is a survivor). Only KILLED_BY_KILL_QUERY buries.
KQ_KILLED = "KILLED_BY_KILL_QUERY"
KQ_SHAPE = "KILL_QUERY_SHAPE"
KQ_NO_UNITS = "KILL_QUERY_NO_N_UNITS"
KQ_UNITS_NULL = "KILL_QUERY_N_UNITS_NULL"
KQ_UNITS_NOT_INT = "KILL_QUERY_N_UNITS_NOT_INT"
KQ_BELOW_FLOOR = "KILL_QUERY_BELOW_CLUSTER_FLOOR"
#: ... and this integer column: the rows (trades) the population covers, which the
#: catalog rule's TRAIN fills must reproduce exactly (the population gate).
ROWS_COLUMN = "n_rows"
#: The TRAIN check after the kill query (PLAN §20 #3 + tau's population gate): its stage
#: and stop codes. None of them buries the fingerprint: none falsifies the trade on data.
TRAIN_STAGE = "train_check"
#: The kill query's row carries no integer ``n_rows`` (or ``n_units``) to match.
POP_NO_COUNTS = "POPULATION_NO_COUNTS"
#: No TRAIN book can be built for this domain from the cycle's sandbox (nfl today), or the
#: sandbox does not carry the view's columns.
POP_UNAVAILABLE = "POPULATION_UNAVAILABLE"
#: The catalog rule's TRAIN fills are not the kill query's population (rows or clusters).
POP_MISMATCH = "POPULATION_MISMATCH"
#: The bound rule raised while running on TRAIN (a rule bug; SpecRefused without a code).
RULE_RUN_REFUSED = "RULE_RUN_REFUSED"
#: R_train is None (no TRAIN contract settles) or <= 0: no target is admissible.
R_TRAIN_NONE = "R_TRAIN_NONE"
R_TRAIN_NOT_POSITIVE = "R_TRAIN_NOT_POSITIVE"
#: ``target_effect_c`` > the cap ``min(5, 0.5 R_train)``: freeze would refuse it
#: (``hunt.train_problems``), so a DRY survivor must not carry it to the red team.
TARGET_ABOVE_CAP = "TARGET_ABOVE_CAP"
#: A decidable ``detectable_effect`` row whose ``n_for_target`` is below :func:`n_floor` at
#: that row's own ``alpha`` (a G1 spec sized n at alpha 0.1 while declaring alpha_1).
N_FOR_TARGET_UNDERPOWERED = "N_FOR_TARGET_UNDERPOWERED"
#: The power :func:`n_floor` sizes n for (one-sided). A FLOOR: freeze's simulated
#: power_check (rho, the rule's own TRAIN cluster sizes since #2672) is the binding test.
FLOOR_POWER = 0.80
#: The operator's decision date, or None: no deadline. None since dro 2026-10-23 18:19
#: ("we dont have a firm deadline"; the 2027-01-11 time box is retired), so
#: :func:`calendar_check` refuses nothing and :func:`reach_line` flags nothing; the reach
#: date stays in report.md as information. A date here re-arms both (read at call time).
TIMEBOX_DECISION_DATE: date | None = None
#: With :data:`TIMEBOX_DECISION_DATE` set: a spec whose SMALLEST declared decidable
#: ``n_for_target`` is reached, at its rule's TRAIN cluster rate counted from the run date,
#: after that date stops at the TRAIN check, unburied. Never raised while it is None.
CALENDAR_INFEASIBLE = "CALENDAR_INFEASIBLE"
#: A spec whose ``signal.rule_ref`` and ``signal.params`` equal the generator prompt's
#: format example (:func:`format_example`): refused at spec_validate, unburied.
EXAMPLE_COPY = "EXAMPLE_COPY"
RULING_LABELS = ("CONFIRMED", "REFUTED", "INCONCLUSIVE")
#: The single graveyard outcome this DRY cycle writes (no spec can PASS without alpha).
GRAVEYARD_OUTCOME = "NON_PASS"
SURVIVOR_STAGE = "dry_survivor"
#: The fields a freeze card needs that no packet holds: the operator records them
#: (``run_spec.py --open-window``); a survivors.jsonl row names them, never fills them.
FREEZE_OPERATOR_FIELDS = ("window_id", "holdout", "season_id")
#: The CLI's default graveyard root: earlier run dirs live under it (tau 2026-10-23).
DEFAULT_GRAVEYARD_ROOT = Path(__file__).resolve().parents[3] / "reports" / "hunt"
#: Fields dropped from a spec before the red team sees it (identity of the generator).
ANON_DROP = ("name", "rank", "provenance")
PANEL_DIR = Path(__file__).resolve().parents[3] / "tools" / "mcp-expert-panel"
PANEL_TIMEOUT_S = 1800.0  # > the panel's 1500 s per-leg cap
#: The provider key names ``tools/mcp-expert-panel/server.py`` reads (``_KEY_NAMES``; the
#: OpenAI leg is the codex CLI subscription and takes no key). Pinned by a test.
PANEL_KEY_NAMES = (
    "GEMINI_API_KEY", "GROK_API_KEY", "DEEPSEEK_API_KEY", "ZAI_API_KEY", "MOONSHOT_API_KEY",
    "MISTRAL_API_KEY",
)  # fmt: skip
#: The non-secret names the shim's child needs: uv and codex find their binaries, caches
#: and the codex login through these. Everything else in os.environ is dropped.
PANEL_ENV_BASE = (
    "PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "TERM", "LANG", "LC_ALL", "LC_CTYPE",
    "CODEX_HOME", "UV_CACHE_DIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
)  # fmt: skip
#: Shim exits after which nothing was spent (2 bad input, 3 selection refusal): retryable.
SHIM_REFUSED_BEFORE_SPEND = frozenset({2, 3})
#: The claude CLI timeout for one generator/adjudicator call (the client's default is 120 s).
GENERATOR_TIMEOUT_S = 900.0
CLI_TIMEOUT_ENV = "SIBYL_CLAUDE_CLI_TIMEOUT"
#: The run-dir lock file (held with flock for the whole cycle; not a manifested file).
LOCK_NAME = "run.lock"
DEFAULT_SANDBOX_TIMEOUT_S = 30.0
DEFAULT_SANDBOX_MAX_ROWS = 500
#: Objections taken from one leg; later ones are recorded with status ``OVER_LEG_CAP``.
MAX_OBJECTIONS_PER_LEG = 20
#: Distinct confirming queries run per cycle; later ones are ``OVER_QUERY_CAP``.
MAX_DISTINCT_QUERIES = 40

_JSON_FENCE_RE = re.compile(r"```json[ \t]*\n(.*?)\n?```", re.DOTALL)
_LEG_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


# ── errors ────────────────────────────────────────────────────────────────────


class CycleError(Exception):
    """The cycle refuses to go on. ``code`` names the rule."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class RunDirIntegrityError(CycleError):
    """A run-dir file does not match the manifest, or a resume would change it."""


class AdjudicationRefused(CycleError):
    """Adjudication will not start: the raw panel output on disk is not the recorded one."""


class PanelError(RuntimeError):
    """The panel shim failed (nonzero exit, bad JSON, missing legs)."""


class FixtureMiss(LookupError):
    """A Recorded backend has no fixture for this exact request."""


# ── requests ──────────────────────────────────────────────────────────────────


def _digest(obj: Mapping[str, Any]) -> str:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class LlmRequest:
    """One generator or adjudicator call: the full input, so its digest names the reply."""

    role: str  # "generator" | "adjudicator"
    model: str
    system: str
    prompt: str

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    def digest(self) -> str:
        return _digest(self.to_json())


@dataclass(frozen=True)
class ConsultRequest:
    """One ``panel_consult`` call. ``providers=""`` means all legs."""

    question: str
    context: str
    state_brief: str = ""
    providers: str = ""
    reasoning_effort: str = "high"

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    def digest(self) -> str:
        return _digest(self.to_json())


@dataclass(frozen=True)
class ConsultResult:
    """``legs``: label -> verbatim leg text (``[ERROR] ...`` kept as is). ``rendered``: the
    exact markdown ``panel_consult`` returns."""

    legs: Mapping[str, str]
    rendered: str
    meta: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RawConsult:
    """A red-team backend's reply BEFORE any parse: the shim's stdout verbatim, its exit
    code (``None``: timed out) and stderr. The cycle records this first."""

    returncode: int | None
    stdout: str
    stderr: str = ""


def parse_consult_stdout(stdout: str) -> ConsultResult:
    """The shim's stdout -> :class:`ConsultResult`; any shape problem is a
    :class:`PanelError`. Never called before the stdout is on disk (in the cycle)."""
    try:
        out = json.loads(stdout)
    except ValueError as exc:
        raise PanelError(f"panel shim printed non-JSON: {stdout[:200]!r}") from exc
    legs = out.get("legs") if isinstance(out, dict) else None
    rendered = out.get("rendered") if isinstance(out, dict) else None
    if (
        not isinstance(out, dict)
        or not isinstance(legs, dict)
        or not legs
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in legs.items())
        or not isinstance(rendered, str)
    ):
        raise PanelError("panel shim output has no legs/rendered")
    bad = [label for label in legs if not _LEG_LABEL_RE.match(label)]
    if bad:
        raise PanelError(f"leg labels not usable as file names: {bad}")
    meta = _utf8_safe_tree({k: v for k, v in out.items() if k not in ("legs", "rendered")})
    legs = {k: _utf8_safe(v) for k, v in legs.items()}
    return ConsultResult(legs=legs, rendered=_utf8_safe(rendered), meta=meta)


def _utf8_safe(text: str) -> str:
    """``text`` with every lone surrogate (the shim's ASCII JSON can carry ``\\ud800``)
    replaced by ``?``, so a derived leg file is writable as UTF-8. Deterministic: a resume
    re-derives the same text from the recorded stdout."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _utf8_safe_tree(value: Any) -> Any:
    """``value`` (parsed JSON) with :func:`_utf8_safe` applied to every string in it, dict
    keys included, at any depth: ``reply_meta.json`` is derived from it like the legs are
    (#2635: a surrogate-escaped ``codex`` path in ``status`` crash-looped that derive)."""
    if isinstance(value, str):
        return _utf8_safe(value)
    if isinstance(value, dict):
        return {_utf8_safe_tree(k): _utf8_safe_tree(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_utf8_safe_tree(v) for v in value]
    return value


def consult_result(raw: RawConsult) -> ConsultResult:
    """A raw reply as a result: a nonzero/missing exit code or a bad shape raises."""
    if raw.returncode != 0:
        raise PanelError(
            f"panel shim exited {raw.returncode}: {raw.stdout[:500]!r} stderr {raw.stderr[-500:]!r}"
        )
    return parse_consult_stdout(raw.stdout)


def _consult_stdout(result: ConsultResult) -> str:
    return json.dumps(
        {**dict(result.meta), "legs": dict(result.legs), "rendered": result.rendered},
        ensure_ascii=False,
    )


class HuntLLM(Protocol):
    def generate(self, req: LlmRequest) -> str: ...

    def adjudicate(self, req: LlmRequest) -> str: ...


class RedTeam(Protocol):
    def consult_raw(self, req: ConsultRequest) -> RawConsult: ...


# ── Fake backends ─────────────────────────────────────────────────────────────

Reply = str | Callable[[LlmRequest], str]


class FakeHuntLLM:
    """Canned replies (a string, or a function of the request); records every request."""

    def __init__(self, generate: Reply = '{"specs": []}', adjudicate: Reply = "") -> None:
        self._gen = generate
        self._adj = adjudicate
        self.calls: list[LlmRequest] = []

    @staticmethod
    def _answer(reply: Reply, req: LlmRequest) -> str:
        return reply(req) if callable(reply) else reply

    def generate(self, req: LlmRequest) -> str:
        self.calls.append(req)
        return self._answer(self._gen, req)

    def adjudicate(self, req: LlmRequest) -> str:
        self.calls.append(req)
        return self._answer(self._adj, req)


def render_fake_consult(question: str, legs: Mapping[str, str]) -> str:
    """The shape of ``panel_consult``'s markdown (no state block), for Fake runs."""
    sections = [
        f"## External Consultation\n**Question:** {question}\n**Providers:** {', '.join(legs)}"
    ]
    sections += [f"**{name}:**\n{text}" for name, text in legs.items()]
    return "\n\n---\n\n".join(sections)


class FakeRedTeam:
    """Canned legs (a mapping, or a function of the request); records every request."""

    def __init__(
        self, legs: Mapping[str, str] | Callable[[ConsultRequest], Mapping[str, str]]
    ) -> None:
        self._legs = legs
        self.calls: list[ConsultRequest] = []

    def consult_raw(self, req: ConsultRequest) -> RawConsult:
        self.calls.append(req)
        legs = dict(self._legs(req) if callable(self._legs) else self._legs)
        result = ConsultResult(
            legs=legs, rendered=render_fake_consult(req.question, legs), meta={"backend": "fake"}
        )
        return RawConsult(returncode=0, stdout=_consult_stdout(result))

    def consult(self, req: ConsultRequest) -> ConsultResult:
        return consult_result(self.consult_raw(req))


# ── Recorded backends ─────────────────────────────────────────────────────────


def _fixture_path(fixtures: Path, kind: str, digest: str) -> Path:
    return Path(fixtures) / kind / f"{digest}.json"


def _write_exclusive(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8") as fh:
        fh.write(text)


def save_llm_fixture(fixtures: Path, req: LlmRequest, text: str) -> Path:
    """Write one reply fixture (write-once) under ``<fixtures>/<role>/<digest>.json``."""
    path = _fixture_path(fixtures, req.role, req.digest())
    body = {"digest": req.digest(), "request": req.to_json(), "text": text}
    _write_exclusive(path, canonical_json(body))
    return path


def save_consult_fixture(fixtures: Path, req: ConsultRequest, result: ConsultResult) -> Path:
    """Write one panel fixture (write-once) under ``<fixtures>/consult/<digest>.json``."""
    path = _fixture_path(fixtures, "consult", req.digest())
    body = {
        "digest": req.digest(),
        "request": req.to_json(),
        "legs": dict(result.legs),
        "rendered": result.rendered,
        "meta": dict(result.meta),
    }
    _write_exclusive(path, canonical_json(body))
    return path


def _load_fixture(
    fixtures: Path, kind: str, digest: str, request: Mapping[str, Any]
) -> dict[str, Any]:
    path = _fixture_path(fixtures, kind, digest)
    if not path.is_file():
        raise FixtureMiss(f"no {kind} fixture for request digest {digest}")
    body = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(body, dict) or body.get("digest") != digest:
        raise FixtureMiss(f"{path} does not hold the request it is named for")
    if body.get("request") != dict(request):
        raise FixtureMiss(f"{path} does not hold the request it is named for")
    return body


class RecordedHuntLLM:
    """Replays saved replies by request digest; any change to a request is a miss."""

    def __init__(self, fixtures: Path) -> None:
        self.fixtures = Path(fixtures)

    def _reply(self, kind: str, req: LlmRequest) -> str:
        body = _load_fixture(self.fixtures, kind, req.digest(), req.to_json())
        return str(body["text"])

    def generate(self, req: LlmRequest) -> str:
        return self._reply("generator", req)

    def adjudicate(self, req: LlmRequest) -> str:
        return self._reply("adjudicator", req)


class RecordedRedTeam:
    """Replays a saved panel call by request digest."""

    def __init__(self, fixtures: Path) -> None:
        self.fixtures = Path(fixtures)

    def consult_raw(self, req: ConsultRequest) -> RawConsult:
        body = _load_fixture(self.fixtures, "consult", req.digest(), req.to_json())
        meta = dict(body.get("meta") or {})
        meta["backend"] = f"recorded:{req.digest()[:12]}"
        result = ConsultResult(legs=dict(body["legs"]), rendered=str(body["rendered"]), meta=meta)
        return RawConsult(returncode=0, stdout=_consult_stdout(result))

    def consult(self, req: ConsultRequest) -> ConsultResult:
        return consult_result(self.consult_raw(req))


# ── Live backends ─────────────────────────────────────────────────────────────


class LiveHuntLLM:
    """A bare ``claude --print`` per call (``ClaudeCliClient(bare=True, strict_budget=True)``)
    from a fresh empty temp dir, so no CLAUDE.md, memory, tools or MCP servers reach it.
    Errors (auth, truncation, timeout) propagate: there is no fallback model.

    Timeout: ``ClaudeCliClient`` reads only ``SIBYL_CLAUDE_CLI_TIMEOUT`` (default 120 s,
    too short for a generator reply), so each call sets it to ``timeout_s``
    (:data:`GENERATOR_TIMEOUT_S`) and restores the previous value (or its absence) in
    ``finally``. The override is process-global for the call's duration: do not run two
    LiveHuntLLM calls on threads of one process.

    Never run live in PR3 (cliauth #2620 is on main; cycle 1 is the first live call)."""

    def __init__(
        self,
        *,
        client_factory: Callable[..., Any] | None = None,
        max_tokens: int = 32000,
        timeout_s: float = GENERATOR_TIMEOUT_S,
    ) -> None:
        if client_factory is None:
            from sibyl.claude_cli import ClaudeCliClient  # lazy: importing this module is free

            client_factory = ClaudeCliClient
        self._factory = client_factory
        self.max_tokens = max_tokens
        self.timeout_s = timeout_s

    def _call(self, req: LlmRequest) -> str:
        cwd = tempfile.mkdtemp(prefix="hunt-llm-")
        prior = os.environ.get(CLI_TIMEOUT_ENV)
        os.environ[CLI_TIMEOUT_ENV] = f"{self.timeout_s:g}"
        try:
            client = self._factory(bare=True, strict_budget=True, cwd=cwd)
            resp = client.messages.create(
                model=req.model,
                max_tokens=self.max_tokens,
                messages=[{"role": "user", "content": req.prompt}],
                system=req.system,
            )
            return "".join(str(block.text) for block in resp.content)
        finally:
            if prior is None:
                os.environ.pop(CLI_TIMEOUT_ENV, None)
            else:
                os.environ[CLI_TIMEOUT_ENV] = prior
            shutil.rmtree(cwd, ignore_errors=True)

    def generate(self, req: LlmRequest) -> str:
        return self._call(req)

    def adjudicate(self, req: LlmRequest) -> str:
        return self._call(req)


def panel_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The shim child's env: an ALLOWLIST (:data:`PANEL_ENV_BASE` + :data:`PANEL_KEY_NAMES`)
    of ``environ`` (default ``os.environ``). ``ANTHROPIC_API_KEY`` (no Claude leg),
    ``OPENAI_API_KEY`` (the OpenAI leg is the codex subscription) and every trading or
    infra secret (``KALSHI_*``, ``ALPACA_*``, ``SLACK_*``, ``DB_*``, ...) are absent.
    ``HOME`` / ``CODEX_HOME`` stay (the codex leg's auth lives there). The six paid keys
    must be in ``environ``: ``server.py`` also reads the first ``.env`` above its own file,
    but a worktree has none, so this env is the only source there."""
    src = os.environ if environ is None else environ
    return {k: src[k] for k in (*PANEL_ENV_BASE, *PANEL_KEY_NAMES) if k in src}


def _as_text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data


def _kill_group(proc: subprocess.Popen[str]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def run_in_new_session(
    argv: Sequence[str],
    *,
    input: str | None = None,  # noqa: A002 (subprocess.run's name)
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    encoding: str = "utf-8",
    errors: str = "replace",
    **_ignored: Any,
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` for the panel shim, in a NEW SESSION (its own process group):
    on a timeout (or any exception, e.g. Ctrl-C) the WHOLE group is SIGKILLed, so the
    panel python that ``uv run`` starts as a grandchild never keeps running (and paying)
    after the cycle gave up. Raises :class:`subprocess.TimeoutExpired` carrying what was
    read, like ``subprocess.run``. Output is decoded with ``errors`` (default replace)."""
    with subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding=encoding,
        errors=errors,
        env=None if env is None else dict(env),
        start_new_session=True,
    ) as proc:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_group(proc)
            out, err = proc.communicate()
            raise subprocess.TimeoutExpired(exc.cmd, exc.timeout, output=out, stderr=err) from exc
        except BaseException:
            _kill_group(proc)
            raise
    return subprocess.CompletedProcess(list(argv), proc.returncode, out, err)


class LivePanelRedTeam:
    """``panel_consult`` through ``tools/mcp-expert-panel/panel_cli.py``, run under the
    tool's own uv project (``server.py`` is never imported into this venv). The child's env
    is :func:`panel_env` (an allowlist); no ``claude`` binary runs in it. The default
    runner is :func:`run_in_new_session` (a timeout kills the shim's whole process group).
    The shim's stdout and stderr are decoded as UTF-8 with ``errors="replace"``, so an
    undecodable byte can never raise between the paid call and the cycle's record of it.
    :meth:`consult_raw` returns the shim's stdout UNPARSED so the cycle can record it
    first."""

    def __init__(
        self,
        *,
        panel_dir: Path | None = None,
        timeout_s: float = PANEL_TIMEOUT_S,
        runner: Callable[..., subprocess.CompletedProcess[Any]] = run_in_new_session,
        require_all: bool = True,
    ) -> None:
        self.panel_dir = Path(panel_dir) if panel_dir is not None else PANEL_DIR
        self.timeout_s = timeout_s
        self._runner = runner
        self.require_all = require_all

    def consult_raw(self, req: ConsultRequest) -> RawConsult:
        argv = ["uv", "run", "--directory", str(self.panel_dir), "python", "panel_cli.py"]
        payload = {**req.to_json(), "require_all": self.require_all}
        try:
            proc = self._runner(
                argv,
                input=json.dumps(payload),
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_s,
                check=False,
                env=panel_env(),
            )
        except subprocess.TimeoutExpired as exc:
            return RawConsult(
                returncode=None,
                stdout=_as_text(exc.stdout),
                stderr=_as_text(exc.stderr) + f"\n[timed out after {self.timeout_s}s]",
            )
        return RawConsult(
            returncode=proc.returncode, stdout=_as_text(proc.stdout), stderr=_as_text(proc.stderr)
        )

    def consult(self, req: ConsultRequest) -> ConsultResult:
        return consult_result(self.consult_raw(req))


# ── the run directory ─────────────────────────────────────────────────────────


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RunDir:
    """Write-once files with an append-only sha256 manifest (``manifest.jsonl``)."""

    MANIFEST = "manifest.jsonl"

    def __init__(
        self,
        root: Path,
        *,
        meta: Mapping[str, Any] | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._meta = dict(meta or {})
        # resolved per instance, so a test can pin the module clock for a whole cycle
        self._clock = clock or _utc_stamp

    def _path(self, rel: str) -> Path:
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts or not p.parts or rel in (self.MANIFEST, LOCK_NAME):
            raise ValueError(f"run-dir path {rel!r} must be relative and inside the run dir")
        return self.root / p

    def manifest(self) -> list[dict[str, Any]]:
        path = self.root / self.MANIFEST
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if not isinstance(row, dict):
                raise RunDirIntegrityError("BAD_MANIFEST_ROW", line[:80])
            rows.append(row)
        return rows

    def recorded_sha(self, rel: str) -> str | None:
        rows = [r for r in self.manifest() if r.get("path") == rel]
        if len(rows) > 1:
            raise RunDirIntegrityError("DUPLICATE_MANIFEST_ROW", rel)
        return str(rows[0]["sha256"]) if rows else None

    def exists(self, rel: str) -> bool:
        return self._path(rel).exists()

    def write(self, stage: str, rel: str, text: str) -> str:
        """Create ``rel`` exclusively, fsync it, make it read-only, then manifest it."""
        path = self._path(rel)
        data = text.encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(path, 0o444)
        sha = _sha_bytes(data)
        row = {
            "seq": len(self.manifest()) + 1,
            "stage": stage,
            "path": rel,
            "sha256": sha,
            "bytes": len(data),
            "written_at_utc": self._clock(),
            **self._meta,
        }
        with open(self.root / self.MANIFEST, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return sha

    def disk_sha(self, rel: str) -> str:
        return _sha_bytes(self._path(rel).read_bytes())

    def read(self, rel: str) -> str:
        """The file's text, after checking it against its manifest sha."""
        want = self.recorded_sha(rel)
        if want is None:
            raise RunDirIntegrityError("UNMANIFESTED", rel)
        data = self._path(rel).read_bytes()
        if _sha_bytes(data) != want:
            raise RunDirIntegrityError("SHA_MISMATCH", rel)
        return data.decode("utf-8")

    def ensure(self, stage: str, rel: str, text: str) -> str:
        """Write ``text`` once; on a resume the file must already hold exactly ``text``."""
        if self.exists(rel):
            if self.read(rel) != text:
                raise RunDirIntegrityError("RESUME_MISMATCH", rel)
            return _sha_bytes(text.encode("utf-8"))
        return self.write(stage, rel, text)


@contextlib.contextmanager
def run_dir_lock(root: Path) -> Iterator[None]:
    """Hold an exclusive ``flock`` on ``<root>/run.lock`` (non-blocking): a second holder
    gets :class:`CycleError` ``RUN_DIR_LOCKED``. Closing the fd releases it, so a crashed
    cycle never leaves a stale lock."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            holder = os.pread(fd, 64, 0).decode("utf-8", errors="replace").strip()
            raise CycleError(
                "RUN_DIR_LOCKED", f"{root} is held by another cycle (pid {holder or '?'})"
            ) from exc
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{os.getpid()}\n".encode(), 0)
        yield
    finally:
        os.close(fd)


# ── pure helpers ──────────────────────────────────────────────────────────────


def _cell(v: Any) -> str:
    return "NULL" if v is None else str(v).replace("\r", "\\r").replace("\n", "\\n")


def render_result(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """A sandbox result as quotable text: a header line, one line per row, a count."""
    lines = [" | ".join(columns)]
    lines += [" | ".join(_cell(v) for v in row) for row in rows]
    lines.append(f"({len(rows)} rows)")
    return "\n".join(lines) + "\n"


class KillDecision(NamedTuple):
    """``killed``: True = falsified on TRAIN, False = survives, None = not decided (the
    ``code`` says why). ``code`` is None only for a survivor."""

    killed: bool | None
    detail: str
    code: str | None


def kill_decision(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> KillDecision:
    """One row with an integer ``killed`` in {0, 1} and an integer ``n_units`` at or above
    the cluster floor; ``killed`` decides only then. Every other result stops the spec."""
    if len(rows) != 1:
        return KillDecision(None, f"{len(rows)} rows; a kill query returns exactly one", KQ_SHAPE)
    cols = list(columns)
    if KILL_COLUMN not in cols:
        return KillDecision(None, f"no {KILL_COLUMN!r} column in {cols}", KQ_SHAPE)
    value = rows[0][cols.index(KILL_COLUMN)]
    if type(value) is not int or value not in (0, 1):
        return KillDecision(None, f"{KILL_COLUMN}={value!r} is not the integer 0 or 1", KQ_SHAPE)
    if UNITS_COLUMN not in cols:
        return KillDecision(None, f"no {UNITS_COLUMN!r} column in {cols}", KQ_NO_UNITS)
    units = rows[0][cols.index(UNITS_COLUMN)]
    if units is None:
        return KillDecision(None, f"{UNITS_COLUMN}=NULL", KQ_UNITS_NULL)
    if type(units) is not int:
        return KillDecision(None, f"{UNITS_COLUMN}={units!r} is not an integer", KQ_UNITS_NOT_INT)
    if units < hs.CLUSTER_FLOOR_N:
        return KillDecision(
            None, f"{UNITS_COLUMN}={units} < {hs.CLUSTER_FLOOR_N} (cluster floor)", KQ_BELOW_FLOOR
        )
    detail = f"{KILL_COLUMN}={value}, {UNITS_COLUMN}={units}"
    return KillDecision(bool(value), detail, KQ_KILLED if value else None)


# ── the TRAIN check: population gate, then R_train and the cap ────────────────


class TrainCheck(NamedTuple):
    """One kill-query survivor's TRAIN check. ``code`` None = the catalog rule's TRAIN fills
    are EXACTLY the kill query's population, R_train > 0 and the target is within the cap;
    ``r_train`` / ``cap_c`` are set only then or on :data:`TARGET_ABOVE_CAP` (never on a
    mismatch)."""

    code: str | None
    detail: str
    kill_rows: Any
    kill_units: Any
    rule_rows: int | None = None
    rule_clusters: int | None = None
    r_train: float | None = None
    cap_c: float | None = None
    #: Calendar days (inclusive) spanned by the matched fills' decision days; set only on
    #: a matched population. Feeds the report-only cluster rate, never a gate.
    train_days: int | None = None


def _rule_fills(spec: Mapping[str, Any], rule: hunt.Rule, book: hunt.Book) -> list[hunt.Fill]:
    """The spec's own rule once over TRAIN, as freeze and train_estimate run it."""
    # private by design until #2664; same function freeze/train_estimate use
    return hunt._train_fills(spec, rule, book)


def train_check(
    domain: str,
    spec: Mapping[str, Any],
    sandbox_path: Path,
    columns: Sequence[str],
    row: Sequence[Any],
) -> TrainCheck:
    """The population gate, then R_train and the cap, for one spec whose kill query
    survived (``columns`` / ``row``: its one result row). DRY: no alpha, read-only.

    1. The kill query's row must carry integer :data:`ROWS_COLUMN` and
       :data:`UNITS_COLUMN` (:data:`POP_NO_COUNTS`).
    2. Only weather has a TRAIN book from the cycle's sandbox
       (:func:`hunt_weather.train_book`); any other domain is :data:`POP_UNAVAILABLE`.
    3. The spec's catalog rule (:func:`hunt_rules.rule_for`; a binding refusal keeps its
       ``RULE_REF`` code) runs once over TRAIN (:func:`_rule_fills`; a rule bug is
       :data:`RULE_RUN_REFUSED`). Its fills must equal the kill query's population
       EXACTLY: ``len(fills) == n_rows`` AND distinct ``Fill.cluster`` values ==
       ``n_units``. Otherwise :data:`POP_MISMATCH`, and R_train is never computed: the
       kill query and the rule would describe different trades.
    4. Only on a matched population: R_train = :func:`hunt.train_estimate` (net cents per
       settled contract). None is :data:`R_TRAIN_NONE`, <= 0 (or not finite) is
       :data:`R_TRAIN_NOT_POSITIVE`; never a default. The cap is
       ``min(hunt_spec.TARGET_CAP_C, 0.5 * R_train)``.
    5. ``target_effect_c`` above the cap is :data:`TARGET_ABOVE_CAP`, compared exactly as
       freeze compares it (:func:`hunt.train_problems`: ``float(target) > cap`` refuses, so
       a target equal to the cap passes). ``target_effect_c`` is V5-checked upstream."""
    cols = list(columns)
    kill_rows = row[cols.index(ROWS_COLUMN)] if ROWS_COLUMN in cols else None
    kill_units = row[cols.index(UNITS_COLUMN)] if UNITS_COLUMN in cols else None

    def stop(code: str, detail: str, **counts: Any) -> TrainCheck:
        return TrainCheck(code, detail, kill_rows, kill_units, **counts)

    for name, value in ((ROWS_COLUMN, kill_rows), (UNITS_COLUMN, kill_units)):
        if name not in cols:
            return stop(POP_NO_COUNTS, f"no {name!r} column in {cols}")
        if type(value) is not int:
            return stop(POP_NO_COUNTS, f"{name}={value!r} is not an integer")
    if domain != "weather":
        return stop(
            POP_UNAVAILABLE,
            f"no {domain} TRAIN book is built from the cycle's sandbox: the population "
            "cannot be checked, so R_train is not computed",
        )
    try:
        rule = hunt_rules.rule_for(spec)
    except hunt.SpecRefused as exc:
        return stop(hs.problem_code(str(exc)), str(exc))
    try:
        book, outcomes = hunt_weather.train_book(spec, sandbox_path)
    except (hunt.SpecRefused, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        return stop(POP_UNAVAILABLE, f"weather TRAIN book: {type(exc).__name__}: {exc}")
    try:
        fills = _rule_fills(spec, rule, book)
    except hunt.SpecRefused as exc:
        return stop(RULE_RUN_REFUSED, str(exc))
    rows, clusters = len(fills), len({f.cluster for f in fills})
    counts: dict[str, Any] = {"rule_rows": rows, "rule_clusters": clusters}
    if rows != kill_rows or clusters != kill_units:
        return stop(
            POP_MISMATCH,
            f"rule fills {rows} rows / {clusters} clusters; kill query {ROWS_COLUMN}="
            f"{kill_rows} / {UNITS_COLUMN}={kill_units}",
            **counts,
        )
    counts["train_days"] = _decision_span_days(book, fills)
    try:
        r_train = hunt.train_estimate(spec, rule, book, outcomes)
    except hunt.SpecRefused as exc:
        return stop(RULE_RUN_REFUSED, str(exc), **counts)
    if r_train is None:
        return stop(R_TRAIN_NONE, "R_train is None: no TRAIN contract settles", **counts)
    if not (math.isfinite(r_train) and r_train > 0):
        return stop(R_TRAIN_NOT_POSITIVE, f"R_train={r_train!r} <= 0: no target", **counts)
    cap = min(hs.TARGET_CAP_C, 0.5 * r_train)
    target = float(spec["target_effect_c"])
    detail = f"matched {rows} rows / {clusters} clusters; R_train={r_train:.4f}c; cap={cap:.4f}c"
    code = None
    if target > cap:  # freeze's own comparison (hunt.train_problems)
        code = TARGET_ABOVE_CAP
        detail = f"target_effect_c={target!r} > cap={cap:.4f}c; {detail}"
    return TrainCheck(code, detail, kill_rows, kill_units, r_train=r_train, cap_c=cap, **counts)


def _decision_span_days(book: hunt.Book, fills: Sequence[hunt.Fill]) -> int | None:
    """Calendar days spanned by ``fills``' decisions, first and last hunt day inclusive
    (a Fill carries its ``decision_id``; the Book carries that decision's ``decision_ts``)."""
    ts = {d.decision_id: d.decision_ts for d in book.decisions}
    return _span_days(ts[f.decision_id] for f in fills)


def _span_days(instants: Iterable[datetime]) -> int | None:
    """Calendar days from the first to the last hunt day of ``instants``, inclusive: the
    TRAIN-days denominator of every clusters-per-day rate (None for no instant)."""
    days = sorted({date.fromisoformat(hunt.hunt_day(t)) for t in instants})
    return (days[-1] - days[0]).days + 1 if days else None


# ── the n_for_target power floor (independent of the population gate) ─────────


def n_floor(sd_c: float, target_c: float, alpha: float) -> int:
    """The smallest n a one-sided z-test at level ``alpha`` needs for power
    :data:`FLOOR_POWER` against ``target_c`` when the per-cluster sd is ``sd_c``:
    ``ceil(((z(1 - alpha) + z(0.80)) * sd_c / target_c) ** 2)`` (z the standard normal
    quantile; the ``1e-9`` only absorbs float noise at an exact integer). A FLOOR, never
    the binding test: freeze's simulated power_check models rho and draws each cluster's
    trade count from the rule's own TRAIN cluster sizes (#2672), never trades_per_cluster."""
    z = statistics.NormalDist().inv_cdf
    return math.ceil(((z(1 - alpha) + z(FLOOR_POWER)) * sd_c / target_c) ** 2 - 1e-9)


class PowerFloor(NamedTuple):
    """Every decidable ``detectable_effect`` row against :func:`n_floor` at its own alpha.
    ``code`` None = no row is below its floor."""

    code: str | None
    detail: str
    rows: list[dict[str, Any]]


def power_floor_check(spec: Mapping[str, Any]) -> PowerFloor:
    """Refuse :data:`N_FOR_TARGET_UNDERPOWERED` when ANY row with ``decidable: true`` has
    ``n_for_target < n_floor(sd_c, target_effect_c, alpha)`` (that row's sd_c and alpha;
    no slack). A spec-only check: it needs no TRAIN book, so it runs for every domain,
    whatever the population gate says. Rows with ``decidable`` not True are not checked.
    V5/V6 have type-checked every field upstream."""
    target = float(spec["target_effect_c"])
    rows: list[dict[str, Any]] = []
    for k, row in enumerate(spec["detectable_effect"], start=1):
        if row.get("decidable") is not True:
            continue
        floor = n_floor(float(row["sd_c"]), target, float(row["alpha"]))
        n = row["n_for_target"]
        rows.append(
            {"row": k, "alpha": row["alpha"], "sd_c": row["sd_c"], "n_for_target": n,
             "floor_n": floor, "refused": n < floor}
        )  # fmt: skip
    bad = [r for r in rows if r["refused"]]
    if not bad:
        return PowerFloor(None, f"{len(rows)} decidable rows at or above their n floor", rows)
    detail = "; ".join(
        f"row {r['row']}: n_for_target={r['n_for_target']} < floor_n={r['floor_n']} "
        f"(one-sided, power {FLOOR_POWER:.2f}, alpha={r['alpha']!r}, sd_c={r['sd_c']!r}, "
        f"target_effect_c={target!r})"
        for r in bad
    )
    return PowerFloor(N_FOR_TARGET_UNDERPOWERED, detail, rows)


def reach_line(
    floor_rows: Sequence[Mapping[str, Any]],
    clusters: int | None,
    train_days: int | None,
    run_date: date,
) -> str:
    """report.md's REPORT-ONLY reach line (gates nothing): the largest declared
    ``n_for_target`` across decidable rows, that row's floor_n, and the date that n is
    reached at the TRAIN cluster rate ``clusters / train_days``, counted from the cycle's
    ``run_date`` (forward clusters accrue only after freeze, so never from train_end):
    ``run_date + ceil(n / rate)`` days. With :data:`TIMEBOX_DECISION_DATE` set, a date
    after it says so literally (None: never flagged)."""
    if not floor_rows:
        return "power floor (report only): no decidable row"
    top = max(floor_rows, key=lambda r: r["n_for_target"])  # first row on a tie
    n = int(top["n_for_target"])
    head = (
        f"power floor (report only, gates nothing): row {top['row']} declares the largest "
        f"n_for_target={n} of {len(floor_rows)} decidable rows; its floor_n={top['floor_n']}"
    )
    if not clusters or not train_days:
        return f"{head}; rate unavailable (no matched TRAIN population); run_date={run_date}"
    days, reached = reach_date(n, clusters, train_days, run_date)
    line = (
        f"{head}; rate={clusters} clusters / {train_days} days = "
        f"{clusters / train_days:.3f}/day; run_date={run_date}; n reached {reached} "
        f"(run_date + {days} days)"
    )
    deadline = TIMEBOX_DECISION_DATE
    if deadline is not None and reached > deadline:
        line += f"; date > {deadline.isoformat()}"
    return line


def reach_date(n: int, clusters: int, train_days: int, run_date: date) -> tuple[int, date]:
    """The one date arithmetic :func:`reach_line` and :func:`calendar_check` share: ``n``
    clusters at the TRAIN rate ``clusters / train_days`` per day, counted from ``run_date``,
    are reached ``ceil(n / rate)`` days later (exact integer ceil). Returns (days, date)."""
    days = -(-n * train_days // clusters)  # ceil(n / (clusters / train_days)), exact
    return days, run_date + timedelta(days=days)


def cluster_rate(quotes: Iterable[Mapping[str, Any]], partition: str) -> dict[str, Any]:
    """The weather data card's ``cluster_rate``: the packet's clusters per day at the rate
    of EVERY wx_quotes row, with no horizon. Each quote is one decision
    (:func:`hunt_weather.build_view`), so the rate is the packet's distinct ``cluster_key``
    over the calendar days its decisions span (:func:`_span_days`, the denominator
    :func:`reach_line` uses for a rule's own rate)."""
    quotes = list(quotes)
    clusters = len({str(q[hs.WEATHER_CLUSTER]) for q in quotes})
    train_days = _span_days(
        datetime.fromisoformat(str(q["quote_observed_at"]).replace("Z", "+00:00")) for q in quotes
    )
    if not clusters or train_days is None:
        raise CycleError("CLUSTER_RATE", "no wx_quotes row: no clusters-per-day rate")
    return {
        "partition": partition,
        "clusters": clusters,
        "train_days": train_days,
        "clusters_per_day": round(clusters / train_days, 4),
        "note": (
            "UPPER BOUND, not a spec's own rate: a rule trades a subset of these clusters, "
            "so its clusters per day is at most this whenever its TRAIN decisions span all "
            "train_days (a rule matching fewer days can run faster over them). "
            "n_for_target sets how long the forward test runs, not whether it may run."
        ),
    }


class CalendarCheck(NamedTuple):
    """The TRAIN-stage calendar gate. ``checked`` False = no deadline
    (:data:`TIMEBOX_DECISION_DATE` None) or no rate (no matched TRAIN population): never a
    refusal, said in report.md. ``reach`` / ``deadline`` are ISO dates (checks.json is
    JSON); ``deadline`` None = no deadline."""

    code: str | None
    detail: str
    checked: bool
    row: int | None = None
    n_for_target: int | None = None
    clusters: int | None = None
    train_days: int | None = None
    days: int | None = None
    reach: str | None = None
    deadline: str | None = None


def calendar_check(
    floor_rows: Sequence[Mapping[str, Any]],
    clusters: int | None,
    train_days: int | None,
    run_date: date,
) -> CalendarCheck:
    """Refuse :data:`CALENDAR_INFEASIBLE` when the SMALLEST declared ``n_for_target``
    among decidable rows (``floor_rows``, :func:`power_floor_check`'s rows; one reachable
    decidable row is enough) is reached after :data:`TIMEBOX_DECISION_DATE` at the matched
    TRAIN cluster rate ``clusters / train_days`` from ``run_date`` (:func:`reach_date`, the
    arithmetic :func:`reach_line` uses with the LARGEST n). Reached ON the date passes. No
    rate (no matched population, e.g. :data:`POP_UNAVAILABLE`): unchecked, never refused.
    No deadline (:data:`TIMEBOX_DECISION_DATE` None, the default since 2026-10-23):
    unchecked, never refused; the reach date is still computed, as information."""
    deadline = TIMEBOX_DECISION_DATE
    iso = None if deadline is None else deadline.isoformat()
    if not floor_rows:
        return CalendarCheck(None, "calendar unchecked: no decidable row", False, deadline=iso)
    low = min(floor_rows, key=lambda r: r["n_for_target"])  # first row on a tie
    n = int(low["n_for_target"])
    if not clusters or not train_days:
        return CalendarCheck(
            None,
            "calendar unchecked: rate unavailable (no matched TRAIN population)",
            False,
            row=low["row"],
            n_for_target=n,
            deadline=iso,
        )
    days, reached = reach_date(n, clusters, train_days, run_date)
    detail = (
        f"row {low['row']} declares the smallest n_for_target={n} of {len(floor_rows)} "
        f"decidable rows; rate={clusters} clusters / {train_days} days = "
        f"{clusters / train_days:.3f}/day; run_date={run_date}; n reached {reached} "
        f"(run_date + {days} days)"
    )
    found = {
        "row": low["row"], "n_for_target": n, "clusters": clusters,
        "train_days": train_days, "days": days, "reach": reached.isoformat(), "deadline": iso,
    }  # fmt: skip
    if deadline is None:
        return CalendarCheck(None, f"calendar gate retired (no deadline): {detail}", False, **found)
    detail += f"; deadline {iso}"
    if reached > deadline:
        return CalendarCheck(CALENDAR_INFEASIBLE, f"{detail}: after it", True, **found)
    return CalendarCheck(None, f"{detail}: on or before it", True, **found)


def format_example(prompt: str | None = None) -> dict[str, Any]:
    """The generator prompt's worked FORMAT example (not a thesis), parsed at runtime from
    the prompt's one ```json fence (``prompt``: the system text the generator was sent;
    default the committed generator prompt). One reader for the cycle's
    :data:`EXAMPLE_COPY` refusal and the tests, so code and prompt cannot drift."""
    text = hs.load_prompt("generator") if prompt is None else prompt
    (spec,) = hs.parse_generator_output(text)
    return spec


def example_copy_problem(spec: Mapping[str, Any], example: Mapping[str, Any]) -> str | None:
    """``EXAMPLE_COPY:<detail>`` when ``spec``'s ``signal.rule_ref`` AND ``signal.params``
    equal the format ``example``'s (one changed param is not a copy); else None."""
    sig, ex = spec.get("signal"), example["signal"]
    if not isinstance(sig, Mapping):
        return None
    if sig.get("rule_ref") != ex["rule_ref"] or sig.get("params") != ex["params"]:
        return None
    return (
        f"{EXAMPLE_COPY}:signal.rule_ref {ex['rule_ref']!r} with signal.params "
        f"{json.dumps(ex['params'], sort_keys=True)} is the generator prompt's format "
        "example, not a thesis"
    )


def _one_json_fence(text: str) -> Any:
    fences = _JSON_FENCE_RE.findall(text)
    if len(fences) != 1:
        return None
    try:
        return json.loads(fences[0])
    except ValueError:
        return None


def parse_objections(leg_text: str) -> list[Any] | None:
    """The ``objections`` list from a leg's one ```json fence, or None (unparseable). A
    leg that starts with ``[ERROR]`` is a failed call: never parseable, whatever follows."""
    if leg_text.lstrip().startswith(LEG_ERROR_PREFIX):
        return None
    data = _one_json_fence(leg_text)
    if not isinstance(data, dict) or not isinstance(data.get("objections"), list):
        return None
    return list(data["objections"])


_ROW_COUNT_RE = re.compile(r"\(\d+ rows\)")


def _quotable(result_text: str) -> set[str]:
    """The DATA rows of a :func:`render_result` text: not the header (it names columns),
    not the ``(N rows)`` footer. Anything else (a ``REFUSED ...`` line) has none. Lines
    are split on ``\\n`` ONLY (what :func:`render_result` joins with): ``str.splitlines``
    also breaks on U+2028, ``\\x0b``, ``\\x1c`` ... inside a cell, which would turn a
    fragment of one cell into a quotable "row"."""
    lines = result_text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) < 2 or not _ROW_COUNT_RE.fullmatch(lines[-1]):
        return set()
    return {line for line in lines[1:-1] if line.strip()}


def _ruling(label: str, claimed: Any, quote: Any, downgraded: str | None, why: str) -> dict:
    return {
        "label": label,
        "claimed": claimed,
        "quoted_result_line": quote,
        "downgraded": downgraded,
        "why": why,
    }


def check_rulings(reply_text: str, results: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    """One ruling per objection id in ``results``: the adjudicator's label when it quotes a
    line of that objection's result verbatim (INCONCLUSIVE needs no quote), else
    INCONCLUSIVE with the reason in ``downgraded``."""
    data = _one_json_fence(reply_text)
    raw = data.get("rulings") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return {
            oid: _ruling("INCONCLUSIVE", None, None, "UNPARSEABLE_REPLY", "")
            for oid in sorted(results)
        }
    out: dict[str, dict[str, Any]] = {}
    for oid in sorted(results):
        mine = [r for r in raw if isinstance(r, dict) and r.get("objection_id") == oid]
        if not mine:
            out[oid] = _ruling("INCONCLUSIVE", None, None, "NO_RULING", "")
            continue
        if len(mine) > 1:
            out[oid] = _ruling("INCONCLUSIVE", None, None, "DUPLICATE_RULING", "")
            continue
        r = mine[0]
        label, quote, why = r.get("label"), r.get("quoted_result_line"), str(r.get("why") or "")
        if label not in RULING_LABELS:
            out[oid] = _ruling("INCONCLUSIVE", label, quote, "BAD_LABEL", why)
        elif label != "INCONCLUSIVE" and (
            not isinstance(quote, str) or quote not in _quotable(results[oid])
        ):
            out[oid] = _ruling("INCONCLUSIVE", label, quote, "QUOTE_NOT_IN_RESULT", why)
        else:
            out[oid] = _ruling(str(label), label, quote, None, why)
    return out


def summary_line(confirmed: int, refuted: int, other: int, n: int) -> str:
    return f"{confirmed} confirmed, {refuted} refuted, {other} other of {n}"


def _canon(obj: Any) -> str:
    return canonical_json(obj)


def _sha_text(text: str) -> str:
    return _sha_bytes(text.encode("utf-8"))


def _counts(items: Iterable[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for x in items:
        out[x] = out.get(x, 0) + 1
    return dict(sorted(out.items()))


# ── the cycle ─────────────────────────────────────────────────────────────────


@dataclass
class CycleResult:
    run_dir: Path
    report_path: Path
    graveyard_path: Path
    summary: dict[str, Any]
    survivors_path: Path | None = None


@dataclass
class _Spec:
    sid: str  # G1.. in generator order
    spec: dict[str, Any]
    problems: list[str] = field(default_factory=list)
    stage: str = SURVIVOR_STAGE
    reason: str | None = None
    detail: str = ""

    @property
    def name(self) -> str:
        return str(self.spec.get("name") or self.sid)

    def stop(self, stage: str, reason: str, detail: str = "") -> None:
        self.stage, self.reason, self.detail = stage, reason, detail


def _open_packet(packet_dir: Path) -> tuple[PacketIndex, str, Path]:
    if not (packet_dir / "packet.json").is_file():
        raise CycleError("NOT_A_PACKET_DIR", f"{packet_dir} has no packet.json")
    packets = PacketIndex.load(packet_dir)
    if len(packets.domains) != 1:
        raise CycleError("ONE_DOMAIN", f"{sorted(packets.domains)}")
    (domain,) = packets.domains
    sandbox = packets.sandbox_paths.get(domain)
    if sandbox is None:
        raise CycleError("NO_SANDBOX", f"{packet_dir} carries no train.sqlite")
    return packets, domain, sandbox


#: hashlib's sha256 hexdigest: 64 LOWERCASE hex, always used with ``fullmatch``.
_FP_RE = re.compile(r"[0-9a-f]{64}")


def cycle_graveyard(packet_dir: Path, extra: Sequence[Path]) -> GraveyardIndex:
    """The graveyard V2 checks this cycle against: the committed seed, ``extra`` (earlier
    runs' ``graveyard.jsonl``) and the ledger's CHARGED generator fingerprints the packet
    build read (``graveyard.json``'s ``charged_fingerprints``, audit gap 11: a spec that
    spent alpha is never re-tested). Fails closed: a packet whose graveyard card has no
    such list (built before the ledger read) or a malformed one refuses, never "none
    charged". The card's bytes are the packet's hashed ones (``PacketIndex`` checks them).

    V2's bury is as of the packet build: a charge committed after the build is not in the
    card, so V2 can pass a spec that is already charged. Freeze is the authoritative check
    (``hunt._refuse_charged``, on its locked ledger re-read, GENERATOR_FINGERPRINT_CHARGED);
    V2 only spares the cycle the work of proposing what freeze would refuse."""
    path = Path(packet_dir) / "graveyard.json"
    try:
        card = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CycleError("PACKET_GRAVEYARD", f"{path}: {exc}") from exc
    charged = card.get("charged_fingerprints") if isinstance(card, dict) else None
    if not isinstance(charged, list) or not all(
        isinstance(fp, str) and _FP_RE.fullmatch(fp) for fp in charged
    ):
        raise CycleError(
            "PACKET_GRAVEYARD",
            f"{path} carries no valid charged_fingerprints list (the ledger's charge rows):"
            " rebuild the packet with scripts/hunt/build_packets.py",
        )
    return GraveyardIndex.load(SEED_PATH, extra, charged)


def _sandbox_schema(packet_text: str) -> str:
    """One line per TRAIN sandbox table, ``table(col TYPE, ...)``, from packet.json's
    ``sandbox.tables[<table>].columns`` (a list of ``[name, type]`` pairs), tables and
    columns in packet order. The generator otherwise sees table names only (a kill query
    named ``v.result``; the column is ``wx_verdicts.venue_result``). Fails closed: a packet
    with no tables, or any malformed shape, raises; nothing is silently omitted."""

    def bad(detail: str) -> CycleError:
        return CycleError("SANDBOX_SCHEMA", detail)

    try:
        packet = json.loads(packet_text)
    except json.JSONDecodeError as exc:
        raise bad(f"packet.json is not JSON: {exc}") from exc
    sandbox = packet.get("sandbox") if isinstance(packet, dict) else None
    tables = sandbox.get("tables") if isinstance(sandbox, dict) else None
    if not isinstance(tables, dict) or not tables:
        raise bad("packet.json has no sandbox.tables")
    lines = []
    for table, meta in tables.items():
        if not isinstance(table, str) or not table.strip():
            raise bad(f"table name {table!r}")
        columns = meta.get("columns") if isinstance(meta, dict) else None
        if not isinstance(columns, list) or not columns:
            raise bad(f"{table}: no columns list")
        cols = []
        for col in columns:
            if (
                not isinstance(col, list)
                or len(col) != 2
                or not all(isinstance(x, str) and x.strip() for x in col)
            ):
                raise bad(f"{table}: column {col!r} is not a [name, type] pair")
            cols.append(f"{col[0]} {col[1]}")
        lines.append(f"- {table}({', '.join(cols)})")
    return "\n".join(lines)


def _param_line(name: str, schema: Mapping[str, Any]) -> str:
    kind = str(schema["type"])
    if kind == "enum":
        kind = "one of " + ", ".join(json.dumps(v) for v in schema["values"])
    elif "min" in schema and "max" in schema:
        kind = f"{kind} in [{schema['min']}, {schema['max']}]"
    return f"    - {name} ({kind}, required): {schema['doc']}"


def _rule_catalog() -> str:
    """The rule catalog the generator picks from, rendered from
    :func:`hunt_rules.catalog` (never hand-copied): one block per rule with its
    ``rule_ref``, docstring and every parameter's type and doc."""
    blocks = []
    for entry in hunt_rules.catalog():
        lines = [f'- {entry["name"]}: rule_ref "{entry["rule_ref"]}"', f"  {entry['doc']}"]
        lines.append("  params (every one required, no other key):")
        lines += [_param_line(k, v) for k, v in entry["params"].items()]
        blocks.append("\n".join(lines))
    return "\n".join(blocks)


def _generator_prompt(cards: Mapping[str, str], graveyard_text: str) -> str:
    return (
        "SANDBOX SCHEMA (packet.json sandbox.tables; the ONLY tables and columns a "
        "kill_query can read; SQLite types):\n"
        f"{_sandbox_schema(cards['packet'])}\n\n"
        "RULE CATALOG (sibyl.research.hunt_rules; signal.rule_ref must be one of these, "
        "with signal.params matching its schema):\n"
        f"{_rule_catalog()}\n\n"
        "DATA CARD (data_card.json; cite facts as P###):\n"
        f"{cards['data_card'].strip()}\n\n"
        "TERMS CARD (terms_card.json; cite terms as T###):\n"
        f"{cards['terms_card'].strip()}\n\n"
        "GRAVEYARD (the <digest> named in the instructions; pass bit only):\n"
        f"{graveyard_text.strip()}\n\n"
        "ANOMALY PROMPTS (anomalies.json; prompts to explain, NOT citable facts):\n"
        f"{cards['anomalies'].strip()}\n\n"
        f"{hs.decision_time_block()}"
    )


def generator_request(
    domain: str,
    model: str,
    cards: Mapping[str, str],
    graveyard_text: str,
    *,
    system: str | None = None,
) -> LlmRequest:
    """THE generator request (the only ``LlmRequest`` with ``role="generator"``): the
    committed generator prompt (``system``: tests only) and :func:`_generator_prompt`. The
    crypto holdout steering ban (:mod:`sibyl.research.hunt_crypto_steering`; ADR-032
    Amendment 2026-10-29 (c)) reads the system text, the rendered prompt and every packet
    card first, so a refusal (``CRYPTO_HOLDOUT_STEERING``) comes before the request is
    recorded or sent. For a non-crypto domain the ban reads nothing and the request is the
    one the cycle always built."""
    req = LlmRequest(
        role="generator",
        model=model,
        system=hs.load_prompt("generator") if system is None else system,
        prompt=_generator_prompt(cards, graveyard_text),
    )
    texts = {
        "system (hunt_prompts/generator.md)": req.system,
        "prompt": req.prompt,
        **{f"packets/{name}.json": cards[name] for name in sorted(cards)},
        "graveyard digest": graveyard_text,
    }
    for where, text in texts.items():
        try:
            steering.check_generator_text(text, domain=domain, where=where)
        except steering.CryptoHoldoutSteering as exc:
            raise CycleError(steering.CRYPTO_HOLDOUT_STEERING, str(exc)) from exc
    return req


_CITED_ID_RE = re.compile(r"\b[PTA]\d{3,}\b")
#: card -> the list of citable rows it carries (each with an ``id``).
_CITED_CARDS = (("data_card", "facts"), ("terms_card", "terms"), ("anomalies", "anomalies"))


def _strings(value: Any, skip_keys: AbstractSet[str] = frozenset()) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if k not in skip_keys:
                yield from _strings(v, skip_keys)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v, skip_keys)


def cited_ids(spec: Mapping[str, Any]) -> set[str]:
    """The P### / T### / A### ids a spec cites, read where a cite lives: its prose fields,
    the string leaves of its structured fields (except the expression/identifier keys
    ``hunt_spec`` exempts), ``numbers[].cite`` and ``venue_terms_checked``. Never the
    ``kill_query`` or ``venue_series`` (a ``T110`` strike in SQL or a ticker is not a cite)."""
    texts: list[str] = []
    for f in hs.PROSE_FIELDS:
        texts += _strings(spec.get(f))
    for f in hs.STRUCTURED_FIELDS:
        texts += _strings(spec.get(f), hs.STRUCTURED_EXEMPT_KEYS)
    numbers = spec.get("numbers")
    for item in numbers if isinstance(numbers, list) else ():
        if isinstance(item, Mapping):
            texts += _strings(item.get("cite"))
    texts += _strings(spec.get("venue_terms_checked"))
    return {m for t in texts for m in _CITED_ID_RE.findall(t)}


def _redteam_context(anon_specs: Sequence[Mapping[str, Any]], cards: Mapping[str, str]) -> str:
    """The red team's context (PLAN §20 #7): the anonymised specs, the sandbox schema (the
    same renderer as the generator's, one line per table) and ONLY the card rows the batch
    cites (:func:`cited_ids`), never the full cards. Fails closed: a cited id that is in
    none of the packet's cards raises ``REDTEAM_CITE_MISSING`` (an absent card holds no
    rows, so an id cited from it is missing)."""
    rows: dict[str, Any] = {}
    for card, key in _CITED_CARDS:
        text = cards.get(card)
        items = (json.loads(text).get(key) or ()) if text is not None else ()
        for item in items:
            rows.setdefault(str(item["id"]), item)
    cited = sorted(set().union(*(cited_ids(a["spec"]) for a in anon_specs)))
    missing = [c for c in cited if c not in rows]
    if missing:
        raise CycleError("REDTEAM_CITE_MISSING", f"cited ids not in the packet: {missing}")
    return _canon(
        {
            "specs": list(anon_specs),
            "sandbox_schema": _sandbox_schema(cards["packet"]).splitlines(),
            "cited_facts": [rows[c] for c in cited],
        }
    ).strip()


def _anonymise(spec: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in spec.items() if k not in ANON_DROP}


def _adjudicator_prompt(
    anon_specs: Sequence[Mapping[str, Any]],
    tested: Sequence[Mapping[str, Any]],
    queries: Mapping[str, str],
    results: Mapping[str, str],
) -> str:
    parts = [
        "SPECS UNDER REVIEW (anonymised):\n```json\n"
        + json.dumps(list(anon_specs), sort_keys=True, ensure_ascii=False, indent=1)
        + "\n```\n\nOBJECTIONS (each confirming_query was run by the harness in the TRAIN "
        "sandbox; its result is quoted verbatim):\n"
    ]
    for o in tested:
        oid, qid = o["objection_id"], o["query_id"]
        result = results[qid].rstrip("\n")
        parts.append(
            f"=== OBJECTION {oid} ===\n"
            f"spec: {o['spec']}\n"
            f"reason_code: {o['reason_code']}\n"
            f"citation: {o['citation']}\n"
            f"confirming_query ({qid}):\n{queries[qid]}\n"
            f"--- RESULT (verbatim) ---\n{result}\n"
            f"=== END {oid} ===\n"
        )
    return "\n".join(parts)


def _preflight_raw(rd: RunDir, required_legs: int) -> dict[str, str]:
    """Adjudication's gate: panel_raw.md, legs.json and every leg file on disk are exactly
    the manifest's. Returns legs.json (label -> sha)."""
    rows = {r["path"]: r for r in rd.manifest()}
    if "redteam/legs.json" not in rows:
        raise AdjudicationRefused("LEGS_INCOMPLETE", "redteam/legs.json was never written")
    for rel in ("redteam/panel_raw.md", "redteam/legs.json"):
        if rel not in rows or not rd.exists(rel) or rd.disk_sha(rel) != rows[rel]["sha256"]:
            raise AdjudicationRefused("RAW_TAMPERED", rel)
    legs = json.loads(rd.read("redteam/legs.json"))
    if not isinstance(legs, dict):
        raise AdjudicationRefused("RAW_TAMPERED", "redteam/legs.json is not a mapping")
    expected = {f"redteam/legs/{label}.txt" for label in legs}
    listed = {p for p in rows if p.startswith("redteam/legs/")}
    leg_dir = rd.root / "redteam" / "legs"
    on_disk = {f"redteam/legs/{p.name}" for p in leg_dir.iterdir()} if leg_dir.is_dir() else set()
    if listed != expected or on_disk != expected:
        raise AdjudicationRefused(
            "RAW_TAMPERED",
            f"leg files: manifest {sorted(listed)}, disk {sorted(on_disk)}, "
            f"legs.json {sorted(expected)}",
        )
    for label, sha in legs.items():
        rel = f"redteam/legs/{label}.txt"
        if rd.disk_sha(rel) != rows[rel]["sha256"] or sha != rows[rel]["sha256"]:
            raise AdjudicationRefused("RAW_TAMPERED", rel)
    if len(legs) != required_legs:
        raise AdjudicationRefused(
            "LEGS_INCOMPLETE", f"{len(legs)} legs; the red team needs {required_legs}"
        )
    if required_legs == REQUIRED_LEGS and set(legs) != set(PANEL_LABELS):
        raise AdjudicationRefused(
            "LEGS_INCOMPLETE",
            f"legs {sorted(legs)} are not the panel's {sorted(PANEL_LABELS)}",
        )
    return {str(k): str(v) for k, v in legs.items()}


def run_cycle(
    packet_dir: Path,
    run_dir: Path,
    *,
    llm: HuntLLM,
    redteam: RedTeam,
    generator_model: str,
    adjudicator_model: str,
    graveyard_extra: Iterable[Path] = (),
    graveyard_root: Path | None = None,
    state_brief: str = "",
    reasoning_effort: str = "high",
    required_legs: int = REQUIRED_LEGS,
    min_parseable_legs: int = MIN_PARSEABLE_LEGS,
    dry: bool = True,
    sandbox_timeout_s: float = DEFAULT_SANDBOX_TIMEOUT_S,
    sandbox_max_rows: int = DEFAULT_SANDBOX_MAX_ROWS,
) -> CycleResult:
    """Run (or resume) one DRY cycle over ONE packet directory. See the module docstring.
    ``graveyard_root`` None reads no root (the library default; the CLI passes
    :data:`DEFAULT_GRAVEYARD_ROOT`)."""
    if not dry:
        raise CycleError("DRY_ONLY", "PR3 runs DRY only: no alpha, no research_verdicts")
    pdir = Path(packet_dir)
    packets, domain, sandbox_path = _open_packet(pdir)
    # The state brief reaches the red team, and through its objections the graveyard: a
    # crypto one passes the steering ban before the run dir exists (fold 2, tau m1).
    try:
        steering.check_generator_text(state_brief, domain=domain, where="state_brief (red team)")
    except steering.CryptoHoldoutSteering as exc:
        raise CycleError(steering.CRYPTO_HOLDOUT_STEERING, str(exc)) from exc
    extra = [Path(p) for p in graveyard_extra]
    run_dir = Path(run_dir)
    with run_dir_lock(run_dir):
        root = None if graveyard_root is None else Path(graveyard_root)
        recorded = _recorded_run_info(run_dir)
        if root is not None and recorded is not None and "graveyard_root" not in recorded:
            root = None  # a run dir begun without a root resumes without one
        rooted: list[str] = []
        files = list(extra)
        if root is not None:
            rooted = prior_graveyards(root, run_dir, extra)
            files += [root / f for f in rooted]
        graveyard = cycle_graveyard(pdir, files)
        return _run_cycle_locked(
            pdir,
            run_dir,
            packets=packets,
            domain=domain,
            sandbox_path=sandbox_path,
            extra=extra,
            root=root,
            rooted=rooted,
            graveyard=graveyard,
            llm=llm,
            redteam=redteam,
            generator_model=generator_model,
            adjudicator_model=adjudicator_model,
            state_brief=state_brief,
            reasoning_effort=reasoning_effort,
            required_legs=required_legs,
            min_parseable_legs=min_parseable_legs,
            sandbox_timeout_s=sandbox_timeout_s,
            sandbox_max_rows=sandbox_max_rows,
        )


def _recorded_run_info(run_dir: Path) -> dict[str, Any] | None:
    """A resumed run dir's ``run.json`` as written (None for a new run dir). Read
    unverified: it only selects the graveyard inputs, and the cycle's own ``ensure`` of
    run.json then refuses (``RESUME_MISMATCH``) unless the recomputed record is these bytes."""
    path = run_dir / "run.json"
    if not path.is_file():
        return None
    info = json.loads(path.read_text(encoding="utf-8"))
    return info if isinstance(info, dict) else {}


def prior_graveyards(root: Path, run_dir: Path, extra: Sequence[Path] = ()) -> list[str]:
    """The earlier run dirs' ``graveyard.jsonl`` files under ``root``, as sorted paths
    relative to it: one per child dir holding a ``run.json`` (a cycle run dir; a stray
    file is not), never one already in ``extra`` (a row id read twice would refuse). A
    missing root holds none. A resume reads the list its ``run.json`` recorded instead (a
    run dir finished since would change it), so a run dir never reads its own rows: a new
    one has no graveyard.jsonl yet."""
    files = (_recorded_run_info(run_dir) or {}).get("graveyard_root_files")
    if isinstance(files, list):
        return [str(f) for f in files]
    skip = {Path(p).resolve() for p in extra}  # a missing root globs to nothing
    return [
        f.relative_to(root).as_posix()
        for f in sorted(root.glob("*/graveyard.jsonl"))
        if (f.parent / "run.json").is_file() and f.resolve() not in skip
    ]


def _run_cycle_locked(
    pdir: Path,
    run_dir: Path,
    *,
    packets: PacketIndex,
    domain: str,
    sandbox_path: Path,
    extra: Sequence[Path],
    root: Path | None,
    rooted: Sequence[str],
    graveyard: GraveyardIndex,
    llm: HuntLLM,
    redteam: RedTeam,
    generator_model: str,
    adjudicator_model: str,
    state_brief: str,
    reasoning_effort: str,
    required_legs: int,
    min_parseable_legs: int,
    sandbox_timeout_s: float,
    sandbox_max_rows: int,
) -> CycleResult:
    run_id = run_dir.name
    rd = RunDir(
        run_dir,
        meta={"backends": {"llm": type(llm).__name__, "redteam": type(redteam).__name__}},
    )

    # ── run.json + packets ────────────────────────────────────────────────────
    run_info: dict[str, Any] = {
        "schema": CYCLE_SCHEMA,
        "dry": True,
        "run_id": run_id,
        "domain": domain,
        "week": packets.weeks[domain],
        "packet_content_sha256": packets.content_sha256[domain],
        "generator_model": generator_model,
        "adjudicator_model": adjudicator_model,
        "reasoning_effort": reasoning_effort,
        "required_legs": required_legs,
        "min_parseable_legs": min_parseable_legs,
        "state_brief_sha256": _sha_text(state_brief),
        "prompt_sha256": {name: hs.prompt_digest(name) for name in hs.PROMPT_NAMES},
        "graveyard_seed_sha256": _sha_bytes(SEED_PATH.read_bytes()),
        "graveyard_extra_sha256": [_sha_bytes(p.read_bytes()) for p in extra],
        "kill_column": KILL_COLUMN,
    }
    if root is not None:  # only then: a run dir from before the root resumes byte-stable
        run_info["graveyard_root"] = str(root)
        run_info["graveyard_root_files"] = list(rooted)
        run_info["graveyard_root_sha256"] = [_sha_bytes((root / f).read_bytes()) for f in rooted]
    rd.ensure("run", "run.json", _canon(run_info))
    cards: dict[str, str] = {}
    for name in ("packet", "data_card", "terms_card", "anomalies", "graveyard"):
        text = (pdir / f"{name}.json").read_text(encoding="utf-8")
        rd.ensure("packets", f"packets/{name}.json", text)
        cards[name] = text
    graveyard_text = _canon(graveyard_digest(graveyard, domain))
    rd.ensure("packets", "packets/graveyard_digest_seen.json", graveyard_text)

    # ── generate ──────────────────────────────────────────────────────────────
    gen_req = generator_request(domain, generator_model, cards, graveyard_text)
    rd.ensure(
        "generate",
        "generate/request.json",
        _canon({"digest": gen_req.digest(), "request": gen_req.to_json()}),
    )
    gen_text = _call_once(
        rd,
        "generate",
        "generate/reply.text.md",
        "GENERATOR_ATTEMPT_INCOMPLETE",
        gen_req.digest(),
        type(llm).__name__,
        lambda: llm.generate(gen_req),
    )

    # ── spec_validate ─────────────────────────────────────────────────────────
    batch_refusal: list[str] = []
    raw_specs: list[dict[str, Any]] = []
    try:
        raw_specs = hs.parse_generator_output(gen_text)
    except hs.GeneratorOutputError as exc:
        batch_refusal = [f"GENERATOR_OUTPUT:{exc}"]
    batch_refusal += hs.batch_problems(raw_specs)
    specs = [_Spec(f"G{k}", s) for k, s in enumerate(raw_specs, start=1)]
    # The generator sees TRAIN only, so no spec may claim data after the packet's train_end.
    per_spec = hs.batch_spec_problems(
        raw_specs, packets, graveyard, as_of=date.fromisoformat(packets.train_ends[domain])
    )
    validation = []
    example = format_example(gen_req.system)
    for s, problems in zip(specs, per_spec, strict=True):
        rd.ensure("spec_validate", f"generate/specs/{s.sid}.spec.json", _canon(s.spec))
        s.problems = list(batch_refusal) or problems
        copied = example_copy_problem(s.spec, example)
        if copied and not batch_refusal:
            s.problems.append(copied)
        refused = hs.refusals(s.problems)
        if refused:
            s.stop("spec_validate", hs.problem_code(refused[0]), "; ".join(refused))
        validation.append(
            {
                "id": s.sid,
                "name": s.name,
                "fingerprint": hs.spec_fingerprint(s.spec),
                "problems": s.problems,
                "refused": bool(refused),
            }
        )
    rd.ensure(
        "spec_validate",
        "generate/validation.json",
        _canon({"batch_problems": batch_refusal, "specs": validation}),
    )
    validated = [s for s in specs if s.stage == SURVIVOR_STAGE]

    adjudication: dict[str, Any] | None = None
    with TrainSandbox.open(
        sandbox_path, timeout_s=sandbox_timeout_s, max_rows=sandbox_max_rows
    ) as sandbox:
        kill_rows: dict[str, tuple[list[str], Sequence[Any]]] = {}

        def run_sql(sql: str) -> tuple[str, KillDecision | None, Any]:
            return _run_kill_sql(sandbox, sql)

        # ── kill_query ────────────────────────────────────────────────────────
        decisions: dict[str, Any] = {}
        for s in validated:
            sql = str(s.spec["kill_query"])
            rd.ensure("kill_query", f"kill/{s.sid}.sql", sql + "\n")
            text, stop, kill_row = _kill_stage(sandbox, sql)
            rd.ensure("kill_query", f"kill/{s.sid}.result.txt", text)
            if stop is not None:
                s.stop("kill_query", *stop)
            else:
                assert kill_row is not None  # _kill_stage: no stop means a survivor's row
                kill_rows[s.sid] = kill_row
            decisions[s.sid] = {"stage": s.stage, "reason": s.reason, "detail": s.detail}
        if validated:
            rd.ensure("kill_query", "kill/decisions.json", _canon(decisions))

        # ── train_check: population gate, then R_train + cap (DRY, no alpha) ──
        train_checks: dict[str, Any] = {}
        run_date = _run_date(rd)
        for s in validated:
            if s.stage != SURVIVOR_STAGE:
                continue
            train_checks[s.sid], stop = _train_stage(
                s.name, domain, s.spec, sandbox_path, kill_rows[s.sid], run_date
            )
            if stop is not None:
                s.stop(TRAIN_STAGE, *stop)
        if train_checks:
            rd.ensure(TRAIN_STAGE, "train/checks.json", _canon(train_checks))
        to_panel = [s for s in validated if s.stage == SURVIVOR_STAGE]

        # ── red_team + adjudicate ─────────────────────────────────────────────
        if to_panel:
            adjudication = _red_team_and_adjudicate(
                rd,
                to_panel,
                gen_text=gen_text,
                cards=cards,
                llm=llm,
                redteam=redteam,
                adjudicator_model=adjudicator_model,
                state_brief=state_brief,
                reasoning_effort=reasoning_effort,
                required_legs=required_legs,
                min_parseable_legs=min_parseable_legs,
                run_sql=lambda sql: run_sql(sql)[0],
            )

    # ── report + graveyard ────────────────────────────────────────────────────
    # A panel outage judged nothing: those specs are retryable, never graveyard rows.
    gy_rows = [
        _graveyard_row(run_id, domain, s)
        for s in specs
        if s.stage != SURVIVOR_STAGE and s.reason != PANEL_QUORUM_FAILED
    ]
    gy_text = "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in gy_rows)
    rd.ensure("report", "graveyard.jsonl", gy_text)
    data_card = json.loads(cards["data_card"])
    sv_rows = [
        _survivor_row(run_info, data_card, s, train_checks[s.sid], str(pdir))
        for s in specs
        if s.stage == SURVIVOR_STAGE
    ]
    sv_text = "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in sv_rows)
    rd.ensure("report", "survivors.jsonl", sv_text)
    summary = _summary(specs, validated, to_panel, batch_refusal, adjudication)
    report = _report(
        run_info,
        specs,
        validated,
        to_panel,
        batch_refusal,
        adjudication,
        summary,
        train_checks,
        _run_date(rd),
    )
    rd.ensure("report", "report.md", report)
    return CycleResult(
        run_dir=run_dir,
        report_path=run_dir / "report.md",
        graveyard_path=run_dir / "graveyard.jsonl",
        summary=summary,
        survivors_path=run_dir / "survivors.jsonl",
    )


def _run_kill_sql(sandbox: TrainSandbox, sql: str) -> tuple[str, KillDecision | None, Any]:
    """``(rendered result, its kill decision, (columns, rows))``; a sandbox refusal is
    ``("REFUSED <code>: <detail>", None, None)``."""
    try:
        cols, rows = sandbox.run(sql)
    except SandboxRefused as exc:
        return f"REFUSED {exc.code}: {exc.detail}\n", None, None
    return render_result(cols, rows), kill_decision(cols, rows), (list(cols), rows)


def _kill_stage(
    sandbox: TrainSandbox, sql: str
) -> tuple[str, tuple[str, str] | None, tuple[list[str], Sequence[Any]] | None]:
    """One spec's kill query: ``(rendered result, (reason, detail) of its stop or None,
    (columns, the one row) of a survivor or None)``."""
    text, decision, result = _run_kill_sql(sandbox, sql)
    if decision is None:
        code = text.split(":", 1)[0].removeprefix("REFUSED ")
        return text, (f"KILL_QUERY_{code}", text.strip()), None
    if decision.code is not None:
        return text, (decision.code, decision.detail), None
    return text, None, (result[0], result[1][0])  # kill_decision checked: exactly one row


def _train_stage(
    name: str,
    domain: str,
    spec: Mapping[str, Any],
    sandbox_path: Path,
    kill_row: tuple[Sequence[str], Sequence[Any]],
    run_date: date,
) -> tuple[dict[str, Any], tuple[str, str] | None]:
    """One kill-query survivor's TRAIN stage: ``(its checks.json entry, (reason, detail) of
    its stop or None)``."""
    check = train_check(domain, spec, sandbox_path, *kill_row)
    # The power floor is spec-only: it runs for every survivor, whatever the population
    # gate said, and its refusal is reported first.
    floor = power_floor_check(spec)
    # The calendar needs the matched population's rate (train_days is set only on a
    # match), so it is computed after the population gate; every code is recorded, and
    # the stop reason is the first of floor, population/R_train/cap, calendar.
    cal = calendar_check(floor.rows, check.rule_clusters, check.train_days, run_date)
    entry = {
        "name": name,
        "target_effect_c": spec.get("target_effect_c"),
        **check._asdict(),
        "power_floor": floor._asdict(),
        "calendar": cal._asdict(),
    }
    for code, detail in (
        (floor.code, floor.detail),
        (check.code, check.detail),
        (cal.code, cal.detail),
    ):
        if code is not None:
            return entry, (code, detail)
    return entry, None


RESPEC_SCHEMA = "hunt-respec-1"


def respec(
    cycle_dir: Path,
    packet_dir: Path,
    *,
    sandbox_timeout_s: float = DEFAULT_SANDBOX_TIMEOUT_S,
    sandbox_max_rows: int = DEFAULT_SANDBOX_MAX_ROWS,
) -> dict[str, Any]:
    """Re-check a finished cycle's specs against ANOTHER packet's TRAIN sandbox (tau
    2026-10-23: one generator run, every spec read under each cluster partition).

    Every spec the cycle's spec_validate passed (``generate/validation.json``, each file
    read back against the cycle's manifest) runs its kill query in ``packet_dir``'s
    sandbox and, on a survivor, the TRAIN stage (population gate, R_train + cap, power
    floor, calendar) exactly as :func:`run_cycle` runs them, at the cycle's own run date.
    No generator, no spec_validate re-run, no panel, nothing written: the result is a
    sensitivity read, never a survivor list (a spec freezes only under the cycle's own
    packet). Refuses (:class:`CycleError`) a packet of another domain, week or train_end."""
    cycle_dir, packet_dir = Path(cycle_dir), Path(packet_dir)
    if not (cycle_dir / "run.json").is_file():
        raise CycleError("NOT_A_RUN_DIR", f"{cycle_dir} has no run.json")
    src = RunDir(cycle_dir)
    info = json.loads(src.read("run.json"))
    cycle_packet = json.loads(src.read("packets/packet.json"))
    validation = json.loads(src.read("generate/validation.json"))
    packets, domain, sandbox_path = _open_packet(packet_dir)
    for what, cycle_value, value in (
        ("domain", info["domain"], domain),
        ("week", info["week"], packets.weeks[domain]),
        ("train_end", cycle_packet.get("train_end"), packets.train_ends[domain]),
    ):
        if cycle_value != value:
            raise CycleError(
                "RESPEC_PACKET", f"{what} {value!r} is not the cycle's {cycle_value!r}"
            )
    run_date = _run_date(src)
    card = json.loads((packet_dir / "data_card.json").read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = []
    with TrainSandbox.open(
        sandbox_path, timeout_s=sandbox_timeout_s, max_rows=sandbox_max_rows
    ) as sandbox:
        for v in validation["specs"]:
            if v["refused"]:
                continue
            spec = json.loads(src.read(f"generate/specs/{v['id']}.spec.json"))
            if hs.spec_fingerprint(spec) != v["fingerprint"]:
                raise CycleError("RESPEC_FINGERPRINT", f"{v['id']}: not validation.json's spec")
            text, stop, kill_row = _kill_stage(sandbox, str(spec["kill_query"]))
            row: dict[str, Any] = {
                "id": v["id"], "name": v["name"], "fingerprint": v["fingerprint"],
                "kill_result": text, "stage": SURVIVOR_STAGE, "reason": None, "detail": "",
            }  # fmt: skip
            if stop is not None:
                row.update(stage="kill_query", reason=stop[0], detail=stop[1])
            else:
                assert kill_row is not None
                row["train"], stop = _train_stage(
                    v["name"], domain, spec, sandbox_path, kill_row, run_date
                )
                if stop is not None:
                    row.update(stage=TRAIN_STAGE, reason=stop[0], detail=stop[1])
            results.append(row)
    return {
        "schema": RESPEC_SCHEMA,
        "cycle_run_id": info["run_id"],
        "cycle_packet_content_sha256": info["packet_content_sha256"],
        "packet_content_sha256": packets.content_sha256[domain],
        "cluster_partition": card.get("cluster_partition"),
        "run_date": run_date.isoformat(),
        "specs": results,
    }


def buries_fingerprint(stage: str, reason: str | None) -> bool:
    """True when a stop falsified the TRADE on data (its own kill query killed it, or a
    CONFIRMED objection did): only then does the graveyard refuse the fingerprint (V2).
    A validation refusal is a deterministic function of the spec (the validator re-refuses
    the same trade fields by itself), and a bad kill query, an uncited number or an
    insufficient red team say nothing about the trade, so none of them buries it."""
    return stage == "adjudicate" or (stage == "kill_query" and reason == KQ_KILLED)


def _survivor_row(
    info: Mapping[str, Any],
    data_card: Mapping[str, Any],
    s: _Spec,
    train: Mapping[str, Any],
    packet_dir: str,
) -> dict[str, Any]:
    """One dry survivor's freeze handoff (survivors.jsonl): the spec (its run-dir path, the
    sha256 of those bytes and its fingerprint), the packet it survived on (dir and
    content_sha256), the TRAIN numbers, and the data card fields freeze reads
    (``hunt._cluster_detail`` re-reads ``cluster_partition``; the holdout must start after
    ``train_end``). :data:`FREEZE_OPERATOR_FIELDS` are the operator's to record."""
    path = f"generate/specs/{s.sid}.spec.json"
    return {
        "run": info["run_id"],
        "spec_id": s.sid,
        "spec_name": s.name,
        "domain": info["domain"],
        "week": info["week"],
        "train_end": data_card.get("train_end"),
        "fingerprint": hs.spec_fingerprint(s.spec),
        "spec_path": path,
        "spec_sha256": _sha_text(_canon(s.spec)),
        "packet_dir": packet_dir,
        "packet_content_sha256": info["packet_content_sha256"],
        "target_effect_c": s.spec.get("target_effect_c"),
        "train": {k: train.get(k) for k in ("r_train", "cap_c", "rule_clusters", "train_days")},
        "card": {
            "cluster_partition": data_card.get("cluster_partition"),
            "holdout_rule": data_card.get("holdout_rule"),
            "train_end": data_card.get("train_end"),
        },
        "operator_fields": list(FREEZE_OPERATOR_FIELDS),
    }


def _graveyard_row(run_id: str, domain: str, s: _Spec) -> dict[str, Any]:
    """One row per spec that did not survive: the single non-PASS outcome + the stage it
    stopped at. The keys are what ``hunt_packets.GraveyardIndex`` loads (``id``,
    ``mechanism``, ``fingerprint``, ``stage``, ``outcome``, ``reason_code``); a null
    ``fingerprint`` is not indexed (see :func:`buries_fingerprint`)."""
    mech = s.spec.get("mechanism")
    mech_text = mech if isinstance(mech, str) and mech.strip() else f"[no mechanism] {s.name}"
    fp = hs.spec_fingerprint(s.spec)
    buried = buries_fingerprint(s.stage, s.reason)
    return {
        "id": f"{run_id}:{s.sid}",
        "spec_id": s.sid,
        "spec_name": s.name,
        "run": run_id,
        "dry": True,
        "domain": domain,
        "mechanism": mech_text,
        "mechanism_key": hs.mechanism_key(mech_text),
        "fingerprint": fp if buried else None,
        "unburied_fingerprint": None if buried else fp,
        "outcome": GRAVEYARD_OUTCOME,
        "stage": s.stage,
        "reason_code": s.reason,
    }


def _parse_legs(
    rd: RunDir, legs: Mapping[str, str], anon_labels: Iterable[str]
) -> tuple[dict[str, str], list[dict[str, Any]], dict[str, str]]:
    """Objections from the leg files ON DISK (verified reads), with a status each; TESTED
    ones carry the id of their (deduplicated) query. Bounded: a leg's objections past
    :data:`MAX_OBJECTIONS_PER_LEG` are recorded as ``OVER_LEG_CAP``, and a testable
    objection whose query would be distinct query number :data:`MAX_DISTINCT_QUERIES` + 1
    as ``OVER_QUERY_CAP``; neither runs (both are counted in ``status_counts``)."""
    labels = set(anon_labels)
    leg_status: dict[str, str] = {}
    objections: list[dict[str, Any]] = []
    queries: dict[str, str] = {}
    query_by_sql: dict[str, str] = {}
    for label in sorted(legs):
        parsed = parse_objections(rd.read(f"redteam/legs/{label}.txt"))
        leg_status[label] = "UNPARSEABLE" if parsed is None else "PARSED"
        for i, o in enumerate(parsed or []):
            entry: dict[str, Any] = {
                "objection_id": f"O{len(objections) + 1:03d}",
                "leg": label,
                "index": i,
                "query_id": None,
            }
            objections.append(entry)
            if i >= MAX_OBJECTIONS_PER_LEG:
                entry["status"] = "OVER_LEG_CAP"
                continue
            if not isinstance(o, dict):
                entry["status"] = "INVALID"
                continue
            q = o.get("confirming_query")
            entry.update(
                spec=o.get("spec"),
                kill=o.get("kill"),
                reason_code=o.get("reason_code"),
                citation=o.get("citation"),
                confidence=o.get("confidence"),
                confirming_query=q,
            )
            if o.get("spec") not in labels:
                entry["status"] = "UNKNOWN_SPEC_LABEL"
            elif o.get("kill") is not True:
                entry["status"] = "NO_KILL_CLAIM"
            elif not isinstance(q, str) or not q.strip():
                entry["status"] = "UNTESTABLE"
            else:
                # The exact SQL (outer whitespace only stripped): whitespace inside a
                # literal is data, so two texts that differ there are two queries.
                key = q.strip()
                if key not in query_by_sql and len(queries) >= MAX_DISTINCT_QUERIES:
                    entry["status"] = "OVER_QUERY_CAP"
                    continue
                if key not in query_by_sql:
                    qid = f"Q{len(queries) + 1:03d}"
                    query_by_sql[key] = qid
                    queries[qid] = key
                entry["query_id"] = query_by_sql[key]
                entry["status"] = "TESTED"
    return leg_status, objections, queries


def _red_team_and_adjudicate(
    rd: RunDir,
    to_panel: Sequence[_Spec],
    *,
    gen_text: str,
    cards: Mapping[str, str],
    llm: HuntLLM,
    redteam: RedTeam,
    adjudicator_model: str,
    state_brief: str,
    reasoning_effort: str,
    required_legs: int,
    min_parseable_legs: int,
    run_sql: Callable[[str], str],
) -> dict[str, Any]:
    # Anonymise + shuffle with a seed derived from the generator's reply (reproducible).
    seed = _sha_text(gen_text + "\nredteam-shuffle-v1")
    order = list(to_panel)
    random.Random(int(seed[:16], 16)).shuffle(order)
    anon = {f"S{i}": s for i, s in enumerate(order, start=1)}
    rd.ensure(
        "red_team",
        "redteam/anon_map.json",
        _canon({"seed_sha256": seed, "map": {lab: s.sid for lab, s in anon.items()}}),
    )
    anon_specs = [{"label": lab, "spec": _anonymise(s.spec)} for lab, s in anon.items()]
    context = _redteam_context(anon_specs, cards)
    creq = ConsultRequest(
        question=hs.load_prompt("redteam"),
        context=context,
        state_brief=state_brief,
        providers="",
        reasoning_effort=reasoning_effort,
    )
    rd.ensure(
        "red_team",
        "redteam/request.json",
        _canon({"digest": creq.digest(), "request": creq.to_json()}),
    )
    # RAW FIRST: the backend's stdout is on disk (sha in the manifest) before any parse;
    # everything below is DERIVED from it, so a crash between the writes resumes for free.
    result = parse_consult_stdout(_consult_once(rd, redteam, creq))
    _derive(rd, "redteam/panel_raw.md", result.rendered)
    shas = {
        label: _derive(rd, f"redteam/legs/{label}.txt", text) for label, text in result.legs.items()
    }
    _derive(rd, "redteam/reply_meta.json", _canon(dict(result.meta)))
    _derive(rd, "redteam/legs.json", _canon(shas))

    # ── adjudicate: nothing below runs unless the raw output on disk is the recorded one
    legs = _preflight_raw(rd, required_legs)
    leg_status, objections, queries = _parse_legs(rd, legs, anon)
    parseable = sum(1 for v in leg_status.values() if v == "PARSED")
    if parseable < min_parseable_legs:
        return _panel_quorum_failed(
            rd, anon, leg_status, objections, parseable, len(legs), min_parseable_legs
        )
    results: dict[str, str] = {}
    for qid, sql in queries.items():
        rd.ensure("adjudicate", f"adjudicate/queries/{qid}.sql", sql + "\n")
        results[qid] = run_sql(sql)
        rd.ensure("adjudicate", f"adjudicate/queries/{qid}.result.txt", results[qid])
    rd.ensure(
        "adjudicate",
        "adjudicate/objections.json",
        _canon({"legs": leg_status, "objections": objections, "queries": queries}),
    )
    tested = [o for o in objections if o["status"] == "TESTED"]
    rulings: dict[str, dict[str, Any]] = {}
    if tested:
        areq = LlmRequest(
            role="adjudicator",
            model=adjudicator_model,
            system=hs.load_prompt("adjudicator"),
            prompt=_adjudicator_prompt(anon_specs, tested, queries, results),
        )
        rd.ensure(
            "adjudicate",
            "adjudicate/request.json",
            _canon({"digest": areq.digest(), "request": areq.to_json()}),
        )
        reply = _call_once(
            rd,
            "adjudicate",
            "adjudicate/reply.text.md",
            "ADJUDICATOR_ATTEMPT_INCOMPLETE",
            areq.digest(),
            type(llm).__name__,
            lambda: llm.adjudicate(areq),
        )
        checked = check_rulings(reply, {o["objection_id"]: results[o["query_id"]] for o in tested})
        for o in tested:
            rulings[o["objection_id"]] = {
                **checked[o["objection_id"]],
                "spec": o["spec"],
                "query_id": o["query_id"],
                "reason_code": o["reason_code"],
            }
    k = sum(1 for r in rulings.values() if r["label"] == "CONFIRMED")
    r_ = sum(1 for r in rulings.values() if r["label"] == "REFUTED")
    n = len(tested)
    killed: dict[str, str] = {}
    for oid in sorted(rulings):
        rul = rulings[oid]
        if rul["label"] == "CONFIRMED" and rul["spec"] not in killed:
            killed[rul["spec"]] = str(rul["reason_code"] or "OTHER")
    for lab, reason in killed.items():
        anon[lab].stop("adjudicate", reason, f"CONFIRMED objection on {lab}")
    out: dict[str, Any] = {
        "legs": leg_status,
        "n_objections": len(objections),
        "status_counts": _counts(o["status"] for o in objections),
        "rulings": rulings,
        "confirmed": k,
        "refuted": r_,
        "other": n - k - r_,
        "n": n,
        "summary_line": summary_line(k, r_, n - k - r_, n),
        "batch_check_passed": r_ >= 1,
        "killed_specs": {lab: anon[lab].sid for lab in killed},
        "parseable_legs": parseable,
        "min_parseable_legs": min_parseable_legs,
        "panel_quorum_failed": False,
    }
    rd.ensure("adjudicate", "adjudicate/verdicts.json", _canon(out))
    return out


def _panel_quorum_failed(
    rd: RunDir,
    anon: Mapping[str, _Spec],
    leg_status: Mapping[str, str],
    objections: Sequence[Mapping[str, Any]],
    parseable: int,
    n_legs: int,
    need: int,
) -> dict[str, Any]:
    """Fewer than ``need`` parseable legs: no objection query runs, no adjudicator call,
    and every spec sent to the red team stops at ``red_team`` (fail closed)."""
    why = f"parseable legs {parseable} of {n_legs}; the red team needs {need}"
    for s in anon.values():
        s.stop("red_team", PANEL_QUORUM_FAILED, why)
    rd.ensure(
        "adjudicate",
        "adjudicate/objections.json",
        _canon({"legs": dict(leg_status), "objections": list(objections), "queries": {}}),
    )
    out: dict[str, Any] = {
        "legs": dict(leg_status),
        "n_objections": len(objections),
        "status_counts": _counts(o["status"] for o in objections),
        "rulings": {},
        "confirmed": 0,
        "refuted": 0,
        "other": 0,
        "n": 0,
        "summary_line": summary_line(0, 0, 0, 0),
        "batch_check_passed": False,
        "killed_specs": {},
        "unjudged_specs": sorted(anon),
        "parseable_legs": parseable,
        "min_parseable_legs": need,
        "panel_quorum_failed": True,
    }
    rd.ensure("adjudicate", "adjudicate/verdicts.json", _canon(out))
    return out


def _intent(request_digest: str, backend: str, **extra: Any) -> str:
    return _canon(
        {
            **extra,
            "request_digest": request_digest,
            "backend": backend,
            "intent_at_utc": _utc_stamp(),
        }
    )


def _call_once(
    rd: RunDir,
    stage: str,
    reply_rel: str,
    incomplete_code: str,
    request_digest: str,
    backend: str,
    call: Callable[[], str],
) -> str:
    """A model call made at most once per run dir. A reply on disk is reused. Otherwise
    ``<stage>/intent.json`` (request digest, backend, time) is written and manifested
    BEFORE the call, and the reply after it: an intent with no reply on a resume means a
    call was started (and may have been paid) but its reply was never recorded, so this
    run dir refuses (:class:`CycleError` ``incomplete_code``) and never calls again.

    A Recorded backend's :class:`FixtureMiss` also leaves the intent behind; that run dir
    then refuses too (use a new one)."""
    intent_rel = f"{stage}/intent.json"
    if rd.exists(reply_rel):
        return rd.read(reply_rel)
    if rd.exists(intent_rel):
        raise CycleError(
            incomplete_code,
            f"{intent_rel} has no {reply_rel}: the call may have been paid, so this run dir "
            "will not call again (use a new run dir)",
        )
    rd.write(stage, intent_rel, _intent(request_digest, backend))
    text = call()
    rd.write(stage, reply_rel, text)
    return text


def _attempt_paths(k: int) -> tuple[str, str]:
    return f"redteam/shim/attempt-{k}.stdout.txt", f"redteam/shim/attempt-{k}.json"


def _intent_path(k: int) -> str:
    return f"redteam/shim/attempt-{k}.intent.json"


def _consult_once(rd: RunDir, redteam: RedTeam, req: ConsultRequest) -> str:
    """The panel's stdout for this run: a recorded exit-0 attempt is reused; else
    ``attempt-<k>.intent.json`` (request digest, backend, time) is written and manifested,
    THEN the backend is called ONCE, and its stdout, then its exit code + stderr, are
    written (write-once, sha-manifested) BEFORE anything parses them. On a resume, an
    attempt with an intent (or stdout) but no exit record ``attempt-<k>.json`` is a call
    that was started and may have been paid (the process died mid-call):
    :class:`CycleError` ``PANEL_ATTEMPT_INCOMPLETE``, and the panel is never called again
    from this run dir. A recorded attempt that exited after the panel may have spent
    refuses (``PANEL_ALREADY_CALLED``); only a shim refusal before spending
    (:data:`SHIM_REFUSED_BEFORE_SPEND`) is retried, as attempt k+1."""
    k = 1
    while True:
        out_rel, rec_rel = _attempt_paths(k)
        has_intent = rd.exists(_intent_path(k))
        has_out, has_rec = rd.exists(out_rel), rd.exists(rec_rel)
        if not has_intent and not has_out and not has_rec:
            break
        if not has_rec:
            raise CycleError(
                "PANEL_ATTEMPT_INCOMPLETE",
                f"attempt {k} has an intent but no exit record ({rec_rel}); the call may "
                "have been paid, so this run dir will not call the panel again (use a new "
                "run dir)",
            )
        if not has_out:
            raise RunDirIntegrityError("MISSING", out_rel)
        rec = json.loads(rd.read(rec_rel))
        stdout = rd.read(out_rel)
        if not isinstance(rec, dict) or rec.get("stdout_sha256") != _sha_text(stdout):
            raise RunDirIntegrityError("SHA_MISMATCH", out_rel)
        rc = rec.get("returncode")
        if rc == 0:
            return stdout
        if rc not in SHIM_REFUSED_BEFORE_SPEND:
            raise PanelError(
                f"PANEL_ALREADY_CALLED: attempt {k} exited {rc} after the panel may have "
                "spent; this run dir will not pay again (use a new run dir). "
                f"stderr {str(rec.get('stderr', ''))[-300:]!r}"
            )
        k += 1
    backend = type(redteam).__name__
    rd.write("red_team", _intent_path(k), _intent(req.digest(), backend, attempt=k))
    raw = redteam.consult_raw(req)
    out_rel, rec_rel = _attempt_paths(k)
    rd.write("red_team", out_rel, raw.stdout)
    rd.write(
        "red_team",
        rec_rel,
        _canon(
            {
                "attempt": k,
                "returncode": raw.returncode,
                "stderr": raw.stderr,
                "stdout_sha256": _sha_text(raw.stdout),
                "request_digest": req.digest(),
                "backend": backend,
            }
        ),
    )
    if raw.returncode != 0:
        raise PanelError(
            f"panel shim exited {raw.returncode} (attempt {k}, recorded): "
            f"{raw.stdout[:500]!r} stderr {raw.stderr[-500:]!r}"
        )
    return raw.stdout


def _derive(rd: RunDir, rel: str, text: str) -> str:
    """Write a file derived from the recorded panel stdout, once. On a resume a manifested
    file is left to :func:`_preflight_raw` (which checks the disk against the manifest);
    a manifest row that is not this text, or a file on disk with no manifest row, is
    ``RAW_TAMPERED``."""
    sha = _sha_text(text)
    recorded = rd.recorded_sha(rel)
    if recorded is not None:
        if recorded != sha:
            raise AdjudicationRefused("RAW_TAMPERED", f"{rel}: manifest sha is not the derivation")
        return sha
    if rd.exists(rel):
        raise AdjudicationRefused("RAW_TAMPERED", f"{rel} is on disk but not in the manifest")
    return rd.write("red_team", rel, text)


def _kill_query_reasons(validated: Sequence[_Spec], stage: str = "kill_query") -> dict[str, int]:
    """Each stop code at ``stage`` (default the kill query) with its count, sorted by code."""
    codes = [str(s.reason) for s in validated if s.stage == stage]
    return {c: codes.count(c) for c in sorted(set(codes))}


def _fmt_c(x: float | None) -> str:
    return "NA" if x is None else f"{x:.4f}c"


def _train_lines(train_checks: Mapping[str, Mapping[str, Any]], run_date: date) -> list[str]:
    """report.md's per-spec TRAIN check: both population pairs, R_train and the cap, the
    n_for_target power floor, and the report-only reach line."""
    lines = ["", "## TRAIN check: population gate, R_train and the cap", ""]
    if not train_checks:
        return [*lines, "No spec reached the TRAIN check."]
    lines.append(
        "R_train is the harness's own estimate (hunt.train_estimate: net cents per settled "
        f"contract), computed only on a matched population; cap = min({hs.TARGET_CAP_C:g}, "
        "0.5 x R_train). DRY: no alpha spent."
    )
    for sid, c in train_checks.items():
        verdict = c["code"] or "PASS"
        lines.append(f"- {sid} {c['name']}: {verdict}")
        lines.append(
            f"  - population: rule fills rows={c['rule_rows']}, clusters={c['rule_clusters']}; "
            f"kill query {ROWS_COLUMN}={c['kill_rows']}, {UNITS_COLUMN}={c['kill_units']}"
        )
        lines.append(f"  - R_train={_fmt_c(c['r_train'])}; cap={_fmt_c(c['cap_c'])}")
        target, cap = c["target_effect_c"], c["cap_c"]
        if cap is not None:
            verdict = f"REFUSED {TARGET_ABOVE_CAP}" if c["code"] == TARGET_ABOVE_CAP else "within"
            lines.append(
                f"  - target_effect_c={target!r} vs cap={_fmt_c(cap)} (R_train="
                f"{_fmt_c(c['r_train'])}): {verdict} (freeze refuses a target above the cap)"
            )
        lines.append(f"  - {c['detail']}")
        floor = c["power_floor"]
        verdict = f"REFUSED {floor['code']}" if floor["code"] else "PASS"
        lines.append(
            f"  - n_for_target floor (one-sided, power {FLOOR_POWER:.2f}, each decidable "
            f"row at its own alpha): {verdict}: {floor['detail']}"
        )
        lines.append(
            "  - " + reach_line(floor["rows"], c["rule_clusters"], c["train_days"], run_date)
        )
        cal = c["calendar"]
        if not cal["checked"]:
            lines.append(f"  - {cal['detail']}; deadline {cal['deadline'] or 'none'}")
        else:
            verdict = f"REFUSED {cal['code']}" if cal["code"] else "PASS"
            lines.append(
                f"  - calendar (gates {CALENDAR_INFEASIBLE}; the SMALLEST decidable "
                f"n_for_target, where the reach line above reports the largest): {verdict}: "
                f"{cal['detail']}"
            )
    return lines


def _summary(
    specs: Sequence[_Spec],
    validated: Sequence[_Spec],
    to_panel: Sequence[_Spec],
    batch_refusal: Sequence[str],
    adj: Mapping[str, Any] | None,
) -> dict[str, Any]:
    return {
        "generated": len(specs),
        "batch_refusal": list(batch_refusal),
        "refused": len(specs) - len(validated),
        "killed_by_query": sum(1 for s in validated if s.stage == "kill_query"),
        "kill_query_reasons": _kill_query_reasons(validated),
        "stopped_at_train_check": sum(1 for s in validated if s.stage == TRAIN_STAGE),
        "train_check_reasons": _kill_query_reasons(validated, TRAIN_STAGE),
        "redteam_called": adj is not None,
        "killed_by_objection": sum(1 for s in to_panel if s.stage == "adjudicate"),
        "confirmed": adj["confirmed"] if adj else 0,
        "refuted": adj["refuted"] if adj else 0,
        "other": adj["other"] if adj else 0,
        "n": adj["n"] if adj else 0,
        "batch_check_passed": bool(adj and adj["batch_check_passed"]),
        "survivors": [s.name for s in specs if s.stage == SURVIVOR_STAGE],
        "panel_quorum_failed": bool(adj and adj["panel_quorum_failed"]),
        "retryable": [s.name for s in specs if s.reason == PANEL_QUORUM_FAILED],
    }


def _run_date(rd: RunDir) -> date:
    """The cycle's run date (UTC): the day ``run.json``, the cycle's first write-once
    record, was manifested. Read back from the manifest, so a resume renders the same
    report bytes whatever day it resumes on."""
    rows = [r for r in rd.manifest() if r.get("path") == "run.json"]
    if len(rows) != 1:
        raise RunDirIntegrityError("RUN_JSON_UNMANIFESTED", f"{len(rows)} run.json rows")
    return date.fromisoformat(str(rows[0]["written_at_utc"])[:10])


def _report(
    info: Mapping[str, Any],
    specs: Sequence[_Spec],
    validated: Sequence[_Spec],
    to_panel: Sequence[_Spec],
    batch_refusal: Sequence[str],
    adj: Mapping[str, Any] | None,
    summary: Mapping[str, Any],
    train_checks: Mapping[str, Mapping[str, Any]],
    run_date: date,
) -> str:
    n = len(specs)
    lines = [
        f"# Hunt cycle {info['run_id']} (DRY)",
        "",
        f"- Domain: {info['domain']}; week: {info['week']}",
        f"- Packet content_sha256: {info['packet_content_sha256']}",
        f"- Generator model: {info['generator_model']}; adjudicator model: "
        f"{info['adjudicator_model']}; panel effort: {info['reasoning_effort']}",
        "- DRY: no alpha spent; nothing written to research_verdicts. Graveyard rows are in "
        "graveyard.jsonl (outcome NON_PASS + the stage reached; dry survivors are not "
        "graveyard rows; a fingerprint is buried only when a kill query or a CONFIRMED "
        "objection falsified the trade).",
        "",
        "## Stages (X of N)",
        "",
        f"- Generated: {n} specs",
    ]
    lines += [f"- Batch refusal: {p}" for p in batch_refusal]
    lines += [
        f"- Refused at validation: {n - len(validated)} of {n}",
        f"- Killed by their own kill query: {summary['killed_by_query']} of {len(validated)}",
    ]
    lines += [
        f"  - {code}: {k} of {len(validated)}" for code, k in summary["kill_query_reasons"].items()
    ]
    n_checked = len(train_checks)
    lines.append(
        f"- Stopped at the TRAIN check (population gate, R_train): "
        f"{summary['stopped_at_train_check']} of {n_checked}"
    )
    lines += [
        f"  - {code}: {k} of {n_checked}" for code, k in summary["train_check_reasons"].items()
    ]
    if adj is None:
        lines.append(
            f"- Red team: not called ({len(to_panel)} specs survived the kill queries and the "
            "TRAIN check)"
        )
    else:
        legs = adj["legs"]
        counts = ", ".join(f"{k} {v}" for k, v in adj["status_counts"].items())
        lines.append(
            f"- Red team: {len(to_panel)} specs; parseable legs {adj['parseable_legs']} of "
            f"{len(legs)} (needs {adj['min_parseable_legs']}); "
            f"{adj['n_objections']} objections ({counts or 'none'})"
        )
        if adj["panel_quorum_failed"]:
            lines.append(
                f"- Red team: PANEL_QUORUM_FAILED (panel outage, not a verdict): "
                f"{len(to_panel)} of {len(to_panel)} specs unjudged and retryable in a new "
                "run dir; none is a graveyard row"
            )
    lines += [
        f"- Killed by a CONFIRMED objection: {summary['killed_by_objection']} of {len(to_panel)}",
        "- Survived (DRY; no alpha spent, nothing written to research_verdicts): "
        f"{len(summary['survivors'])} of {n}",
        "",
        "## Adjudication",
        "",
    ]
    if adj is None:
        lines.append("Adjudication: not run")
    elif adj["panel_quorum_failed"]:
        lines.append(
            f"Adjudication: not run (PANEL_QUORUM_FAILED: parseable legs "
            f"{adj['parseable_legs']} of {len(adj['legs'])})"
        )
        lines.append("Batch check (>= 1 REFUTED; informational, does not block): FAIL")
    else:
        lines.append(f"Adjudication: {adj['summary_line']}")
        check = "PASS" if adj["batch_check_passed"] else "FAIL"
        lines.append(f"Batch check (>= 1 REFUTED; informational, does not block): {check}")
        for oid, r in adj["rulings"].items():
            down = ""
            if r["downgraded"]:
                down = f" (downgraded {r['downgraded']}; claimed {r['claimed']})"
            lines.append(f"- {oid} {r['spec']} {r['reason_code']}: {r['label']}{down}")
    lines += _train_lines(train_checks, run_date)
    lines += ["", "## Specs", ""]
    for s in specs:
        reason = f" {s.reason}" if s.reason else ""
        lines.append(f"- {s.sid} {s.name}: {s.stage}{reason}")
        lines += [f"  - {p}" for p in s.problems]
        if s.detail and s.stage != "spec_validate":
            lines.append(f"  - {s.detail}")
    return "\n".join(lines) + "\n"
