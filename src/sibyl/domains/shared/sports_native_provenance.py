"""Loaded Python extraction identity, separate from source-on-disk evidence.

This finite profile covers native feature code, fixed lookups and constructor
settings. Observation rows, history-derived caches and package binary identity
are outside its coverage. No source file digest is used as loaded-code proof.
"""

from __future__ import annotations

import dataclasses
import dis
import hashlib
import importlib
import inspect
import json
import re
import sys
from collections.abc import Mapping
from datetime import timezone
from functools import lru_cache
from pathlib import Path
from types import CodeType, FunctionType, ModuleType
from typing import Any

import numpy as np
import pandas as pd

PROFILE_FILE = "native_profile.json"
PARK_FILE = "native_park_factors.json"
PROFILE_VERSION = 1
_MODULES = {
    "nfl": (
        "extractor play_features tracking_features qbr_features opponent_features "
        "situational_features situational_v5 elo_features snap_continuity "
        "market_features semantic_features synthetic_features"
    ).split(),
    "mlb": (
        "extractor rolling glicko weather platoon situational momentum injuries market rest park"
    ).split(),
    "nhl": (
        "extractor goaltending offense defense situational fatigue momentum matchup "
        "market edge_features series_state xgoals"
    ).split(),
}
_CONSTANT_PROVIDERS = {
    "sibyl.domains.nhl.data.fetcher": {"TEAM_CONFERENCE", "TEAM_DIVISION"},
    "sibyl.domains.mlb.ingestion.odds_backfill": {"SNAPSHOT_HOUR_UTC", "SNAPSHOT_MINUTE_UTC"},
}
# These are observation-derived caches/providers, explicitly outside this profile.
_STATE = {
    "NFLFeatureExtractor": {"db", "_cache"},
    "EloFeatureExtractor": {"db", "_snapshots"},
    "MLBFeatureExtractor": {"_db"},
    "NHLFeatureExtractor": {"_db"},
    "RollingFeatureExtractor": {"_pitch_cache", "_bat_cache"},
    "Glicko2FeatureExtractor": {"_games_processed", "_cache", "_cache_lock"},
    "Glicko2System": {"_ratings"},
    "WeatherFeatureExtractor": {"_today_cache", "_today_cache_time"},
}


class NativeProvenanceError(ValueError):
    """The declared native extraction composition cannot be verified."""


def _json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value)).hexdigest()


def _code(code: CodeType) -> dict[str, Any]:
    # No filename, firstlineno or line table: relocating a checkout is not a
    # definition change. All executable/nested constants and exception tables stay.
    return {
        "bytecode": code.co_code.hex(),
        "constants": [_value(v) for v in code.co_consts],
        "names": list(code.co_names),
        "variables": list(code.co_varnames),
        "freevars": list(code.co_freevars),
        "cellvars": list(code.co_cellvars),
        "args": [code.co_argcount, code.co_posonlyargcount, code.co_kwonlyargcount],
        "flags": code.co_flags,
        "stack": code.co_stacksize,
        "exceptions": code.co_exceptiontable.hex(),
    }


def _function(fn: FunctionType) -> dict[str, Any]:
    owner = sys.modules.get(fn.__module__)
    if owner is None or fn.__globals__ is not vars(owner):
        raise NativeProvenanceError("native callable uses an untracked global namespace")
    return {
        "code": _code(fn.__code__),
        "defaults": _value(fn.__defaults__),
        "kwdefaults": _value(fn.__kwdefaults__),
        "closure": [_value(c.cell_contents) for c in (fn.__closure__ or ())],
    }


def _value(value: Any) -> Any:
    if value is getattr(dataclasses, "_HAS_DEFAULT_FACTORY"):
        return {"dataclass_default_factory": True}
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return {"float": value.hex()}  # Includes NaN/inf without non-JSON numbers.
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, timezone):
        return {"timezone": str(value), "offset": value.utcoffset(None).total_seconds()}
    if isinstance(value, re.Pattern):
        return {"regex": value.pattern, "flags": value.flags}
    if isinstance(value, CodeType):
        return {"code": _code(value)}
    if isinstance(value, (tuple, list)):
        return {type(value).__name__: [_value(v) for v in value]}
    if isinstance(value, (set, frozenset)):
        return {type(value).__name__: sorted((_value(v) for v in value), key=_json)}
    if isinstance(value, Mapping):
        return {"mapping": sorted([[_value(k), _value(v)] for k, v in value.items()], key=_json)}
    if isinstance(value, FunctionType):
        return {"function": value.__module__ + "." + value.__qualname__, **_function(value)}
    if isinstance(value, type) or inspect.isbuiltin(value) or isinstance(value, np.ufunc):
        return {
            "external": str(getattr(value, "__module__", "numpy")) + "." + value.__qualname__
            if hasattr(value, "__qualname__")
            else "numpy." + value.__name__
        }
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            "dataclass": type(value).__module__ + "." + type(value).__qualname__,
            "fields": _value(dataclasses.asdict(value)),
        }
    raise NativeProvenanceError(f"unsupported native definition value: {type(value).__name__}")


