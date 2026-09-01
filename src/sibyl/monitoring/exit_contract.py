"""The detector exit contract, and the launcher that enforces it (B-1).

Detectors answer two questions with one integer::

    0                    ran clean, detected nothing
    1                    the detector itself broke
    DETECTED_EXIT_CODE   ran to completion AND detected something

systemd calls any non-zero exit ``failed`` unless the unit sets
``SuccessExitStatus``. Permanent unit *files* can carry that; **transient**
units created by ``systemd-run`` inherit nothing. That gap rendered three real
RSI verdicts as crashes — a canary ``HALT``, a ``TERMINAL`` derivation, and (had
it not been caught) a third, because the A7 freeze record's own machine-generated
launch command omitted the property.

**Why 42 and not 2.** Exit 2 is the getopt *usage-error* convention, which makes
it the most crowded code in Unix. Blessing it with ``SuccessExitStatus=2`` would
launder every one of these into "a scientific detection":

===========================  =======================================
producer                     what 2 actually means there
===========================  =======================================
``argparse`` / ``optparse``  bad flag, missing required argument
``click`` / ``typer``        ``UsageError.exit_code`` defaults to 2
CPython itself               unreadable script path; bad interpreter flag
bash                         **parse error — raised before any ERR trap
                             can exist, so it is uncatchable**
bash                         builtin misuse; ``[``/``test`` bad expression
``grep`` ``diff`` ``sed``    error / trouble (getopt convention: any bad
``ls`` ``tar`` ``make``      flag on almost any GNU tool)
``gzip``                     **2 on a mere warning** — a successful
                             compression would read as a detection
``pytest``                   interrupted
===========================  =======================================

42 is unused across this repo and unassigned by any convention we depend on, so
the collision class disappears instead of being policed by a lint that aliasing
defeats. Adopted from panel round F2, 2026-08-23 (7/7 legs rejected both a
blanket ``SuccessExitStatus=2`` and a comment-declared contract).

**What blessing an exit code does NOT buy you — re-measured on gmk, systemd
257.13, 2026-08-25.** ``SuccessExitStatus`` flips ``Result`` to ``success`` and
*preserves* the reported status::

    exit 42 + SuccessExitStatus=42  ->  Result=success   ExecMainStatus=42
    exit  0 + SuccessExitStatus=42  ->  Result=success   ExecMainStatus=0
    exit 42 + no bless              ->  Result=exit-code ExecMainStatus=42
    exit  2 + SuccessExitStatus=2   ->  Result=success   ExecMainStatus=2   <- the collision

.. warning::

   An earlier version of this block claimed the blessed code **collapsed to
   0**, making "clean" and "detected" byte-identical. That was wrong, and the
   error was in the instrument, not systemd. **Two** mechanisms produce the
   ``0/0`` artifact, and a plain ``systemd-run`` transient hits both — which is
   why the wrong table looked self-consistent:

   * **Before exit.** ``systemd-run`` defaults to ``Type=simple``, which reports
     ``ActiveState=active`` the instant the process is *forked*. Polling
     ``ActiveState`` and then reading ``ExecMainStatus`` reads an unset field.
   * **After exit.** A transient without ``RemainAfterExit=yes`` goes inactive
     and is unloaded, and ``systemctl show`` on an unloaded unit answers with
     *defaults* — which also render as ``0/0``.

   Replayed on gmk: a ``Type=simple`` unit running ``sleep 3; exit 42`` under
   ``SuccessExitStatus=42`` reads ``0/0`` at first-active **and** ``0/0`` after
   it has really exited. The 42 is visible only with ``Type=oneshot`` +
   ``RemainAfterExit=yes``. Anything reasoning from "the exit status cannot
   carry a verdict" inherited a measurement artifact.

So the status is genuinely distinguishable — the pair
``(Result, ExecMainStatus)`` encodes all three states: ``success|0`` clean,
``success|42`` detected, ``exit-code|N`` broken. The earlier claim that *no*
``SuccessExitStatus`` value could carry a three-state verdict is retired in full,
conclusion as well as premise.

What remains true is narrower, and is why the artifact is still the channel:

1. **Nothing surfaces it.** ``decision_support.py`` enumerates from
   ``list-units --failed``; a blessed unit whose ``Result`` is ``success`` never
   appears there. systemd itself offers ``OnFailure=`` and no ``OnSuccess=``.
2. **Nothing persists it** *on the production launch path*. Plain
   ``systemd-run`` — no ``RemainAfterExit``, no client pinning — loses the
   property to unit GC, as the replay above shows. (With
   ``RemainAfterExit=yes`` it survives, at the cost of explicit cleanup.)
3. **Nothing elaborates it.** This contract assigns every detection the single
   value 42, so the integer carries a detection *bit*. Additional codes could
   encode a small taxonomy, but never the evidence or payload.

B-7 is therefore the *durable, payload-bearing* channel — not the only
conceivable one. An ``ExecStopPost=`` hook reading ``$EXIT_STATUS`` /
``$SERVICE_RESULT`` fires before GC and is a real alternative for the detection
bit alone.

The last row is why this module uses 42 rather than 2. Exit 2 is the getopt
usage-error convention, so blessing it hides real misuse. Measured on gmk rather
than argued, one row per failure this repo can actually produce::

    argparse missing-required   bless 42 -> exit-code|2     bless 2 -> success|2
    bash parse error            bless 42 -> exit-code|2     bless 2 -> success|2
    missing interpreter         bless 42 -> exit-code|127   (127, not 2)

Under ``SuccessExitStatus=2`` both genuine usage errors read as ``success``.
Under 42 they stay at ``Result=exit-code``, where they still alarm. Produced by
``scripts/systemd_exit_contract_null_battery.sh``, which must be run on real
systemd — none of this can be established from unit tests.

What this module therefore does and does not give you:

* **Does**: a detection is no longer reported as a *crash*, and the exit-2
  collision class above disappears. Both are the actual defects that cost three
  RSI verdicts.
* **Does NOT**: let systemd distinguish a detection from a clean run. That is
  not a limitation of the choice of 42 — no ``SuccessExitStatus`` value can do
  it. **The verdict must be read from the detector's artifact or its journal
  output, never from the unit's exit status.**

**Migration.** A launch whose detector still exits 2 fails CLOSED: systemd
expects 42, sees 2, marks the unit failed. That is the safe direction — a missed
migration is loud and costs a red dashboard, never a laundered verdict.

**A7 exemption.** The in-flight A7 lineage pins ``driver_sha256`` in its freeze
record and refuses on drift, so its detectors cannot be remapped until the
experiment seals. Those launches pass ``legacy_detected_code=2`` explicitly; the
exemption is therefore visible in the argv and greppable, never a default.
"""

