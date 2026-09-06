"""P-A9-4 pins: canonical JSON serialization, sha256-sealed atomic writes,
the §7.5 parameter-set sha (binding-cell-excluded), and the §6.3 manifest
shape.

All of ``a9_artifacts.py`` except :func:`write_sealed` is pure — these tests
exercise the pure functions directly and use ``tmp_path`` only for the one
I/O function.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from sibyl.research.rsi_experiment.a9_artifacts import (
    build_manifest,
    canonical_json,
    parameter_set_sha,
    write_sealed,
)

# ---------------- canonical_json -------------------------------------------


class TestCanonicalJson:
    def test_key_order_invariance(self):
        a = {"b": 1, "a": 2, "z": 3}
        b = {"z": 3, "a": 2, "b": 1}
        assert canonical_json(a) == canonical_json(b)

    def test_nested_key_order_invariance(self):
        a = {"outer": {"b": 1, "a": 2}, "top": 1}
        b = {"top": 1, "outer": {"a": 2, "b": 1}}
        assert canonical_json(a) == canonical_json(b)

    def test_sorted_keys_and_compact_separators(self):
        obj = {"b": 1, "a": 2}
        assert canonical_json(obj) == '{"a":2,"b":1}'

    def test_no_whitespace_after_separators(self):
        obj = {"a": [1, 2, 3], "b": {"c": 1}}
        s = canonical_json(obj)
        assert " " not in s

    @pytest.mark.parametrize(
        "value",
        [0.1, 1.0, 100.0, 1e300, 1e-10, 3.14159265358979, -0.0, 2.5],
    )
    def test_float_serialization_matches_repr(self, value):
        """Pins the convention: json.dumps' float encoder is repr-based
        (float.__repr__, shortest round-trip) in this Python — the same
        text ``repr(value)`` produces. This must never change once
        artifacts exist: attempt-identity (the parameter-set sha) depends
        on byte-stable float formatting."""
        s = canonical_json({"x": value})
        assert s == f'{{"x":{value!r}}}'

    def test_round_trips_through_json_loads(self):
        obj = {"a": 1, "b": [1, 2, {"c": 0.5}], "d": None, "e": True}
        assert json.loads(canonical_json(obj)) == obj

    def test_stable_across_repeated_calls(self):
        obj = {"a": 1, "b": 2.5, "c": [3, 4]}
        assert canonical_json(obj) == canonical_json(obj)

    @pytest.mark.parametrize(
        "value",
        [float("nan"), float("inf"), float("-inf")],
        ids=["nan", "inf", "-inf"],
    )
    def test_non_finite_floats_are_refused_not_sealed(self, value):
        """F22-G. Python's default emits the bare tokens ``NaN``/``Infinity``,
        which are not JSON: every non-Python reader of these artifacts of
        record rejects the file, and the failure surfaces only when someone
        tries to read the sealed evidence. ``allow_nan=False`` fails CLOSED at
        the sealing boundary instead.

        This does not replace the driver's ``finite_or_none`` guards — those
        map an UNMEASURABLE quantity to an honest ``null``, which is a
        different statement from "this value must never have got here".
        """
        with pytest.raises(ValueError):
            canonical_json({"x": value})

    def test_non_finite_is_refused_from_inside_a_nested_structure_too(self):
        with pytest.raises(ValueError):
            canonical_json({"a": {"b": [1, float("nan")]}})

    def test_a_sealed_write_of_a_non_finite_value_leaves_no_file(self, tmp_path):
        """Fail-closed means nothing lands: the ValueError is raised while
        encoding, before the tmp file is opened, so there is no torn artifact
        and no ``.tmp`` sibling to clean up."""
        path = tmp_path / "bad.json"
        with pytest.raises(ValueError):
            write_sealed(path, {"x": float("nan")})
        assert not path.exists()
        assert list(tmp_path.iterdir()) == []

    def test_the_docstring_reconciles_repr_shortest_with_7_5s_fixed_formatting(self):
        """F22-N. §7.5 asks for "fixed decimal formatting"; this module uses
        repr-shortest. They are the same requirement — for a given double there
        is exactly ONE shortest round-tripping decimal string — and the
        docstring has to say so, because a future reader comparing the code to
        §7.5 would otherwise read a discrepancy and "fix" the convention, which
        would sever every prior attempt's sha."""
        doc = canonical_json.__doc__ or ""
        assert "fixed decimal formatting" in doc
        assert "allow_nan=False" in doc


# ---------------- write_sealed ----------------------------------------------


