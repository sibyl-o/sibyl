"""A crypto validate's spec must come from a recorded hunt cycle (PR #2758 fold 2, tau M2;
``sibyl.research.hunt_crypto_provenance``).

The decision (measured, PR body / ADR-032 Amendment 2026-10-29 (c)): a reliable cycle check
was small, so a manual crypto validate is REFUSED (``CRYPTO_SPEC_NOT_FROM_CYCLE``) rather
than labelled. The check reads a run dir through ``hunt_cycle.RunDir`` (manifest-checked
bytes): the recorded generator request (digest-consistent, passing the steering ban now),
the generator's raw reply holding the spec byte for byte, and the dry-survivor row.

The run dirs here are written by the cycle's OWN writer functions (``RunDir``,
``generator_request``, ``_survivor_row``, ``_canon``), and one test reads a run dir the real
cycle wrote (``test_hunt_cycle.run``), so the check reads the layout the cycle writes.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_crypto, verdicts
from sibyl.research import hunt_crypto_provenance as hp
from sibyl.research import hunt_crypto_steering as st
from sibyl.research import hunt_cycle as hc
from unit.research import test_hunt as th
from unit.research.test_hunt_crypto_holdout_firewall import _crypto_spec
from unit.research.test_hunt_crypto_steering import CLEAN, _cards

CODE = hp.CRYPTO_SPEC_NOT_FROM_CYCLE


def _reply(specs: list[dict[str, Any]]) -> str:
    return "Here are my specs.\n\n```json\n" + json.dumps({"specs": specs}, indent=1) + "\n```\n"


def _cycle_dir(
    root: Path, spec: dict[str, Any], *, domain: str = "crypto",
    request: hc.LlmRequest | None = None, reply_specs: list[dict[str, Any]] | None = None,
    survivor: bool = True, digest: str | None = None, row_domain: str | None = None,
    row_spec: dict[str, Any] | None = None,
) -> Path:  # fmt: skip
    """A run dir as the cycle writes it (its own writer functions), holding ``spec`` as G1."""
    rd = hc.RunDir(root)
    info = {"run_id": "r1", "domain": domain, "week": "2026-W44",
            "packet_content_sha256": "0" * 64}  # fmt: skip
    rd.write("run", "run.json", hc._canon(info))
    req = request or (hc.generator_request("crypto", "m", _cards(), "{}", system=CLEAN)
                      if domain == "crypto"
                      else hc.LlmRequest("generator", "m", "You are the generator.", "P"))  # fmt: skip
    rec = {"digest": digest or req.digest(), "request": req.to_json()}
    rd.write("generate", "generate/request.json", hc._canon(rec))
    rd.write("generate", "generate/reply.text.md", _reply(reply_specs or [spec]))
    rd.write("spec_validate", "generate/specs/G1.spec.json", hc._canon(spec))
    rows = [hc._survivor_row(info, {}, hc._Spec("G1", spec), {}, "pkt")] if survivor else []
    if row_spec is not None:  # the row points at ANOTHER manifested spec file (G2)
        rd.write("spec_validate", "generate/specs/G2.spec.json", hc._canon(row_spec))
        rows[0]["spec_path"] = "generate/specs/G2.spec.json"
    if row_domain is not None:
        rows[0]["domain"] = row_domain
    rd.write("report", "survivors.jsonl",
             "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in rows))  # fmt: skip
    return root


def _refused(fn: Any, *needles: str) -> str:
    with pytest.raises(hunt.SpecRefused) as exc:
        fn()
    assert exc.value.reason.startswith(CODE), exc.value.reason
    for n in needles:
        assert n in exc.value.reason, exc.value.reason
    return exc.value.reason


# ── accepted ──────────────────────────────────────────────────────────────────────


def test_a_cycle_survivor_is_accepted_and_its_record_names_the_receipt(tmp_path: Path) -> None:
    spec = _crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec)
    rec = hp.cycle_provenance(run, spec)
    rd = hc.RunDir(run)
    assert rec == {
        "source": "cycle", "run_dir": str(run), "run_id": "r1", "spec_id": "G1",
        "spec_sha256": hc._sha_text(hc._canon(spec)),
        "generator_request_sha256": rd.recorded_sha("generate/request.json"),
        "generator_reply_sha256": rd.recorded_sha("generate/reply.text.md"),
        "survivors_sha256": rd.recorded_sha("survivors.jsonl"),
    }  # fmt: skip


def test_the_spec_as_loaded_from_its_file_is_accepted(tmp_path: Path) -> None:
    """run_spec loads ``--spec`` with ``json.loads``: that round trip is the same spec."""
    spec = _crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec)
    loaded = json.loads((run / "generate/specs/G1.spec.json").read_text())
    assert hp.cycle_provenance(run, loaded)["spec_id"] == "G1"


def test_a_run_dir_the_real_cycle_wrote_is_read(tmp_path: Path) -> None:
    """Must-survive control on the LAYOUT: the real cycle's weather run dir (its G1 dry
    survivor) passes the same check, read at its own domain."""
    from unit.research.test_hunt_cycle import run

    res, _, _ = run(tmp_path)
    (row,) = [json.loads(x) for x in (res.run_dir / "survivors.jsonl").read_text().splitlines()]
    spec = json.loads((res.run_dir / row["spec_path"]).read_text())
    rec = hp.cycle_provenance(res.run_dir, spec, domain="weather")
    assert rec["spec_id"] == row["spec_id"] and rec["spec_sha256"] == row["spec_sha256"]
    _refused(lambda: hp.cycle_provenance(res.run_dir, spec), "'weather' cycle")


# ── refused ───────────────────────────────────────────────────────────────────────


def test_no_run_dir_is_refused() -> None:
    _refused(lambda: hp.cycle_provenance(None, _crypto_spec()), "--from-cycle")


def test_a_directory_that_is_not_a_run_dir_is_refused_and_not_created(tmp_path: Path) -> None:
    missing = tmp_path / "nowhere"
    _refused(lambda: hp.cycle_provenance(missing, _crypto_spec()), "no run.json")
    assert not missing.exists()


def test_a_spec_edited_after_the_cycle_is_refused(tmp_path: Path) -> None:
    spec = _crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec)
    edited = {**spec, "mechanism": "a reworded mechanism"}
    _refused(lambda: hp.cycle_provenance(run, edited), "0 crypto dry-survivor rows")


def test_a_spec_that_did_not_survive_is_refused(tmp_path: Path) -> None:
    spec = _crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec, survivor=False)
    _refused(lambda: hp.cycle_provenance(run, spec), "0 crypto dry-survivor rows")


def test_a_survivor_row_of_another_domain_is_refused(tmp_path: Path) -> None:
    spec = _crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec, row_domain="weather")
    _refused(lambda: hp.cycle_provenance(run, spec), "dry-survivor rows")


def test_a_survivor_row_pointing_at_another_spec_file_is_refused(tmp_path: Path) -> None:
    spec = _crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec, row_spec={**spec, "name": "other"})
    _refused(lambda: hp.cycle_provenance(run, spec), "is not this spec's canonical bytes")


def test_a_reply_that_does_not_hold_the_spec_is_refused(tmp_path: Path) -> None:
    spec = _crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec, reply_specs=[{**spec, "name": "other"}])
    _refused(lambda: hp.cycle_provenance(run, spec), "reply does not hold")


def test_a_request_whose_digest_is_not_its_own_is_refused(tmp_path: Path) -> None:
    spec = _crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec, digest="0" * 64)
    _refused(lambda: hp.cycle_provenance(run, spec), "not a recorded generator request")


def test_a_recorded_request_naming_the_holdout_is_refused(tmp_path: Path) -> None:
    """A cycle recorded before the ban (its request names a holdout day) certifies
    nothing: the recorded request is re-checked at freeze."""
    spec = _crypto_spec()
    req = hc.LlmRequest("generator", "m", CLEAN, "DATA CARD: BTC on 2026-08-03")
    run = _cycle_dir(tmp_path / "run", spec, request=req)
    reason = _refused(lambda: hp.cycle_provenance(run, spec), "steering ban")
    assert st.CRYPTO_HOLDOUT_STEERING in reason


@pytest.mark.parametrize("rel", ["generate/reply.text.md", "survivors.jsonl",
                                 "generate/specs/G1.spec.json", "generate/request.json"])  # fmt: skip
def test_a_file_changed_after_the_manifest_is_refused(tmp_path: Path, rel: str) -> None:
    spec = _crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec)
    path = run / rel
    path.chmod(0o644)
    path.write_text(path.read_text() + " ")
    _refused(lambda: hp.cycle_provenance(run, spec), "SHA_MISMATCH")


def test_a_weather_run_dir_cannot_certify_a_crypto_spec(tmp_path: Path) -> None:
    spec = _crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec, domain="weather")
    _refused(lambda: hp.cycle_provenance(run, spec), "'weather' cycle")


# ── freeze: required for a crypto validate, recorded on the charge ─────────────────


def test_charge_detail_requires_a_cycle_for_a_crypto_validate_only(tmp_path: Path) -> None:
    spec = _crypto_spec()
    _refused(lambda: hp.charge_detail(spec, "validate", None), "--from-cycle")
    assert hp.charge_detail(spec, "forward", None) == {}  # a forward look reads new data
    run = _cycle_dir(tmp_path / "run", spec)
    assert hp.charge_detail(spec, "validate", run)[hp.PROVENANCE]["source"] == "cycle"
    assert hp.charge_detail(spec, "forward", run)[hp.PROVENANCE]["source"] == "cycle"
    weather = th._spec()
    assert hp.charge_detail(weather, "validate", None) == {}  # weather unchanged
    _refused(lambda: hp.charge_detail(weather, "validate", run), "crypto only")


def _freeze(db: Any, run: Path | None) -> hunt.FreezeReceipt:
    tr, tr_out = th._train()
    return hunt.freeze(th._spec(), th.CARD, th._buy_yes, train=tr, train_outcomes=tr_out,
                       db=db, cache=None, today=th.TODAY, rule_ref=th.RULE_REF,
                       cycle_run_dir=run)  # fmt: skip


@pytest.fixture()
def _weather_as_crypto(monkeypatch: pytest.MonkeyPatch) -> None:
    """The freeze path with the weather fixtures (test_hunt's clock, calibration and
    sd-guard) and the provenance domain set to weather: the charge path is the same
    code; only the domain the check applies to is crypto's."""
    th._set_clock(monkeypatch, th.REG)
    th.no_sd_guard(monkeypatch)
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)
    monkeypatch.setattr(hp, "PROVENANCE_DOMAIN", "weather")