def _class(cls: type) -> dict[str, Any]:
    methods: dict[str, Any] = {}
    constants = {}
    for name, value in vars(cls).items():
        if name.startswith("__") and name != "__init__":
            continue
        if isinstance(value, (staticmethod, classmethod)):
            value = value.__func__
        if isinstance(value, FunctionType):
            methods[name] = _function(value)
        elif isinstance(value, property):
            if not isinstance(value.fget, FunctionType):
                raise NativeProvenanceError("unsupported native property implementation")
            methods[name] = _function(value.fget)
        elif name.isupper():
            constants[name] = _value(value)
    return {
        "type": cls.__module__ + "." + cls.__qualname__,
        "methods": methods,
        "constants": constants,
    }


def _modules(domain: str) -> list[Any]:
    if domain not in _MODULES:
        raise NativeProvenanceError(f"unsupported native domain: {domain}")
    names = [f"sibyl.domains.{domain}.features.{name}" for name in _MODULES[domain]]
    if domain == "nfl":
        names.append("sibyl.domains.nfl.futures.ratings")
    if domain == "mlb":
        names.append("sibyl.domains.shared.glicko2")
    names.append("sibyl.autopilot.formula_parser")
    return [importlib.import_module(name) for name in names]


def _adapter(domain: str) -> FunctionType:
    module = importlib.import_module(f"sibyl.domains.{domain}.model")
    cls = getattr(module, f"{domain.upper()}PredictionModel")
    function = getattr(cls, "_get_features" if domain == "nfl" else "_extract_features")
    if not isinstance(function, FunctionType):
        raise NativeProvenanceError("unsupported native model adapter")
    return function


@lru_cache(maxsize=4096)
def _check_imports(code: CodeType, supported: frozenset[str]) -> None:
    provider = None
    for instruction in dis.get_instructions(code):
        if instruction.opname == "IMPORT_NAME":
            name = str(instruction.argval)
            provider = _CONSTANT_PROVIDERS.get(name)
            if name.startswith("sibyl") and name not in supported:
                raise NativeProvenanceError(f"unreviewed lazy native import: {name}")
        elif provider is not None and instruction.opname == "IMPORT_FROM":
            if instruction.argval not in provider:
                raise NativeProvenanceError("native constant provider used as code dependency")
    if {"__import__", "import_module"}.intersection(code.co_names):
        raise NativeProvenanceError("dynamic imports require a reviewed native profile")
    for value in code.co_consts:
        if isinstance(value, CodeType):
            _check_imports(value, supported)


def _check_binding(value: Any, supported: frozenset[str]) -> None:
    owner = getattr(value, "__module__", "") or ""
    if isinstance(value, ModuleType):
        owner = value.__name__
    row_provider = (
        isinstance(value, type)
        and owner == "sibyl.domains.nfl.db"
        and value.__name__ == "NFLDatabase"
    )
    if owner in _CONSTANT_PROVIDERS or (
        owner.startswith("sibyl") and owner not in supported and not row_provider
    ):
        raise NativeProvenanceError(f"unreviewed native helper binding: {owner}")
    if isinstance(value, FunctionType):
        _check_imports(value.__code__, supported)
    elif isinstance(value, type) and owner in supported:
        for member in vars(value).values():
            if isinstance(member, (staticmethod, classmethod)):
                member = member.__func__
            if isinstance(member, FunctionType):
                _check_imports(member.__code__, supported)
    elif isinstance(value, Mapping):
        for member in value.values():
            _check_binding(member, supported)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for member in value:
            _check_binding(member, supported)