class TestWriteSealed:
    def test_returns_sha256_of_bytes_written(self, tmp_path):
        path = tmp_path / "artifact.json"
        obj = {"b": 1, "a": [1, 2, 3]}
        digest = write_sealed(path, obj)
        expected = hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()
        assert digest == expected

    def test_content_matches_canonical_json(self, tmp_path):
        path = tmp_path / "artifact.json"
        obj = {"tau": 0.1, "seed": 20260902}
        write_sealed(path, obj)
        assert path.read_text(encoding="utf-8") == canonical_json(obj)

    def test_no_tmp_file_left_behind(self, tmp_path):
        path = tmp_path / "artifact.json"
        write_sealed(path, {"a": 1})
        leftovers = [p for p in tmp_path.iterdir() if p.name != "artifact.json"]
        assert leftovers == []

    def test_file_exists_after_write(self, tmp_path):
        path = tmp_path / "artifact.json"
        write_sealed(path, {"a": 1})
        assert path.exists()

    def test_creates_parent_directories(self, tmp_path):
        path = tmp_path / "nested" / "dir" / "artifact.json"
        write_sealed(path, {"a": 1})
        assert path.exists()

    def test_overwrite_replaces_content_and_sha(self, tmp_path):
        path = tmp_path / "artifact.json"
        write_sealed(path, {"a": 1})
        digest2 = write_sealed(path, {"a": 2})
        assert path.read_text(encoding="utf-8") == canonical_json({"a": 2})
        assert digest2 == hashlib.sha256(canonical_json({"a": 2}).encode("utf-8")).hexdigest()

    def test_sha_stable_across_insert_order(self, tmp_path):
        p1 = tmp_path / "one.json"
        p2 = tmp_path / "two.json"
        obj_a = {}
        obj_a["a"] = 1
        obj_a["b"] = 2
        obj_b = {}
        obj_b["b"] = 2
        obj_b["a"] = 1
        d1 = write_sealed(p1, obj_a)
        d2 = write_sealed(p2, obj_b)
        assert d1 == d2


# ---------------- parameter_set_sha -----------------------------------------


class TestParameterSetSha:
    def test_raises_on_top_level_binding_cell_key(self):
        params = {"tau_max": 0.100, "binding_cell": 1.0}
        with pytest.raises(ValueError, match="binding_cell"):
            parameter_set_sha(params)

    def test_raises_on_nested_binding_cell_key(self):
        params = {"nuisance_grid": {"binding_cell": 2.0, "centre": 0.1}}
        with pytest.raises(ValueError, match="binding_cell"):
            parameter_set_sha(params)

    def test_raises_on_binding_cell_nested_in_list_of_dicts(self):
        params = {"cells": [{"rate": 0.5}, {"binding_cell": 1.0}]}
        with pytest.raises(ValueError, match="binding_cell"):
            parameter_set_sha(params)

    def test_no_binding_cell_computes_without_raising(self):
        params = {"tau_max": 0.100, "ff_gate_interval": [0.05, 0.15]}
        # must not raise
        parameter_set_sha(params)

    def test_matches_sha256_of_canonical_json(self):
        params = {"seed": 20260902, "tau_max": 0.100, "delta_detect": 0.100}
        expected = hashlib.sha256(canonical_json(params).encode("utf-8")).hexdigest()
        assert parameter_set_sha(params) == expected

    def test_sha_stable_across_dict_insert_order(self):
        p1 = {}
        p1["a"] = 1
        p1["b"] = {"x": 1, "y": 2}
        p1["c"] = [1, 2, 3]

        p2 = {}
        p2["c"] = [1, 2, 3]
        p2["b"] = {"y": 2, "x": 1}
        p2["a"] = 1

        assert parameter_set_sha(p1) == parameter_set_sha(p2)

    def test_different_params_produce_different_sha(self):
        p1 = {"tau_max": 0.100}
        p2 = {"tau_max": 0.101}
        assert parameter_set_sha(p1) != parameter_set_sha(p2)


# ---------------- build_manifest --------------------------------------------


class TestBuildManifest:
    def test_shape_has_required_keys(self):
        manifest = build_manifest(
            artifacts={"c4_derivation.json": "abc123"},
            binding_cell=1.0,
            param_sha="deadbeef",
            attempt=1,
        )
        assert manifest["artifacts"] == {"c4_derivation.json": "abc123"}
        assert manifest["binding_cell"] == 1.0
        assert manifest["param_sha"] == "deadbeef"
        assert manifest["attempt"] == 1

    def test_binding_cell_none_allowed(self):
        manifest = build_manifest(artifacts={}, binding_cell=None, param_sha="deadbeef", attempt=0)
        assert manifest["binding_cell"] is None

    def test_metadata_defaults_empty(self):
        manifest = build_manifest(artifacts={}, binding_cell=None, param_sha="x", attempt=0)
        assert manifest["metadata"] == {}

    def test_metadata_carries_freeform_content(self):
        meta = {"frozen_surface_sha": {"a7_stats": "xyz"}, "probe": {"b": 10000}}
        manifest = build_manifest(
            artifacts={}, binding_cell=0.045, param_sha="x", attempt=2, metadata=meta
        )
        assert manifest["metadata"] == meta

    def test_manifest_is_json_serializable(self):
        manifest = build_manifest(
            artifacts={"a.json": "sha1"},
            binding_cell=0.045,
            param_sha="sha2",
            attempt=1,
            metadata={"k": [1, 2, 3]},
        )
        # must not raise
        canonical_json(manifest)

    def test_returned_artifacts_dict_is_a_copy(self):
        artifacts = {"a.json": "sha1"}
        manifest = build_manifest(artifacts=artifacts, binding_cell=None, param_sha="x", attempt=0)
        artifacts["a.json"] = "mutated"
        assert manifest["artifacts"]["a.json"] == "sha1"

    def test_returned_metadata_dict_is_a_copy(self):
        meta = {"k": 1}
        manifest = build_manifest(
            artifacts={}, binding_cell=None, param_sha="x", attempt=0, metadata=meta
        )
        meta["k"] = 999
        assert manifest["metadata"]["k"] == 1