from __future__ import annotations

import shlex
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

#: Exit status meaning "ran to completion AND detected something".
DETECTED_EXIT_CODE = 42

#: Exit status meaning "the detector itself broke". Reachable only deliberately
#: (``trap 'exit 1' ERR`` in bash; the argparse override in Python).
BROKEN_EXIT_CODE = 1


def build_launch_argv(
    *,
    unit: str,
    command: Sequence[str],
    extra_args: Sequence[str] = (),
    legacy_detected_code: int | None = None,
) -> list[str]:
    """Build the ``systemd-run`` argv for a detector, exit contract attached.

    ``extra_args`` are additional systemd-run options — working directory,
    ``EnvironmentFile``, ``--setenv`` — placed before the command. Real launches
    need them; without support here a caller falls back to hand-written
    literals, which is exactly how the A7 record lost its exit contract.

    ``legacy_detected_code`` overrides :data:`DETECTED_EXIT_CODE` for a lineage
    that cannot be remapped yet (the A7 exemption above). There is deliberately
    no ambient default: an exemption must be written at the call site, so it is
    visible in the recorded launch command and greppable across the repo.

    :raises ValueError: if ``extra_args`` carries its own ``SuccessExitStatus``.
        Two sources for one property is how the guarantee gets silently
        overridden; say it once, here.
    """
    if legacy_detected_code is not None:
        if legacy_detected_code in (0, BROKEN_EXIT_CODE):
            raise ValueError(
                f"legacy_detected_code={legacy_detected_code} is reserved "
                f"(0=clean, {BROKEN_EXIT_CODE}=broke). Blessing it would declare a "
                "clean run or a CRASH to be a detection — the ipc-staleness bug."
            )
        if not 0 < legacy_detected_code < 126:
            raise ValueError(
                f"legacy_detected_code={legacy_detected_code} is not a usable exit "
                "status (126/127 are shell exec failures, 128+n are signals)."
            )
    smuggled = [a for a in extra_args if "SuccessExitStatus" in a]
    if smuggled:
        raise ValueError(
            f"extra_args must not set SuccessExitStatus (got {smuggled!r}) — the "
            "exit contract is owned by this function. Use legacy_detected_code "
            "for a lineage that cannot be remapped yet."
        )
    detected = DETECTED_EXIT_CODE if legacy_detected_code is None else legacy_detected_code
    return [
        "systemd-run",
        "--user",
        f"--unit={unit}",
        f"--property=SuccessExitStatus={detected}",
        *extra_args,
        # `--` terminates systemd-run's own options. Without it a command whose
        # first token starts with `-` is parsed as a systemd-run option and can
        # silently override the contract (e.g. command=["--wait", ...]).
        "--",
        *command,
    ]