def _implementation(domain: str) -> dict[str, Any]:
    modules = {"model_native_adapter": _function(_adapter(domain))}
    selected_modules = _modules(domain)
    supported = frozenset(
        {module.__name__ for module in selected_modules}
        | {
            "sibyl.domains.shared.sports_artifacts",
            "sibyl.domains.nhl.data.fetcher",
            "sibyl.domains.mlb.ingestion.odds_backfill",
        }
    )
    _check_imports(_adapter(domain).__code__, supported)
    for module in selected_modules:
        definitions = {}
        for name, value in vars(module).items():
            if name.startswith("__") or name in {"logger", "_DATA_PATH", "_PARK_CACHE"}:
                continue
            _check_binding(value, supported)
            if isinstance(value, FunctionType) and (
                value.__module__ == module.__name__ or value.__module__.startswith("sibyl.")
            ):
                definitions[name] = _function(value)
            elif isinstance(value, type) and value.__module__.startswith("sibyl."):
                # NFLDatabase is a row-provider boundary, not a consumed formula.
                if value.__module__.endswith(".db"):
                    continue
                definitions[name] = _class(value)
            elif (
                isinstance(
                    value,
                    (
                        str,
                        bool,
                        int,
                        float,
                        Mapping,
                        tuple,
                        list,
                        set,
                        frozenset,
                        re.Pattern,
                        timezone,
                    ),
                )
                or value is None
            ):
                definitions[name] = _value(value)
        modules[module.__name__] = definitions
    from sibyl.domains.shared import sports_artifacts

    modules[sports_artifacts.__name__] = {
        name: _function(getattr(sports_artifacts, name))
        for name in ("_dependencies", "_evaluate", "materialize_features")
    }
    modules[sports_artifacts.__name__]["parse_and_evaluate_binding"] = _value(
        sports_artifacts.parse_and_evaluate
    )
    modules[sports_artifacts.__name__]["_ROW_FUNCTIONS"] = _value(sports_artifacts._ROW_FUNCTIONS)
    if domain == "nhl":
        # situational.py imports this lazily, so its actual source binding matters too.
        from sibyl.domains.nhl.data import fetcher

        modules[fetcher.__name__] = {
            name: _value(getattr(fetcher, name)) for name in ("TEAM_CONFERENCE", "TEAM_DIVISION")
        }
    return modules


def _instance(extractor: Any) -> dict[str, Any]:
    cls = type(extractor)
    result: dict[str, Any] = {"class": _class(cls), "settings": {}}
    excluded = _STATE.get(cls.__name__, {"db"})
    for name, value in vars(extractor).items():
        if name in excluded:
            continue
        if type(value).__module__.startswith("sibyl.domains.") and not dataclasses.is_dataclass(
            value
        ):
            result["settings"][name] = _instance(value)
        else:
            result["settings"][name] = _value(value)
    return result


def _make(domain: str, resources: Mapping[str, bytes], db: Any = None) -> Any:
    module = importlib.import_module(f"sibyl.domains.{domain}.features.extractor")
    cls = getattr(module, f"{domain.upper()}FeatureExtractor")
    if domain == "mlb":
        return cls(db, park_bytes=resources[PARK_FILE])
    return cls(db)


class NativeProfile:
    """Captured before extraction; checks actual workers before sealing evidence."""

    def __init__(self, domain: str, resources: Mapping[str, bytes]) -> None:
        from types import MappingProxyType

        self.domain = domain
        self.resources = MappingProxyType(dict(resources))
        self._extractors: list[Any] = []
        prototype = _make(domain, self.resources)
        body = {
            "version": PROFILE_VERSION,
            "domain": domain,
            "coverage": "loaded_python_native_extraction_config_resources:v1",
            "runtime": {
                "python": list(sys.version_info[:2]),
                "implementation": sys.implementation.name,
                "numpy": np.__version__,
                "pandas": pd.__version__,
            },
            "implementation": _hash(_implementation(domain)),
            "instance": _hash(_instance(prototype)),
            "resources": {k: hashlib.sha256(v).hexdigest() for k, v in self.resources.items()},
        }
        self._contract = {**body, "sha256": _hash(body)}
        self._adapter_digest = _hash(_function(_adapter(domain)))
        self.source_files = {
            m.__name__: hashlib.sha256(Path(m.__file__).read_bytes()).hexdigest()
            for m in _modules(domain)
        }

    @property
    def contract(self) -> dict[str, Any]:
        return dict(json.loads(_json(self._contract)))

    def new_extractor(self, db: Any = None) -> Any:
        self.assert_current()
        extractor = _make(self.domain, self.resources, db)
        if _hash(_instance(extractor)) != self._contract["instance"]:
            raise NativeProvenanceError(
                "native extractor configuration differs from captured profile"
            )
        self._extractors.append(extractor)
        return extractor

    def assert_current(self) -> None:
        digests = {k: hashlib.sha256(v).hexdigest() for k, v in self.resources.items()}
        if digests != self._contract["resources"]:
            raise NativeProvenanceError("captured native resource bytes changed")
        if _hash(_implementation(self.domain)) != self._contract["implementation"]:
            raise NativeProvenanceError("loaded native implementation changed")
        for extractor in self._extractors:
            if _hash(_instance(extractor)) != self._contract["instance"]:
                raise NativeProvenanceError("native extractor instance/configuration changed")

    def check_model(self, model: Any) -> None:
        self.assert_current()
        method = getattr(model, "_get_features" if self.domain == "nfl" else "_extract_features")
        function = getattr(method, "__func__", method)
        if (
            not isinstance(function, FunctionType)
            or _hash(_function(function)) != self._adapter_digest
        ):
            raise NativeProvenanceError("actual native model adapter differs from admitted profile")

    def check_extractor(self, extractor: Any) -> None:
        self.assert_current()
        if _hash(_instance(extractor)) != self._contract["instance"]:
            raise NativeProvenanceError("actual serving extractor differs from native profile")

    def save(self, directory: Path) -> None:
        self.assert_current()
        for name, data in self.resources.items():
            (directory / name).write_bytes(data)
        (directory / PROFILE_FILE).write_bytes(
            _json(
                {"contract": self.contract, "source_files_on_disk_evidence_only": self.source_files}
            )
        )


