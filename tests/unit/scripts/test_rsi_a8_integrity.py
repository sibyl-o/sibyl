"""The A8 integrity runner — and the blocker constraints it exists to respect.

The runner answers "was this corpus built as it claims?" while the instrument
itself is DISQUALIFIED and its registration VOID. That is only legitimate if it
cannot be mistaken for a gate result, so the vocabulary constraint (blocker B5)
is tested here as hard as the arithmetic.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import random
from pathlib import Path

import pytest

from sibyl.research.rsi_experiment.a8_constants import A8_CONSTANTS
from sibyl.research.rsi_experiment.a8_gate import check_g3, structural_audits

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "rsi_a8_integrity.py"


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("rsi_a8_integrity", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _corpus(path: Path, *, worlds: int = 6, slots: int = 20, register=None, **defects) -> Path:
    """A structurally VALID corpus in the sealed corpus's row shape, unless a
    defect is requested."""
    rng = random.Random(5)
    rows = []
    for w in range(worlds):
        perm = list(range(slots))
        rng.shuffle(perm)
        for stream in ("f", "a_own", "a_null"):
            if defects.get("drop_stream") == w and stream == "a_null":
                continue
            for s in range(slots):
                rows.append(
                    {
                        "world_block_id": f"w{w}",
                        "stream": stream,
                        "round": 1 if defects.get("reuse_world") != w else s % 2,
                        "block": 0,
                        "slot": s,
                        "status": "gated_scored",
                        "score_s_bits": 0.5,
                        "cell_permutation": perm if stream == "a_null" else None,
                        "model_id": "m2" if defects.get("mixed_model") == w else "m1",
                        "instrument_sha": "sha1",
                    }
                )
    path.write_text("\n".join(json.dumps(r) for r in rows))
    if register is not None:
        register.setattr(
            _MOD_UNDER_TEST[0],
            "SEALED_CORPUS_SHA256",
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
    return path


def _stub_permutation_record(tool, monkeypatch, *, ok: bool = True):
    """Synthetic corpora have no `collection_provenance.json` and no
    seed-derived permutations, so `permutation_record_audit` cannot bind. It has
    its own tests; here it is stubbed so it does not mask the audit under test."""
    from sibyl.research.rsi_experiment.a8_gate import GateResult

    monkeypatch.setattr(
        tool,
        "permutation_record_audit",
        lambda rows, path: GateResult("permutation_record", ok, "stubbed", {}),
    )


_MOD_UNDER_TEST: list = []


@pytest.fixture(autouse=True)
def _bind(tool):
    _MOD_UNDER_TEST.clear()
    _MOD_UNDER_TEST.append(tool)


# ─────────────────────── blocker B4: the split ───────────────────────


def test_structural_audits_run_against_the_REAL_registration(tmp_path):
    """B4: a check must not require a quantity its registration cannot supply.

    `check_g3` needs `b_worlds`, and no B is registrable for A8 — the identified
    width carries no sample-size term, so `B_WORLDS is None` and the key is
    deliberately absent. That made `check_g3(rows, A8_CONSTANTS)` raise, i.e. it
    could not run against the registration it was written for.
    """
    rows = [json.loads(x) for x in _corpus(tmp_path / "c.jsonl").read_text().splitlines()]
    names = {f.name for f in structural_audits(rows, A8_CONSTANTS)}
    assert "world_count_floor" not in names, "the unregistrable check leaked back in"
    assert {"world_uniqueness", "stream_completeness", "permutation_completeness"} <= names


def test_check_g3_still_raises_on_the_registration_it_cannot_satisfy(tmp_path):
    """UNCHANGED on purpose. Silently dropping the floor check inside `check_g3`
    would hide blocker B4's defect rather than record it."""
    rows = [json.loads(x) for x in _corpus(tmp_path / "c.jsonl").read_text().splitlines()]
    with pytest.raises(KeyError, match="b_worlds"):
        check_g3(rows, A8_CONSTANTS)


# ─────────────────── blocker B5: no gate vocabulary ───────────────────


def test_the_runner_never_prints_gate_vocabulary(tool, tmp_path, monkeypatch, capsys):
    """B5's defect is 'parallel green metrics', not a wrong number.

    Four audits pass freely on a corpus whose instrument is DISQUALIFIED.
    Printing them as PASS would put green lights beside that verdict. The
    findings are SOUND/DEFECT/UNVERIFIABLE precisely so no line of this output
    can be quoted as a gate result.
    """
    tool.main(["prog", str(_corpus(tmp_path / "c.jsonl", register=monkeypatch))])
    out = capsys.readouterr().out
    assert "PASS" not in out and "FAIL" not in out
    assert "NOT a gate verdict" in out