@dataclass(frozen=True)
class LaunchFinding:
    """One launch site that does not carry the exit contract."""

    source: str
    line: int
    message: str


#: Options only a real ``systemd-run`` invocation carries. Requiring one of
#: these is what separates a command from narrative prose — see
#: ``_launch_sites``.
_SYSTEMD_RUN_OPTIONS = (
    "--unit=",
    "--user",
    "--system",
    "--scope",
    "--property=",
    "--setenv=",
    "--working-directory=",
    "--description=",
    "--service-type=",
    "--on-calendar=",
    "--remain-after-exit",
    "--collect",
    "--pipe",
    "--wait",
    "--uid=",
    "--gid=",
)

#: Explicit opt-out for a transient unit that is NOT a detector — a trainer, a
#: deploy step, a one-shot maintenance job. Those correctly use plain
#: 0/non-zero semantics and must NOT carry ``SuccessExitStatus``; demanding it
#: everywhere would be the mirror of the bug this module exists to fix. The
#: marker goes on the line immediately above the launch, so a launch always
#: makes a VISIBLE choice and silence remains the only defect.
NO_CONTRACT_MARKER = "sibyl: no-exit-contract"


#: Tokens that may legitimately precede ``systemd-run`` on a command line.
#: Panel F3 (4/7 legs, CRITICAL): a first-token-only rule misses every one of
#: these, and a missed launch site is exactly how the A7 record shipped
#: unprotected. False negatives are the dangerous direction.
_LAUNCH_PREFIX_TOKENS = frozenset({"$", "#", "sudo", "env", "nohup", "time", "exec", "-u"})

#: systemd-run options whose value is a SEPARATE token (``-p X`` not ``-p=X``).
#: Needed so the option/command boundary is found correctly — otherwise
#: ``systemd-run -p SuccessExitStatus=42 /bin/d`` reads its own value as the
#: command and the contract lands on the wrong side of the boundary.
_VALUE_TAKING_OPTIONS = frozenset(
    {
        "-p",
        "--property",
        "-u",
        "--unit",
        "-E",
        "--setenv",
        "-d",
        "--description",
        "--service-type",
        "--working-directory",
        "--uid",
        "--gid",
        "--nice",
        "--slice",
        "--machine",
        "-M",
        "--on-calendar",
        "--timer-property",
    }
)

#: Waiver for a lineage that cannot be remapped yet, on the line above the
#: launch. Without it, only DETECTED_EXIT_CODE satisfies the lint — a bare
#: ``SuccessExitStatus=2`` would otherwise quietly restore the blanket design
#: panel F2 rejected 7/7.
LEGACY_WAIVER_MARKER = "sibyl: exit-contract-legacy"

#: A recorded launch that is HISTORY — a signed artifact whose command has since
#: been superseded, where the executed command differed and that difference is
#: documented alongside. Lets a signed block stay byte-identical instead of being
#: rewritten, while keeping the lint's output actionable: a control that fires
#: forever on an accepted case trains the reader to ignore it.
SUPERSEDED_MARKER = "sibyl: exit-contract-superseded"

