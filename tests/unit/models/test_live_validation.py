"""Tests for the ADR-021 ``live_validated`` registry stamp.

The ``production`` status is the paper ``@production`` pointer; ``live_validated``
is the durable two-stage-gate verdict that a model is worthy of live capital. These
tests pin: field defaults, legacy (pre-050) load, the symmetric mark/revoke ops
(+ their refusals + the audit-trail note append), the ``get_live_production``
accessor lifecycle, the UNCHANGED ``get_production`` semantics, JSON + export
round-trips, and the PG-backend column parity.
"""

from __future__ import annotations

import json

import pytest

from sibyl.models.registry import (
    ModelEntry,
    ModelRegistry,
    _dict_to_entry,
    _row_to_entry,
)


def _make_entry(
    model_id: str = "equities_v7",
    domain: str = "equities",
    version: int = 7,
    status: str = "production",
    **overrides,
) -> ModelEntry:
    defaults = dict(
        model_id=model_id,
        domain=domain,
        version=version,
        path=f"models/{model_id}",
        status=status,
        trained_at="2026-04-12T13:00:00+00:00",
        registered_at="2026-04-12T14:00:00+00:00",
        n_features=97,
        features=["feat_a", "feat_b"],
        metrics={"rank_ic": 0.139},
    )
    defaults.update(overrides)
    return ModelEntry(**defaults)


_NOTE = "two-stage gate: n=214 live-settled, PSR 0.93 vs benchmark, window 2026-05-01..2026-07-01"


# ---------------------------------------------------------------------------
# Field defaults + legacy load
# ---------------------------------------------------------------------------


class TestDefaultsAndLegacyLoad:
    def test_new_entry_defaults_unvalidated(self):
        entry = _make_entry()
        assert entry.live_validated is False
        assert entry.live_validated_at is None
        assert entry.live_validation_note is None

    def test_legacy_dict_without_fields_loads_unvalidated(self):
        """A pre-050 JSON dict has no live_validated keys → False/None, not KeyError."""
        legacy = {
            "model_id": "crypto_v5",
            "domain": "crypto",
            "version": 5,
            "path": "models/crypto_v5",
            "status": "production",
            "trained_at": "2026-02-19T13:00:00+00:00",
            "registered_at": "2026-02-19T14:00:00+00:00",
            "n_features": 33,
        }
        entry = _dict_to_entry(legacy)
        assert entry.live_validated is False
        assert entry.live_validated_at is None
        assert entry.live_validation_note is None

    def test_legacy_pg_row_without_columns_loads_unvalidated(self):
        """A pre-050 PG row lacks the columns → _row_to_entry defaults them."""
        row = {
            "model_id": "crypto_v5",
            "domain": "crypto",
            "version": 5,
            "path": "models/crypto_v5",
            "status": "production",
            "trained_at": "2026-02-19T13:00:00+00:00",
            "registered_at": "2026-02-19T14:00:00+00:00",
            "n_features": 33,
        }
        entry = _row_to_entry(row)
        assert entry.live_validated is False
        assert entry.live_validated_at is None
        assert entry.live_validation_note is None

    def test_dict_to_entry_null_live_validated_normalizes_to_false(self):
        """JSON null for live_validated must normalize to bool False, not None.

        FIX 2: _dict_to_entry wraps the value in bool() so that a JSON file with
        ``"live_validated": null`` does not produce a None that would fail a PG
        NOT NULL upsert on the next register() call.
        """
        d = {
            "model_id": "crypto_v5",
            "domain": "crypto",
            "version": 5,
            "path": "models/crypto_v5",
            "status": "production",
            "trained_at": "2026-02-19T13:00:00+00:00",
            "registered_at": "2026-02-19T14:00:00+00:00",
            "n_features": 33,
            "live_validated": None,  # JSON null / explicit Python None
        }
        entry = _dict_to_entry(d)
        assert entry.live_validated is False
        assert isinstance(entry.live_validated, bool)


# ---------------------------------------------------------------------------
# mark_live_validated / revoke_live_validation
# ---------------------------------------------------------------------------


