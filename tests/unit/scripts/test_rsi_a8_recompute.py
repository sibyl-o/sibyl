"""The recompute tool's own correctness — its exit codes ARE the contract.

This script exists because a recorded measurement disagreed with the code that
supposedly produced it (#2024). A verification tool whose own behaviour is
unverified would be the same defect one level up, so each exit path is pinned
here, including the two that must NOT be confused: "measured and stale" (1) and
"never measured at all" (3).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import random
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "rsi_a8_recompute.py"


def _load():
    spec = importlib.util.spec_from_file_location("rsi_a8_recompute", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def tool():
    return _load()


def _corpus(
    path: Path,
    *,
    worlds: int = 40,
    u: float = 0.10,
    n: int = 30,
    drop_null=(),
    register: tuple = (),
) -> Path:
    """A synthetic ledger in the sealed corpus's row shape.

    ``register=(tool, monkeypatch)`` points ``SEALED_CORPUS_SHA256`` at this
    file, so the tool treats it as the corpus the constants describe. Without
    it the tool refuses to render a staleness verdict (EXIT_WRONG_CORPUS) —
    correctly, since comparing a recompute of one corpus against a constant
    measured on another answers no question.
    """
    rng = random.Random(11)
    rows = []
    for w in range(worlds):
        wid = f"w{w}"
        for stream, p in (("a_own", 0.6), ("a_null", 0.107)):
            if stream == "a_null" and wid in drop_null:
                continue  # world is MISSING a contrast stream entirely
            for _ in range(n):
                miss = rng.random() < u
                rows.append(
                    {
                        "world_block_id": wid,
                        "stream": stream,
                        "status": "error" if miss else "gated_scored",
                        "score_s_bits": None if miss else (1.0 if rng.random() < p else -1.0),
                    }
                )
    path.write_text("\n".join(json.dumps(r) for r in rows))
    if register:
        tool_mod, mp = register
        mp.setattr(tool_mod, "SEALED_CORPUS_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    return path


def test_missing_corpus_exits_2(tool, tmp_path, capsys):
    assert tool.main(["prog", str(tmp_path / "nope.jsonl")]) == 2
    assert "not found" in capsys.readouterr().err


def test_a_stale_constant_exits_1(tool, tmp_path, monkeypatch, capsys):
    """The real corpus disagrees with the recorded constant; so must a synthetic
    one whose bound is nowhere near it."""
    p = _corpus(tmp_path / "c.jsonl", register=(tool, monkeypatch))
    assert tool.main(["prog", str(p)]) == 1
    assert "STALE" in capsys.readouterr().out


def test_agreement_exits_0(tool, tmp_path, monkeypatch, capsys):
    """Pin the SUCCESS path too — a checker that can only ever fail is not a
    checker. Point the constant at whatever this corpus actually measures."""
    p = _corpus(tmp_path / "c.jsonl", register=(tool, monkeypatch))
    tool.main(["prog", str(p)])
    line = [x for x in capsys.readouterr().out.splitlines() if "recomputed" in x][-1]
    actual = float(line.split()[1])
    monkeypatch.setattr(tool, "SHARP_BOUND_MEASURED", actual)
    assert tool.main(["prog", str(p)]) == 0
    assert "agrees" in capsys.readouterr().out


def test_gate_failing_closed_exits_3_not_1(tool, tmp_path, capsys):
    """A world missing a contrast stream is a STRUCTURAL defect: there is no
    measurement at all. Reporting that as 1 would say "we measured, and it was
    stale" about a run that measured nothing."""
    p = _corpus(tmp_path / "c.jsonl", drop_null=("w3",))
    assert tool.main(["prog", str(p)]) == 3
    out = capsys.readouterr().out
    assert "NO measurement" in out
    assert "STALE" not in out


def test_the_script_passes_ONLY_the_registration(tool, monkeypatch, tmp_path):
    """The script must not re-supply the bootstrap parameters at the call site.

    Until #2031 it had to: `check_g1_bias` took n_boot/seed from its own keyword
    defaults, so the script spelled them out from A8_CONSTANTS. That made the
    registration binding at that ONE call site while every other caller silently
    got the defaults — and an earlier version of THIS test asserted the
    workaround, so it broke (KeyError: 'seed') the moment the workaround was
    correctly removed.

    The contract now is the opposite: the script passes the mapping and NOTHING
    else, so it reads the registration through the code under audit. Re-adding a
    kwarg here would be a bypass of a pre-registered gate.
    """
    seen: dict[str, object] = {}
    real = tool.check_g1_bias

    def spy(rows, constants, **kw):
        seen["kwargs"] = kw
        seen["constants"] = constants
        return real(rows, constants, **kw)

    monkeypatch.setattr(tool, "check_g1_bias", spy)
    tool.main(["prog", str(_corpus(tmp_path / "c.jsonl", register=(tool, monkeypatch)))])

    assert seen["kwargs"] == {}, "the script must not override the registration"
    assert seen["constants"] is tool.A8_CONSTANTS