def test_freeze_refuses_a_manual_spec_before_any_ledger_read(
    _weather_as_crypto: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = th._Db()
    before = list(db.rows)
    opened: list[int] = []
    real = db.transaction
    monkeypatch.setattr(db, "transaction", lambda: opened.append(1) or real())
    _refused(lambda: _freeze(db, None), "--from-cycle")
    assert opened == [] and db.rows == before


def test_freeze_records_the_cycle_provenance_on_the_charge(
    _weather_as_crypto: None, tmp_path: Path
) -> None:
    spec = th._spec()
    run = _cycle_dir(tmp_path / "run", spec, domain="weather")
    db = th._Db()
    _freeze(db, run)
    (charge,) = th._charges(db)
    detail = json.loads(charge["reason_detail"])
    assert detail[hp.PROVENANCE] == hp.cycle_provenance(run, spec, domain="weather")


def test_a_weather_freeze_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Must-survive control: with the provenance domain crypto (as committed), a weather
    validate names no cycle and its charge carries no provenance."""
    th._set_clock(monkeypatch, th.REG)
    th.no_sd_guard(monkeypatch)
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)
    db = th._Db()
    _freeze(db, None)
    (charge,) = th._charges(db)
    assert hp.PROVENANCE not in json.loads(charge["reason_detail"])


def test_the_provenance_is_not_generator_visible() -> None:
    """The record is operator-archive only: not in the generator's allowlist (pinned
    exactly elsewhere: test_the_generator_allowlist_is_exact_and_holds_no_pnl)."""
    assert hp.PROVENANCE not in verdicts.GENERATOR_REASON_DETAIL_FIELDS


# ── the look: a charge with no cycle provenance reads nothing ──────────────────────


def test_a_charge_without_provenance_reads_nothing(tmp_path: Path) -> None:
    from unit.research import test_hunt_crypto_holdout_firewall as fw

    root = fw._store(tmp_path)
    db = fw._db(root)
    for row in db.rows:
        if row.get("stage") == hunt.STAGE_CHARGE:
            detail = json.loads(row["reason_detail"])
            detail.pop("provenance")
            row["reason_detail"] = json.dumps(detail)
    with pytest.raises(hunt.SpecRefused) as exc:
        fw._load(db, tmp_path)
    assert exc.value.reason.startswith(hunt_crypto.HOLDOUT_NO_PROVENANCE)
    shutil.rmtree(root)


def test_a_charge_with_provenance_reads(tmp_path: Path) -> None:
    """Must-survive control: the fixture charge (with its cycle provenance) reads."""
    from unit.research import test_hunt_crypto_holdout_firewall as fw

    root = fw._store(tmp_path)
    assert fw._load(fw._db(root), tmp_path).read["window_id"] == fw.WINDOW


@pytest.mark.parametrize("named", [True, False])
def test_run_spec_passes_from_cycle_to_freeze(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, named: bool
) -> None:
    """``run_spec --validate --from-cycle RUN_DIR`` hands the run dir to ``hunt.freeze``
    (``cycle_run_dir``); without the flag it hands None (and freeze refuses a crypto spec)."""
    from unit.research import test_hunt_crypto_holdout_firewall as fw

    root = fw._store(tmp_path)
    spec = _crypto_spec()
    rules = tmp_path / "rules.py"
    rules.write_text("def buy_every_rung(rows):\n    return [(r.ticker, 'YES', 1) for r in rows]\n")
    rule_ref = f"{rules}:buy_every_rung"
    rs = fw._run_spec()
    seen: list[Any] = []

    def freeze(*_a: Any, **kw: Any) -> Any:
        seen.append(kw.get("cycle_run_dir"))
        raise hunt.SpecRefused("STOP: stubbed freeze")

    monkeypatch.setattr(hunt, "freeze", freeze)
    holdout = ["--holdout-source", f"crypto:{fw.WINDOW}", "--holdout-k-bands", "1",
               "--holdout-cadence-s", "300"]  # fmt: skip
    if named:
        holdout += ["--from-cycle", str(tmp_path / "run")]
    argv = fw._validate_argv(tmp_path, spec, rule_ref, holdout)
    assert rs.main(argv, db_factory=lambda: fw._db(root)) == 2
    assert seen == [tmp_path / "run" if named else None]
    assert json.loads(capsys.readouterr().out)["refused"] == "STOP: stubbed freeze"


# ── fold 5 (1): the provenance check runs FIRST in freeze, before any row of any kind ──


def _counted(transaction: Any, opened: list[int]) -> Any:
    """``transaction`` that records each opening in ``opened``."""

    def counted() -> Any:
        opened.append(1)
        return transaction()

    return counted


def _undecidable_crypto_spec() -> dict[str, Any]:
    """A crypto spec whose only freeze problem is ADR-032 §6's (below the cluster floor):
    without the provenance check first, freeze writes its ABANDONED graveyard row."""
    return {**_crypto_spec(), "detectable_effect": [{"n_clusters": 40, "decidable": True}]}


def _freeze_crypto(db: Any, spec: dict[str, Any], run: Path | None) -> hunt.FreezeReceipt:
    from unit.research import test_hunt_crypto_holdout_firewall as fw

    return hunt.freeze(spec, fw.CARD, fw.buy_every_rung, train=hunt.Book([], {}),
                       train_outcomes={}, db=db, cache=None,
                       rule_ref=spec["signal"]["rule_ref"], cycle_run_dir=run)  # fmt: skip


def test_the_undecidable_fixture_is_undecidable_and_nothing_else() -> None:
    """The fixture's premise: its freeze problems are exactly one, the §6 one."""
    spec = _undecidable_crypto_spec()
    from unit.research import test_hunt_crypto_holdout_firewall as fw

    problems = hunt.freeze_problems(spec, fw.CARD, fw.buy_every_rung, spec["signal"]["rule_ref"])
    assert len(problems) == 1 and problems[0].startswith(hunt.UNDECIDABLE_AT_FREEZE), problems