class TestMarkAndRevoke:
    def test_mark_sets_stamp(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())

        entry = reg.mark_live_validated("equities_v7", note=_NOTE)
        assert entry.live_validated is True
        assert entry.live_validated_at is not None
        # Note is formatted as "validated <iso>: <note>"
        assert entry.live_validation_note.startswith("validated ")
        assert _NOTE in entry.live_validation_note
        # Persisted, not just returned.
        assert reg.get("equities_v7").live_validated is True

    def test_mark_empty_note_refused(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        with pytest.raises(ValueError, match="non-empty note"):
            reg.mark_live_validated("equities_v7", note="   ")
        # Nothing stamped.
        assert reg.get("equities_v7").live_validated is False

    def test_mark_none_note_refused(self, tmp_path):
        """Defensive guard: None arg raises ValueError, not AttributeError."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        with pytest.raises(ValueError, match="non-empty note"):
            reg.mark_live_validated("equities_v7", note=None)  # type: ignore
        # Nothing stamped.
        assert reg.get("equities_v7").live_validated is False

    def test_mark_missing_model_raises(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        with pytest.raises(KeyError, match="not found"):
            reg.mark_live_validated("nonexistent", note=_NOTE)

    def test_revoke_clears_stamp(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)

        entry = reg.revoke_live_validation("equities_v7", reason="rank IC decayed below 0.08")
        assert entry.live_validated is False
        assert entry.live_validated_at is None
        assert reg.get("equities_v7").live_validated is False

    def test_revoke_appends_reason_preserving_prior_note(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)

        entry = reg.revoke_live_validation("equities_v7", reason="rank IC decayed")
        # Prior evidence survives ...
        assert _NOTE in entry.live_validation_note
        # ... and the revocation is appended with an ISO stamp + reason.
        assert "revoked " in entry.live_validation_note
        assert "rank IC decayed" in entry.live_validation_note

    def test_revoke_empty_reason_refused(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)
        with pytest.raises(ValueError, match="non-empty reason"):
            reg.revoke_live_validation("equities_v7", reason="")
        # Stamp untouched by the refused revoke.
        assert reg.get("equities_v7").live_validated is True

    def test_revoke_none_reason_refused(self, tmp_path):
        """Defensive guard: None arg raises ValueError, not AttributeError."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)
        with pytest.raises(ValueError, match="non-empty reason"):
            reg.revoke_live_validation("equities_v7", reason=None)  # type: ignore
        # Stamp untouched by the refused revoke.
        assert reg.get("equities_v7").live_validated is True

    def test_revoke_missing_model_raises(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        with pytest.raises(KeyError, match="not found"):
            reg.revoke_live_validation("nonexistent", reason="x")

    def test_revoke_without_prior_note(self, tmp_path):
        """Revoking a never-marked entry still records the reason (no leading newline)."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        entry = reg.revoke_live_validation("equities_v7", reason="belt-and-braces")
        assert entry.live_validation_note.startswith("revoked ")
        assert "belt-and-braces" in entry.live_validation_note

    def test_mark_revoke_mark_lifecycle(self, tmp_path):
        """The full lifecycle: mark → revoke → mark, with append-only audit trail.

        All three lines must appear in order:
        1. "validated <iso1>: <first-note>"
        2. "revoked <iso2>: <reason>"
        3. "validated <iso3>: <second-note>"

        And live_validated_at equals the timestamp of the SECOND mark (iso3).
        """
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())

        # First mark
        entry1 = reg.mark_live_validated("equities_v7", note="first validation")
        iso1 = entry1.live_validated_at
        assert entry1.live_validated is True
        assert entry1.live_validation_note.startswith("validated ")

        # Revoke
        entry2 = reg.revoke_live_validation("equities_v7", reason="test revocation")
        iso2 = entry2.live_validated_at
        assert iso2 is None  # revoke clears the timestamp
        assert entry2.live_validated is False
        assert "validated " in entry2.live_validation_note
        assert "revoked " in entry2.live_validation_note

        # Second mark
        entry3 = reg.mark_live_validated("equities_v7", note="second validation")
        iso3 = entry3.live_validated_at
        assert entry3.live_validated is True

        # Verify the three lines are all present in order
        note_lines = entry3.live_validation_note.split("\n")
        assert len(note_lines) == 3
        assert note_lines[0].startswith("validated ") and "first validation" in note_lines[0]
        assert note_lines[1].startswith("revoked ") and "test revocation" in note_lines[1]
        assert note_lines[2].startswith("validated ") and "second validation" in note_lines[2]

        # live_validated_at equals the second mark's timestamp (iso3, not iso1)
        assert entry3.live_validated_at == iso3
        assert entry3.live_validated_at != iso1


# ---------------------------------------------------------------------------
# get_live_production lifecycle
# ---------------------------------------------------------------------------


class TestGetLiveProduction:
    def test_none_until_validated(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())  # production but not live-validated
        assert reg.get_live_production("equities") is None

    def test_entry_when_validated(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)

        live = reg.get_live_production("equities")
        assert live is not None
        assert live.model_id == "equities_v7"

    def test_none_again_after_revoke(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)
        reg.revoke_live_validation("equities_v7", reason="pulled")
        assert reg.get_live_production("equities") is None

    def test_never_returns_validated_non_production(self, tmp_path):
        """A live-validated but non-production (e.g. deprecated) model is not live."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(status="shadow_production"))
        reg.mark_live_validated("equities_v7", note=_NOTE)
        assert reg.get_live_production("equities") is None


# ---------------------------------------------------------------------------
# get_production semantics UNCHANGED (regression)
# ---------------------------------------------------------------------------


class TestGetProductionUnchanged:
    def test_resolves_when_not_live_validated(self, tmp_path):
        """The paper @production pointer resolves even with nothing live-validated."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        prod = reg.get_production("equities")
        assert prod is not None
        assert prod.model_id == "equities_v7"
        assert prod.live_validated is False

    def test_resolves_when_live_validated(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)
        assert reg.get_production("equities").model_id == "equities_v7"

    def test_factory_resolve_model_dir_unaffected(self, tmp_path, monkeypatch):
        """cli/factory._resolve_model_dir('@production') keeps resolving via
        get_production regardless of the live-validation stamp."""
        from sibyl.cli import factory

        reg_path = tmp_path / "registry.json"
        ModelRegistry(path=reg_path).register(_make_entry(path="models/equities_v7"))

        # factory imports ModelRegistry lazily and calls ModelRegistry() with the
        # default path — redirect the default construction at the test registry.
        original_init = ModelRegistry.__init__
        monkeypatch.setattr(
            ModelRegistry, "__init__", lambda self, path=None: original_init(self, path=reg_path)
        )

        assert factory._resolve_model_dir("equities", "@production") == "models/equities_v7"


# ---------------------------------------------------------------------------
# JSON persistence + export round-trip
# ---------------------------------------------------------------------------


class TestJsonRoundTrip:
    def test_stamp_survives_save_and_reload(self, tmp_path):
        path = tmp_path / "registry.json"
        reg = ModelRegistry(path=path)
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)

        reloaded = ModelRegistry(path=path).get("equities_v7")
        assert reloaded.live_validated is True
        assert reloaded.live_validated_at is not None
        # Note is formatted as "validated <iso>: <note>"
        assert reloaded.live_validation_note.startswith("validated ")
        assert _NOTE in reloaded.live_validation_note

    def test_raw_json_contains_fields(self, tmp_path):
        path = tmp_path / "registry.json"
        reg = ModelRegistry(path=path)
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)

        data = json.loads(path.read_text())
        assert data["equities_v7"]["live_validated"] is True
        # Note is formatted as "validated <iso>: <note>"
        assert data["equities_v7"]["live_validation_note"].startswith("validated ")
        assert _NOTE in data["equities_v7"]["live_validation_note"]

    def test_export_json_round_trips_fields(self, tmp_path, monkeypatch):
        """`sibyl model export-json` (ADR-011) must serialize the new fields."""
        from sibyl.cli import models_cli

        reg_path = tmp_path / "registry.json"
        reg = ModelRegistry(path=reg_path)
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)

        # export-json constructs ModelRegistry() lazily — redirect its default path.
        original_init = ModelRegistry.__init__
        monkeypatch.setattr(
            ModelRegistry, "__init__", lambda self, path=None: original_init(self, path=reg_path)
        )

        out = tmp_path / "exported.json"
        models_cli.model_export_json_impl(str(out))

        exported = json.loads(out.read_text())["equities_v7"]
        assert exported["live_validated"] is True
        assert exported["live_validated_at"] is not None
        # Note is formatted as "validated <iso>: <note>"
        assert exported["live_validation_note"].startswith("validated ")
        assert _NOTE in exported["live_validation_note"]


# ---------------------------------------------------------------------------
# Scan preserves the stamp (like status)
# ---------------------------------------------------------------------------


class TestScanPreservesStamp:
    def test_rescan_keeps_live_validation(self, tmp_path):
        models_dir = tmp_path / "models"
        models_dir.mkdir()
        d = models_dir / "crypto_v5"
        d.mkdir()
        (d / "metrics.json").write_text(json.dumps({"accuracy": 0.8, "n_features": 33}))
        (d / "features.json").write_text(json.dumps(["f1", "f2"]))
        (d / "model.json").write_text('{"dummy": true}')

        reg = ModelRegistry.scan_models_dir(models_dir)
        reg.promote("crypto_v5", "production")
        reg.mark_live_validated("crypto_v5", note=_NOTE)

        # A re-scan must not silently un-validate the model.
        reg2 = ModelRegistry.scan_models_dir(models_dir)
        entry = reg2.get("crypto_v5")
        assert entry.live_validated is True
        # Note is formatted as "validated <iso>: <note>"
        assert entry.live_validation_note.startswith("validated ")
        assert _NOTE in entry.live_validation_note


# ---------------------------------------------------------------------------
# PG backend column parity (mocked db)
# ---------------------------------------------------------------------------


class TestPgParity:
    def test_upsert_writes_new_columns(self, tmp_path):
        from unittest.mock import MagicMock

        mock_db = MagicMock()
        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        reg.register(_make_entry(live_validated=True, live_validation_note=_NOTE))

        sql, params = mock_db.execute.call_args[0]
        assert "live_validated" in sql
        assert "live_validated_at" in sql
        assert "live_validation_note" in sql
        assert "live_validated = EXCLUDED.live_validated" in sql
        joined = "".join(str(p) for p in params)
        assert _NOTE in joined

    def test_row_to_entry_reads_new_columns(self):
        row = {
            "model_id": "equities_v7",
            "domain": "equities",
            "version": 7,
            "path": "models/equities_v7",
            "status": "production",
            "trained_at": "2026-04-12T13:00:00+00:00",
            "registered_at": "2026-04-12T14:00:00+00:00",
            "n_features": 97,
            "live_validated": True,
            "live_validated_at": "2026-07-04T00:00:00+00:00",
            "live_validation_note": _NOTE,
        }
        entry = _row_to_entry(row)
        assert entry.live_validated is True
        assert entry.live_validated_at == "2026-07-04T00:00:00+00:00"
        assert entry.live_validation_note == _NOTE


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCLI:
    @pytest.fixture()
    def runner(self):
        from typer.testing import CliRunner

        return CliRunner()

    @pytest.fixture()
    def patched_registry(self, tmp_path, monkeypatch):
        reg_path = tmp_path / "models" / "registry.json"
        reg_path.parent.mkdir(parents=True)
        reg = ModelRegistry(path=reg_path)
        reg.register(_make_entry())

        original_init = ModelRegistry.__init__

        def patched_init(self, path=None):
            original_init(self, path=reg_path)

        monkeypatch.setattr(ModelRegistry, "__init__", patched_init)
        return reg

    def test_validate_live_command(self, runner, patched_registry):
        from sibyl.cli import app

        result = runner.invoke(app, ["model", "validate-live", "equities_v7", "--note", _NOTE])
        assert result.exit_code == 0
        assert "live-validated" in result.output
        assert ModelRegistry().get("equities_v7").live_validated is True

    def test_validate_live_empty_note_exits_1(self, runner, patched_registry):
        from sibyl.cli import app

        result = runner.invoke(app, ["model", "validate-live", "equities_v7", "--note", "  "])
        assert result.exit_code == 1

    def test_validate_live_missing_model_exits_1(self, runner, patched_registry):
        from sibyl.cli import app

        result = runner.invoke(app, ["model", "validate-live", "nope", "--note", _NOTE])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_demote_live_command(self, runner, patched_registry):
        from sibyl.cli import app

        ModelRegistry().mark_live_validated("equities_v7", note=_NOTE)
        result = runner.invoke(
            app, ["model", "demote-live", "equities_v7", "--reason", "pulled for review"]
        )
        assert result.exit_code == 0
        assert "revoked" in result.output
        assert ModelRegistry().get("equities_v7").live_validated is False

    def test_demote_live_empty_reason_exits_1(self, runner, patched_registry):
        from sibyl.cli import app

        result = runner.invoke(app, ["model", "demote-live", "equities_v7", "--reason", ""])
        assert result.exit_code == 1

    def test_list_shows_live_marker(self, runner, patched_registry):
        from sibyl.cli import app

        ModelRegistry().mark_live_validated("equities_v7", note=_NOTE)
        result = runner.invoke(app, ["model", "list"])
        assert result.exit_code == 0
        assert "Live" in result.output  # the new column header
        assert "✓" in result.output


# ---------------------------------------------------------------------------
# FIX 1: persist-safe mark/revoke — no split-brain on register() failure
# ---------------------------------------------------------------------------


class TestPersistSafeSplitBrain:
    """mark_live_validated / revoke_live_validation must not corrupt in-memory
    state when register() fails.

    The JSON backend writes _entries[model_id] BEFORE _save_json(), so a
    failed save would leave _entries reflecting a stamp that was never
    persisted.  The fix: dataclasses.replace() + snapshot/restore of the
    _entries slot.
    """

    def test_mark_persist_failure_no_split_brain(self, tmp_path):
        """If _save_json raises, _entries must NOT reflect the new stamp."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())  # succeeds — entry saved to disk

        def _always_fail():
            raise OSError("disk full")

        reg._save_json = _always_fail  # instance-level patch

        with pytest.raises(OSError, match="disk full"):
            reg.mark_live_validated("equities_v7", note=_NOTE)

        # In-memory _entries slot must be the original (live_validated=False).
        entry = reg._entries.get("equities_v7")
        assert entry is not None
        assert entry.live_validated is False
        assert entry.live_validated_at is None
        assert entry.live_validation_note is None

    def test_mark_persist_failure_then_retry_is_single_line(self, tmp_path):
        """After a failed mark, a successful retry must produce exactly one note line.

        Before the fix, the failed call would leave the in-memory note at
        "validated …: <NOTE>"; the retry would then read that stale note and
        append a *second* "validated …" line → two-line note for one successful
        persist.  After the fix, the restore means the retry sees a blank note
        and writes a clean single line.
        """
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())  # succeeds

        _call = [0]
        _original_save = reg._save_json  # capture the bound method before patching

        def _fail_once():
            _call[0] += 1
            if _call[0] == 1:
                raise OSError("transient failure")
            _original_save()

        reg._save_json = _fail_once

        # First attempt raises.
        with pytest.raises(OSError, match="transient failure"):
            reg.mark_live_validated("equities_v7", note=_NOTE)

        # Second attempt succeeds.
        entry = reg.mark_live_validated("equities_v7", note=_NOTE)
        note_lines = entry.live_validation_note.strip().split("\n")
        assert len(note_lines) == 1, f"Expected 1 note line, got: {note_lines!r}"
        assert note_lines[0].startswith("validated ")
        assert _NOTE in note_lines[0]

    def test_revoke_persist_failure_no_split_brain(self, tmp_path):
        """If _save_json raises during revoke, _entries must still show validated=True."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry())
        reg.mark_live_validated("equities_v7", note=_NOTE)  # succeeds

        def _always_fail():
            raise OSError("disk full")

        reg._save_json = _always_fail

        with pytest.raises(OSError, match="disk full"):
            reg.revoke_live_validation("equities_v7", reason="testing revoke failure")

        # Stamp must be unchanged — revoke was not persisted.
        entry = reg._entries.get("equities_v7")
        assert entry is not None
        assert entry.live_validated is True
        assert entry.live_validated_at is not None

    def test_mark_pg_persist_failure_no_entries_mutation(self, tmp_path):
        """For the PG backend, _pg_upsert raises → _entries is never touched.

        The PG path of register() does not modify _entries at all, so the
        snapshot/restore is a no-op.  Verify that _entries stays empty and a
        subsequent get() (fresh PG query) returns the un-stamped state.
        """
        from unittest.mock import MagicMock

        mock_db = MagicMock()
        mock_db.execute.side_effect = RuntimeError("PG connection error")
        mock_db.fetch_one_dict.return_value = {
            "model_id": "equities_v7",
            "domain": "equities",
            "version": 7,
            "path": "models/equities_v7",
            "status": "production",
            "trained_at": "2026-04-12T13:00:00+00:00",
            "registered_at": "2026-04-12T14:00:00+00:00",
            "n_features": 97,
            "live_validated": False,
            "live_validated_at": None,
            "live_validation_note": None,
        }

        reg = ModelRegistry(path=tmp_path / "x.json", backend="pg", db=mock_db)
        # _entries is empty — PG reads never populate it.

        with pytest.raises(RuntimeError, match="PG connection error"):
            reg.mark_live_validated("equities_v7", note=_NOTE)

        # _entries must be untouched.
        assert reg._entries.get("equities_v7") is None
        # A fresh get() re-queries PG and returns the original (un-validated) state.
        entry = reg.get("equities_v7")
        assert entry.live_validated is False