def test_the_result_reports_the_registered_pair_that_actually_ran(tool, monkeypatch, tmp_path):
    """A call site can lie about the parameters — this module's own script used
    to. A resolved value in the result cannot."""
    captured: dict[str, object] = {}
    real = tool.check_g1_bias

    def spy(rows, constants, **kw):
        res = real(rows, constants, **kw)
        captured["measured"] = res.measured
        return res

    monkeypatch.setattr(tool, "check_g1_bias", spy)
    tool.main(["prog", str(_corpus(tmp_path / "c.jsonl", register=(tool, monkeypatch)))])

    m = captured["measured"]
    assert m["resolved_n_boot"] == tool.A8_CONSTANTS["bootstrap_draws"]
    assert m["resolved_seed"] == tool.A8_CONSTANTS["bootstrap_seed"]


# --- panel #2029: findings I had not caught -------------------------------


def test_a_non_finite_bound_is_NO_MEASUREMENT_not_agreement(tool, tmp_path, monkeypatch, capsys):
    """`abs(nan - x) > TOL` is FALSE, so an unguarded comparison prints "the
    constant agrees" and exits 0 on a bound that was never computed.

    This is the same NaN fail-open the project fixed in the DSR promotion gate,
    reappearing in the tool built to verify that work. Every guard written with
    `>` or `<` is blind to NaN.
    """
    p = _corpus(tmp_path / "c.jsonl")
    real = tool.check_g1_bias

    def nan_bound(rows, constants, **kw):
        res = real(rows, constants, **kw)
        res.measured["worst_bound"] = float("nan")
        return res

    monkeypatch.setattr(tool, "check_g1_bias", nan_bound)
    assert tool.main(["prog", str(p)]) == tool.EXIT_NO_MEASUREMENT
    out = capsys.readouterr().out
    assert "NON-FINITE" in out
    assert "agrees" not in out


def test_a_malformed_corpus_is_TOOL_FAILED_not_a_finding(tool, tmp_path, capsys):
    """An uncaught exception exits 1 in Python — the same code as STALE. A
    crash must never be readable as a scientific result about the constant."""
    p = tmp_path / "bad.jsonl"
    p.write_text('{"world_block_id": "w0", NOT JSON\n')
    assert tool.main(["prog", str(p)]) == tool.EXIT_TOOL_FAILED
    assert "tool failed" in capsys.readouterr().err


def test_a_tampered_corpus_is_REFUSED_not_measured(tool, tmp_path, capsys):
    """Provenance is the entire premise: a number recomputed from an unknown
    file would carry exactly the false authority this script strips from the
    constant. The seal is checked here, not left to the operator."""
    p = _corpus(tmp_path / "c.jsonl")
    (tmp_path / "outcome.json").write_text(json.dumps({"detail": "seal=" + "0" * 64}))
    assert tool.main(["prog", str(p)]) == tool.EXIT_SEAL_MISMATCH
    assert "SEAL MISMATCH" in capsys.readouterr().out


def test_a_matching_seal_verifies_and_proceeds(tool, tmp_path, monkeypatch, capsys):
    """The control: seal checking must not refuse a corpus that IS sealed."""
    p = _corpus(tmp_path / "c.jsonl", register=(tool, monkeypatch))
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    (tmp_path / "outcome.json").write_text(json.dumps({"detail": f"seal={digest}"}))
    assert tool.main(["prog", str(p)]) == tool.EXIT_STALE  # proceeds to measure
    assert "seal verified" in capsys.readouterr().out


@pytest.mark.parametrize(
    "outcome_text",
    [
        None,  # no outcome.json at all
        '{"outcome": "terminal", "at": "2026-08-26T16:22:50Z"}',  # present, but no seal=
        "{not json",  # present and unreadable
    ],
    ids=["absent", "no_seal_field", "unreadable"],
)
def test_no_recorded_seal_is_not_the_same_as_seal_verified(
    tool, tmp_path, monkeypatch, capsys, outcome_text
):
    """Three-valued on purpose: absence of a seal must never read as a pass.

    All THREE ways a seal can be unavailable are covered. An earlier version of
    this test wrote no ``outcome.json``, so it only ever exercised the
    file-absent branch — mutation testing caught it passing while the
    ``records no seal=`` branch was rewritten to claim "verified".
    """
    p = _corpus(tmp_path / "c.jsonl", register=(tool, monkeypatch))
    if outcome_text is not None:
        (tmp_path / "outcome.json").write_text(outcome_text)
    ok, detail = tool.verify_seal(p)
    assert ok is None, f"unavailable seal reported as {ok!r}"
    assert "unverifiable" in detail
    assert tool.main(["prog", str(p)]) == tool.EXIT_STALE  # measures, but says so
    assert "unverifiable" in capsys.readouterr().out


def test_a_corpus_the_constants_do_not_describe_gets_NO_staleness_verdict(tool, tmp_path, capsys):
    """`SEALED_CORPUS_SHA256` must be READ, not merely recorded.

    The seal check proves "this file is what that run sealed". It does NOT prove
    "this is the corpus the constants were measured on" — different guarantees.
    Without this, the recorded hash would be a registered value nothing consumes,
    which is precisely the defect filed as #2031, reintroduced by the very commit
    that records it.
    """
    p = _corpus(tmp_path / "c.jsonl")  # deliberately NOT registered
    assert tool.main(["prog", str(p)]) == tool.EXIT_WRONG_CORPUS
    out = capsys.readouterr().out
    assert "NOT the corpus the constants describe" in out
    assert "STALE" not in out and "agrees" not in out