def test_a_non_cycle_undecidable_crypto_spec_writes_no_row_of_any_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tau fold 5 (1): a hand-written crypto spec that is undecidable at freeze refuses
    CRYPTO_SPEC_NOT_FROM_CYCLE and writes NOTHING (no graveyard row, no charge, no ledger
    transaction at all)."""
    db = th._Db()
    before = [dict(r) for r in db.rows]
    opened: list[int] = []
    monkeypatch.setattr(db, "transaction", _counted(db.transaction, opened))
    _refused(lambda: _freeze_crypto(db, _undecidable_crypto_spec(), None), "--from-cycle")
    assert opened == [] and db.rows == before and db.hunt == []


def test_a_cycle_undecidable_crypto_spec_still_writes_its_graveyard_row(tmp_path: Path) -> None:
    """Must-survive control: the same spec FROM a cycle passes the provenance check and is
    recorded ABANDONED / UNDECIDABLE_AT_FREEZE as before (no charge)."""
    spec = _undecidable_crypto_spec()
    run = _cycle_dir(tmp_path / "run", spec)
    db = th._Db()
    with pytest.raises(hunt.SpecRefused) as exc:
        _freeze_crypto(db, spec, run)
    assert exc.value.reason.startswith(hunt.UNDECIDABLE_AT_FREEZE), exc.value.reason
    (row,) = db.hunt
    assert (row["stage"], row["outcome"], row["reason_code"]) == (
        "freeze", "ABANDONED", hunt.UNDECIDABLE_AT_FREEZE,
    )  # fmt: skip


def test_a_cycle_spec_naming_the_holdout_still_refuses_steering_writing_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the provenance check (the spec IS a cycle survivor), the steering ban still
    refuses it at freeze_problems, before any ledger transaction."""
    spec = {**_undecidable_crypto_spec(), "mechanism": "after 2026-07-04"}
    run = _cycle_dir(tmp_path / "run", spec)
    db = th._Db()
    before = [dict(r) for r in db.rows]
    opened: list[int] = []
    monkeypatch.setattr(db, "transaction", _counted(db.transaction, opened))
    with pytest.raises(hunt.SpecRefused) as exc:
        _freeze_crypto(db, spec, run)
    assert exc.value.reason.startswith(st.CRYPTO_HOLDOUT_STEERING), exc.value.reason
    assert opened == [] and db.rows == before