#: How many lines above a launch a marker may sit. Two, not one, so a marker can
#: clear a fenced-code delimiter in a document — and not more, so one marker
#: cannot silence a whole file.
_MARKER_LOOKBACK = 2


def _starts_a_launch(stripped: str) -> bool:
    """Is this line a systemd-run COMMAND (not prose that names the tool)?

    ``systemd-run`` must appear after only recognised prefix tokens — a shell
    prompt, ``sudo``, ``env FOO=1``, ``nohup``. Anything else before it means
    the word is embedded in a sentence.
    """
    for tok in stripped.split():
        if tok == "systemd-run":
            return True
        if tok in _LAUNCH_PREFIX_TOKENS or "=" in tok:
            continue  # prompt / sudo / env / VAR=value
        return False
    return False


def _is_continuation(line: str) -> bool:
    """True only for an ODD number of trailing backslashes.

    ``foo \\`` is a literal backslash, not a continuation. Treating it as one
    lets the joiner swallow the next line — and if that line happens to carry a
    ``SuccessExitStatus``, a protected NEIGHBOUR silently clears an unprotected
    launch (panel F3, Gemini #5 / GLM H3).
    """
    return (len(line) - len(line.rstrip("\\"))) % 2 == 1


def _launch_sites(text: str) -> Iterator[tuple[int, str]]:
    """Yield ``(1-based line, joined command)`` for each systemd-run invocation.

    A launch site is a line whose command token is ``systemd-run`` **and** whose
    joined command carries at least one real systemd-run option. The second half
    was learned from live data: markdown reflow put "...which for a /
    systemd-run unit means re-running the command..." at column 0 in
    ``docs/SESSION_LOG.md``, and a first-token rule read that sentence as a
    launch. Flagging prose trains the reader to ignore the lint.

    A continuation line that itself begins a new ``systemd-run`` ends the join
    and starts a fresh site. Shell would treat it as one command, but in a
    document a stray trailing backslash is far likelier than a deliberate
    two-launch continuation — and reporting two sites errs toward the safe
    direction (panel F3, GLM H4).
    """
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        if _starts_a_launch(lines[i].strip()):
            start = i
            parts: list[str] = []
            while i < len(lines):
                cur = lines[i].rstrip()
                parts.append(cur.rstrip("\\").strip())
                if not _is_continuation(cur):
                    break
                if i + 1 < len(lines) and _starts_a_launch(lines[i + 1].strip()):
                    break  # a new launch, not this one's continuation
                i += 1
            command = " ".join(parts)
            if any(opt in command for opt in _SYSTEMD_RUN_OPTIONS):
                yield start + 1, command
        i += 1


def _contract_value(command: str) -> str | None:
    """Return the ``SuccessExitStatus`` value set as a systemd-run OPTION.

    ``None`` when the property is absent, malformed, or appears after the
    option/command boundary — where it is an argument to the DETECTOR and
    systemd never sees it. A substring search cannot tell those apart, which is
    how ``--property=SuccessExitStatus=1`` (a crash blessed as success),
    a trailing ``# TODO: add SuccessExitStatus`` comment, and
    ``/bin/echo "SuccessExitStatus=42"`` all satisfied the old check
    (panel F3, CRITICAL, 4/7 legs).
    """
    try:
        tokens = shlex.split(command, comments=True)
    except ValueError:
        return None  # unbalanced quotes — unparseable is not protected
    if "systemd-run" not in tokens:
        return None
    tokens = tokens[tokens.index("systemd-run") + 1 :]

    value: str | None = None
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            break  # explicit end of options
        if not tok.startswith("-"):
            break  # first non-option token is the command
        payload = None
        if tok in _VALUE_TAKING_OPTIONS and idx + 1 < len(tokens):
            payload = tokens[idx + 1]
            idx += 1
        elif "=" in tok:
            payload = tok.split("=", 1)[1]
        if payload and payload.startswith("SuccessExitStatus="):
            value = payload.split("=", 1)[1]  # last assignment wins, as systemd does
        idx += 1
    return value