def capture_native_profile(domain: str) -> NativeProfile:
    resources = {}
    if domain == "mlb":
        from sibyl.domains.mlb.features import park

        resources[PARK_FILE] = park._DATA_PATH.read_bytes()
    try:
        return NativeProfile(domain, resources)
    except (ValueError, TypeError, KeyError) as exc:
        raise NativeProvenanceError(f"invalid native profile: {exc}") from exc


def read_native_contract(directory: Path, *, domain: str) -> dict[str, Any]:
    """Validate archived content integrity without asserting current compatibility."""
    try:
        contract = json.loads((directory / PROFILE_FILE).read_bytes())["contract"]
        fields = {
            "version",
            "domain",
            "coverage",
            "runtime",
            "implementation",
            "instance",
            "resources",
            "sha256",
        }
        if set(contract) != fields or domain not in _MODULES:
            raise NativeProvenanceError("malformed native profile fields/domain")
        for key in ("implementation", "instance", "sha256"):
            if (
                not isinstance(contract[key], str)
                or re.fullmatch("[0-9a-f]{64}", contract[key]) is None
            ):
                raise NativeProvenanceError("malformed native profile digest")
        if not isinstance(contract["runtime"], dict) or set(contract["runtime"]) != {
            "python",
            "implementation",
            "numpy",
            "pandas",
        }:
            raise NativeProvenanceError("malformed native runtime version profile")
        body = {k: v for k, v in contract.items() if k != "sha256"}
        expected = {PARK_FILE} if domain == "mlb" else set()
        if (
            contract["version"] != PROFILE_VERSION
            or contract["domain"] != domain
            or contract["coverage"] != "loaded_python_native_extraction_config_resources:v1"
            or set(contract["resources"]) != expected
            or _hash(body) != contract["sha256"]
        ):
            raise NativeProvenanceError("unsupported or corrupt native profile")
        for name in expected:
            if (
                hashlib.sha256((directory / name).read_bytes()).hexdigest()
                != contract["resources"][name]
            ):
                raise NativeProvenanceError("native resource digest mismatch")
        return dict(contract)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise NativeProvenanceError(f"invalid native profile: {exc}") from exc


def load_native_profile(
    directory: Path, *, domain: str, expected_sha256: str | None = None
) -> NativeProfile:
    contract = read_native_contract(directory, domain=domain)
    if expected_sha256 is not None and contract["sha256"] != expected_sha256:
        raise NativeProvenanceError("native snapshot differs from admitted artifact identity")
    resources = {name: (directory / name).read_bytes() for name in contract["resources"]}
    profile = NativeProfile(domain, resources)
    if profile.contract != contract:
        raise NativeProvenanceError(
            "native profile incompatible with loaded extraction implementation"
        )
    return profile


def native_prediction_metadata(profile: NativeProfile | None) -> dict[str, Any]:
    return {
        "native_provenance": "verified" if profile is not None else "unverified_legacy",
        "native_profile_sha256": profile.contract["sha256"] if profile is not None else None,
    }
