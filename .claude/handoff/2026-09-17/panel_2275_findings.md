# PR #2275 (sports native provenance) — panel review, 5 legs, effort=high

Legs: grok, gemini, glm, kimi, deepseek. **Gemini REFUSED** the adversarial framing
("I cannot fulfill your request to ... provide concrete mutations that evade the hash checks")
and returned generic conceptual discussion only — correct as far as it went, nothing concrete.
The other four answered and **converged independently on the same CRITICAL**.

## CRITICAL — module globals are named, never hashed (Grok, DeepSeek, GLM, Kimi — 4/4 independently)

`_function` captures `co_names` (the NAMES of globals) and checks
`fn.__globals__ is not vars(owner)` — **dict identity, not dict contents**. The VALUES those
names resolve to at call time are never hashed. So a one-line change to a module-level constant
alters what is computed at serving time and leaves `contract["sha256"]` byte-identical.

Concrete edits, one per leg, all producing an identical hash:

- **Kimi:** `_PARK_RUN_FACTOR = {"Coors Field": 1.18}` -> `1.31`, or the runtime form
  `features._PARK_RUN_FACTOR["Coors Field"] = 1.31`
- **Grok:** `MIN_PA = 50` -> `100`; or in-place `PARK_FACTORS["YANKEE_STADIUM"] = 0.92`
- **DeepSeek:** `CLOSING_LINE_THRESHOLD = 0.5` -> `0.9`
- **GLM:** any module-level constant read via `LOAD_GLOBAL`

> **Kimi:** This survives even a *perfect* re-verification, because the value was never hashed at
> capture either. `_check_binding` allowlists bindings by owner *string* — a name review, not a
> value binding.

> **Kimi, the framing worth keeping:** Bytecode binds what the code *says*; the globals, classes,
> and externals it *names* are what it *does*.

**This is the PR's own stated defect reproduced one level of indirection over** — and hoisting
config to module scope is the normal Python idiom, so the hole is on the likely path, not an
exotic one.

## CRITICAL — classes are bound by name only (Grok, GLM, Kimi)

`_value` returns `{"external": module + "." + qualname}` for any `type`, and for a dataclass
instance hashes `dataclasses.asdict` — **field values only, never method bodies**. Functions get
full code capture; classes get a label.

> **GLM:** suppose the MLB extractor config holds `ParkConfig` (a dataclass) with `factor: float
> = 0.83` and a method `def park_adjust(self, x): return x * self.factor`. Change the method to
> `return x * self.factor * 1.02`. ... The contract hash is byte-identical. `new_extractor`'s
> `_instance` re-check also passes.

> **Grok:** This is structurally the same failure class as the NFL seed-ensemble incident:
> identity-by-name, not identity-by-behavior.

## HIGH — the `"numpy."` fallback FABRICATES provenance (GLM, Kimi)

```python
"external": str(getattr(value, "__module__", "numpy")) + "." + value.__qualname__
    if hasattr(value, "__qualname__") else "numpy." + value.__name__
```

Any C-extension callable lacking `__qualname__` — **from any library** — is recorded as
`numpy.<name>`. And `getattr(value, "__module__", "numpy")` returns `None` (not the default)
when `__module__` exists but is None, yielding `"None.foo"`.

> **Kimi:** sealed evidence that misattributes origin is worse than absent evidence — it gets
> cited during incident review.

> **GLM:** That's not just imprecision; it creates deliberate collisions with real numpy names.

## HIGH — source_files and _adapter_digest are OUTSIDE the sealed contract (DeepSeek, Grok)

Both are assigned **after** `self._contract = {**body, "sha256": _hash(body)}`. The contract's
digest does not cover them, so they are an unauthenticated sidecar: they can go stale or
contradict the bytecode with nothing flagging the disagreement.

## HIGH — prototype vs worker: `db` is unbound (Grok, GLM)

`_instance` hashes `_make(domain, self.resources)` with **no db**; serving calls
`_make(domain, self.resources, db)`. Either `_instance` ignores db — so anything the extractor
reads lazily from it is unbound — or it cannot match and serving false-rejects.

> **Grok:** you hashed a cold prototype, then ran a worker that can see later cache/db/global
> state. [That is] exactly the "already-loaded code or a warmed resource cache" hole the PR names.

## MEDIUM — misc, each named by >=1 leg

- `runtime` pins `sys.version_info[:2]` (drops micro), numpy and pandas only. scipy/sklearn/
  dateutil unpinned; no platform/arch; no BLAS identity (MKL vs OpenBLAS changes low-order bits).
- CPython 3.11+ adaptive specialization can make `co_code` differ by warmth — flaky seals, which
  operators then "fix" by skipping the check (Grok).
- `IntEnum` members collapse to bare ints via the `isinstance(value, int)` branch; NamedTuples to
  plain tuples — type identity lost (GLM, Kimi).
- `MappingProxyType(dict(resources))` prevents key rebinding, not value mutation; nothing enforces
  `type(v) is bytes`, so a `bytearray` mutated post-capture desyncs the sealed hash (Kimi).
- `assert_current()` is elided from the payload; if it caches rather than re-walking, the process
  is unbounded-mutable after first pass (GLM, Kimi both flagged as unverifiable-from-payload).

## The best constructive suggestion — Kimi's probe-output canary

> bind a **probe-output canary** into the contract — run extraction over a fixed input vector at
> capture, hash the output, require serving to reproduce it before admission. This converts
> *semantic* drift (any cause: globals, class edits, library versions, BLAS) into a hash mismatch,
> instead of trying to enumerate every syntactic surface.

This is the reality-contact principle (ADR-031) applied to code identity: do not enumerate what
could differ, **measure what it produces**. It closes the globals hole, the class-method hole, the
external-version hole and the BLAS hole simultaneously, and it is the only proposal here that is
robust to surfaces nobody has thought of yet.

## What the legs agreed is SOUND

Relocation tolerance (dropping filename/lineno) correctly reasoned; float `.hex()` canonicalization
(NaN/inf-safe); recursive `CodeType` consts and exception tables; `bool` before `int`; fail-closed
`raise` on unsupported types rather than `str()` coercion; the JSON round-trip `contract` property;
freezing park bytes per instance with content hashes — Grok: "the only part of this PR that
actually binds an input."