def lint_launch_text(text: str, *, source: str) -> list[LaunchFinding]:
    """Flag ``systemd-run`` launch sites in *text* that lack a valid contract.

    Runs over **generated artifacts as well as source** — freeze records, plans,
    runbooks. The A7 freeze record was machine-generated, panel-reviewed and
    operator-signed, and its recorded launch command still omitted
    ``SuccessExitStatus``; it was then executed as signed. A lint that only sees
    committed source would have been too late, because the artifact IS the
    launch site (panel F2, Kimi amendment 3).

    A launch is accepted only if it sets ``SuccessExitStatus`` to
    :data:`DETECTED_EXIT_CODE` as a systemd-run OPTION, or is declared with
    :data:`NO_CONTRACT_MARKER` (not a detector) or :data:`LEGACY_WAIVER_MARKER`
    (a lineage that cannot be remapped yet) on the line directly above. Presence
    of the string is not enough: ``SuccessExitStatus=1`` blesses a CRASH.
    """
    lines = text.splitlines()
    findings: list[LaunchFinding] = []
    for line, command in _launch_sites(text):
        lo = max(0, line - 1 - _MARKER_LOOKBACK)
        preceding = "\n".join(lines[lo : line - 1])
        # Explicit declarations. Scoped to a couple of lines so one marker
        # cannot silence a whole file.
        if NO_CONTRACT_MARKER in preceding or SUPERSEDED_MARKER in preceding:
            continue
        prev = preceding

        value = _contract_value(command)
        if value is not None:
            if value == str(DETECTED_EXIT_CODE):
                continue
            if LEGACY_WAIVER_MARKER in prev and value.isdigit():
                code = int(value)
                if code not in (0, BROKEN_EXIT_CODE) and 0 < code < 126:
                    continue
            findings.append(
                LaunchFinding(
                    source=source,
                    line=line,
                    message=(
                        f"SuccessExitStatus={value} is not the contract "
                        f"({DETECTED_EXIT_CODE}). A reserved or non-numeric value "
                        "blesses a crash as a detection. For a lineage that cannot "
                        f"be remapped yet, declare '{LEGACY_WAIVER_MARKER}' on the "
                        "line above."
                    ),
                )
            )
            continue

        findings.append(
            LaunchFinding(
                source=source,
                line=line,
                message=(
                    "systemd-run launch omits --property=SuccessExitStatus: a "
                    f"detector exiting {DETECTED_EXIT_CODE} will be rendered as a "
                    "crash. Launch via build_launch_argv, or declare "
                    f"'{NO_CONTRACT_MARKER}' if this is not a detector."
                ),
            )
        )
    return findings


def render_launch_block(
    *,
    unit: str,
    command: Sequence[str],
    extra_args: Sequence[str] = (),
    legacy_detected_code: int | None = None,
) -> str:
    """Render a launch command as a fenced markdown block, contract attached.

    For generators that write launch commands into documents — freeze records,
    runbooks, plans. Use this instead of hand-written string literals so the
    producer and :func:`lint_launch_text` cannot disagree.

    They did disagree once. The A7 freeze record's generator held the command as
    a literal list of strings with no ``SuccessExitStatus``, while asserting in
    its own commit message that the record was "never hand-transcribed". The
    launch was executed as recorded and had to be patched by hand at the
    checkpoint. A rendered block lints clean by construction.
    """
    argv = build_launch_argv(
        unit=unit,
        command=command,
        extra_args=extra_args,
        legacy_detected_code=legacy_detected_code,
    )
    head, tail = argv[0], argv[1:]
    body = f"{head} \\\n" + " \\\n".join(f"  {arg}" for arg in tail)
    # A legacy code satisfies the lint only when the waiver is declared directly
    # above the launch. Emitting the block without it would make the producer
    # write something its own gate rejects — exactly the producer/gate
    # disagreement this function exists to prevent. Caught by the round trip.
    waiver = f"# {LEGACY_WAIVER_MARKER}\n" if legacy_detected_code is not None else ""
    return f"```\n{waiver}{body}\n```\n"