def test_a_clean_corpus_says_SOUND_and_still_says_disqualified(tool, tmp_path, monkeypatch, capsys):
    """Even the all-clear must restate that the instrument is disqualified —
    otherwise a green integrity run reads as a green experiment."""
    _stub_permutation_record(tool, monkeypatch)
    monkeypatch.setattr(tool, "_chain_auditor", lambda _p: lambda rows: None)
    rc = tool.main(["prog", str(_corpus(tmp_path / "c.jsonl", register=monkeypatch))])
    out = capsys.readouterr().out
    assert rc == tool.EXIT_SOUND
    assert "DISQUALIFIED" in out


# ─────────────────── findings are distinguishable ───────────────────


@pytest.mark.parametrize(
    ("defect", "audit"),
    [
        ({"reuse_world": 2}, "world_uniqueness"),
        ({"drop_stream": 3}, "stream_completeness"),
        ({"mixed_model": 1}, "instrument_constancy"),
    ],
)
def test_a_real_defect_is_a_DEFECT_not_merely_unverifiable(
    tool, tmp_path, monkeypatch, capsys, defect, audit
):
    """A corpus built wrongly must be distinguishable from one we could not
    check. Collapsing them is the mistake the recompute script's exit codes
    were split to avoid."""
    _stub_permutation_record(tool, monkeypatch)
    monkeypatch.setattr(tool, "_chain_auditor", lambda _p: lambda rows: None)
    rc = tool.main(["prog", str(_corpus(tmp_path / "c.jsonl", register=monkeypatch, **defect))])
    out = capsys.readouterr().out
    assert rc == tool.EXIT_DEFECT
    assert "DEFECT" in out and audit in out


def test_an_unverifiable_chain_is_NOT_a_defect(tool, tmp_path, monkeypatch, capsys):
    """No auditor supplied means the hashes were not recomputed. That is not
    evidence of a bad chain, and must not be reported as one — but it is also
    not a clean bill of health, so it cannot exit 0."""
    rc = tool.main(["prog", str(_corpus(tmp_path / "c.jsonl", register=monkeypatch))])
    out = capsys.readouterr().out
    assert rc == tool.EXIT_UNVERIFIABLE
    assert "UNVERIFIABLE" in out
    assert "no defect proven" in out


# ─────────────────── blocker B2: no invented floor ───────────────────


def test_the_world_count_is_reported_without_a_verdict(tool, tmp_path, monkeypatch, capsys):
    """B2: a baseline must not be derived from the corpus it is tested against.

    Inventing `b_worlds` from the observed world count would manufacture exactly
    that. The count is a MEASUREMENT with no comparison attached.
    """
    tool.main(["prog", str(_corpus(tmp_path / "c.jsonl", worlds=6, register=monkeypatch))])
    out = capsys.readouterr().out
    assert "MEASURED" in out and "world_count" in out
    assert "floor" in out  # states WHY there is no comparison
    assert "world_count_floor" not in out


# ─────────────────────── provenance + plumbing ───────────────────────


def test_a_corpus_the_constants_do_not_describe_is_refused(tool, tmp_path, capsys):
    """Same guarantee the recompute script makes: measuring an unknown file
    would lend it authority it has not earned."""
    assert tool.main(["prog", str(_corpus(tmp_path / "c.jsonl"))]) == tool.EXIT_WRONG_CORPUS
    assert "NOT the corpus the constants describe" in capsys.readouterr().err


def test_a_missing_corpus_exits_2(tool, tmp_path, capsys):
    assert tool.main(["prog", str(tmp_path / "nope.jsonl")]) == tool.EXIT_NO_CORPUS


def test_a_malformed_corpus_is_TOOL_FAILED(tool, tmp_path, monkeypatch, capsys):
    p = tmp_path / "bad.jsonl"
    p.write_text('{"world_block_id": "w0", NOT JSON\n')
    monkeypatch.setattr(tool, "SEALED_CORPUS_SHA256", hashlib.sha256(p.read_bytes()).hexdigest())
    assert tool.main(["prog", str(p)]) == tool.EXIT_TOOL_FAILED


def test_the_runner_reads_DESIGN_constants_only_not_decision_parameters(tool, tmp_path):
    """B5, at the level of which constants are consumed.

    Reading `A8_CONSTANTS` at all looks like it should trip B5 — the
    registration is VOID. It does not, because `structural_audits` consumes only
    keys describing how the corpus was CONSTRUCTED, never the decision
    parameters whose authority the void registration forfeited. Proven by
    passing a mapping that contains ONLY the design keys: if any decision
    parameter (`bias_budget`, `alpha_pass`, `bar_m`, …) were read, this raises.
    """
    rows = [json.loads(x) for x in _corpus(tmp_path / "c.jsonl").read_text().splitlines()]
    design_only = {k: A8_CONSTANTS[k] for k in tool._DESIGN_KEYS_ONLY}
    findings = structural_audits(rows, design_only)
    assert findings, "the audits did not run against a design-only mapping"
    assert all(f.ok for f in findings if f.name != "fed_history_chain")

    # and the declared list is exhaustive, not aspirational
    for decision_key in ("bias_budget", "alpha_pass", "bar_m", "g2_band", "bias_bound_z"):
        assert decision_key not in tool._DESIGN_KEYS_ONLY


# ────────── panel #2041: findings I had not caught ──────────


def test_a_REFUSING_chain_auditor_is_a_DEFECT_not_unverifiable(tool, tmp_path, monkeypatch, capsys):
    """The inversion the panel found, pinned.

    The real `audit_a7_fed_history` RAISES on a genuine hash mismatch — a
    spliced or edited history — and `structural_audits` renders that as "chain
    audit refused: …". An earlier classifier matched the substring "refused" and
    called it UNVERIFIABLE, so a proven integrity DEFECT would have exited 3
    instead of 1: the exact distinction this runner exists to make, inverted.
    """

    def refusing(rows):
        raise RuntimeError("fed_history_hash mismatch at w3 slot 7")

    _stub_permutation_record(tool, monkeypatch)
    monkeypatch.setattr(tool, "_chain_auditor", lambda _p: refusing)
    rc = tool.main(["prog", str(_corpus(tmp_path / "c.jsonl", register=monkeypatch))])
    out = capsys.readouterr().out
    assert rc == tool.EXIT_DEFECT, "a refused chain audit is a proven defect, not an unknown"
    assert "DEFECT" in out and "fed_history_chain" in out


def test_an_ok_finding_that_declares_itself_unverified_is_not_laundered(tool):
    """The unverifiable marker is checked BEFORE `ok`.

    An auditor that returns ok=True while declaring it could not verify must not
    become SOUND — "innocent until proven guilty" is the wrong default for an
    integrity claim.
    """

    class _F:
        name, ok, detail = "x", True, "NOT VERIFIED"
        measured = {"unverifiable": 1.0}

    assert tool._classify(_F()) == "UNVERIFIABLE"


def test_every_terminal_path_states_the_instrument_is_disqualified(
    tool, tmp_path, monkeypatch, capsys
):
    """Including exit 3 — the path the sealed corpus actually takes, and so the
    one most likely to be quoted. A disclaimer only on paths nobody hits is
    decoration."""
    # exit 3 (no auditor)
    tool.main(["prog", str(_corpus(tmp_path / "a.jsonl", register=monkeypatch))])
    assert "DISQUALIFIED" in capsys.readouterr().out

    # exit 0 (auditor supplied, clean corpus)
    _stub_permutation_record(tool, monkeypatch)
    monkeypatch.setattr(tool, "_chain_auditor", lambda _p: lambda rows: None)
    tool.main(["prog", str(_corpus(tmp_path / "b.jsonl", register=monkeypatch))])
    assert "DISQUALIFIED" in capsys.readouterr().out

    # exit 1 (a real defect)
    tool.main(["prog", str(_corpus(tmp_path / "c.jsonl", register=monkeypatch, reuse_world=2))])
    assert "DISQUALIFIED" in capsys.readouterr().out


def test_the_seal_and_the_audit_see_the_SAME_bytes(tool, tmp_path, monkeypatch):
    """TOCTOU. Hashing one read and auditing a second would let the runner print
    'seal verified' about bytes it never audited — a race an integrity tool
    least of all may carry. One `read_bytes`, reused."""
    p = _corpus(tmp_path / "c.jsonl", register=monkeypatch)
    reads = []
    real = Path.read_bytes

    def counting(self, *a, **k):
        if self == p:
            reads.append(1)
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_bytes", counting)
    monkeypatch.setattr(
        Path, "read_text", lambda self, *a, **k: pytest.fail("second read of corpus")
    )
    _stub_permutation_record(tool, monkeypatch)
    monkeypatch.setattr(tool, "_chain_auditor", lambda _p: lambda rows: None)
    tool.main(["prog", str(p)])
    assert len(reads) == 1, f"corpus read {len(reads)} times; seal and audit must share one read"


def test_a_chain_DEFECT_reaches_the_runner_as_a_DEFECT(tool, tmp_path, monkeypatch, capsys):
    """The refusal path, end to end.

    The fed_history nulls were run against `audit_a7_fed_history` DIRECTLY. This
    pins that a refusal actually becomes a DEFECT line and a nonzero exit
    through the runner, rather than an ugly traceback or an UNVERIFIABLE.
    """
    from sibyl.research.rsi_experiment.a7_collector import InstrumentRefusal

    def refusing(rows):
        raise InstrumentRefusal("round 0: fed_history_hash mismatch at unit 3")

    _stub_permutation_record(tool, monkeypatch)
    monkeypatch.setattr(tool, "_chain_auditor", lambda _p: refusing)
    rc = tool.main(["prog", str(_corpus(tmp_path / "c.jsonl", register=monkeypatch))])
    out = capsys.readouterr().out
    assert rc == tool.EXIT_DEFECT
    assert "DEFECT" in out and "fed_history_chain" in out
    assert "DISQUALIFIED" in out
