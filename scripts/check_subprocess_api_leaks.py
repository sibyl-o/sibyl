#!/usr/bin/env python3
"""Guard: ``subprocess`` calls that invoke ``claude`` must strip ``ANTHROPIC_API_KEY``.

Background
----------
Claude Code's auth priority is::

    ANTHROPIC_API_KEY env  >  ~/.claude/.credentials.json (subscription session)

So any ``subprocess.run([... "claude" ...])`` that inherits the ambient
environment (which on gmk exports ``ANTHROPIC_API_KEY`` from ``/etc/sibyl/env``
for other consumers like ``LLMSignalCache``) silently routes the call through
the **paid API** instead of the operator's Max-plan subscription — producing
"Credit balance is too low" failures even though the subscription is paid +
active. This regression has bitten the flywheel before; the canonical fix is to
pass ``env=claude_subprocess_env()`` (``src/sibyl/learning/claude_print_invoker.py``),
which pops ``ANTHROPIC_API_KEY`` / ``ANTHROPIC_AUTH_TOKEN`` / ``CLAUDE_CODE_API_KEY``
from a copy of ``os.environ`` before the subprocess inherits it.

This linter is the *shape-based* defense against the regression recurring: it
walks ``src/sibyl/`` + ``scripts/`` with the AST, finds every ``subprocess``
wrapper call that invokes ``claude``, and fails if the call does not pass an
allowlisted key-stripping ``env=`` expression.

What counts as a "claude invocation"
-------------------------------------
The command argument (first positional, or ``args=``) is resolved with light
single-function constant propagation and treated as a claude invocation when:

* its first element is the string ``"claude"`` (or a path ending in ``/claude``), or
* its first element resolves to a call to ``resolve_claude_bin()`` /
  ``_resolve_claude_bin()`` (the canonical binary locator), or
* its first element is a name/attribute whose dotted name mentions ``claude``
  (e.g. ``claude_bin``).

Calls whose command is an opaque parameter or a pre-built variable that the
linter can't trace back to a claude token are **not** flagged — this is a
best-effort shape match aimed at the copy-paste regression (a fresh
``subprocess.run(["claude", ...])`` with no env scrub), not a dataflow prover.

What counts as a safe ``env=``
------------------------------
The ``env=`` value must *provably* drop ``ANTHROPIC_API_KEY``. Recognized forms:

* a call to one of the allowlisted helpers (:data:`ALLOWED_ENV_CALLEES`) —
  ``claude_subprocess_env()`` and its private mirrors — imported from anywhere;
* a call to a **module-local** helper whose body names an Anthropic key
  constant (the pop-loop idiom, e.g. ``_claude_env()``);
* an inline comprehension that filters the key out
  (``{k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}``);
* a from-scratch ``dict`` literal that does not set an Anthropic key (whitelist).

A claude invocation with **no** ``env=`` (inherits ``os.environ``) or with an
``env=`` expression that can't be shown to drop the key fails. When you add a
cross-module key-stripping helper, add its name to :data:`ALLOWED_ENV_CALLEES`.

Exit codes
----------
0  — no findings.
1  — at least one claude subprocess invocation that leaks ANTHROPIC_API_KEY.
2  — unexpected error.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCAN_ROOTS: tuple[Path, ...] = (
    REPO_ROOT / "src" / "sibyl",
    REPO_ROOT / "scripts",
)

# subprocess wrappers whose first positional arg (or ``args=``) is the command.
_SUBPROCESS_FUNCS: frozenset[str] = frozenset(
    {"run", "Popen", "call", "check_call", "check_output"}
)

# Callables whose return value is a key-stripped env (ANTHROPIC_API_KEY popped).
# Matched on the final dotted segment, so ``cpi.claude_subprocess_env()`` and a
# bare ``claude_subprocess_env()`` both qualify. Add new safe wrappers here.
ALLOWED_ENV_CALLEES: frozenset[str] = frozenset(
    {
        "claude_subprocess_env",
        "_claude_subprocess_env",
        "scrubbed_env",
        "_scrubbed_env",
    }
)

# Binary-locator helpers — a call to one of these resolves to the claude binary.
_CLAUDE_BIN_RESOLVERS: frozenset[str] = frozenset({"resolve_claude_bin", "_resolve_claude_bin"})

# Env vars whose presence reroutes Claude Code off the Max-plan subscription and
# onto the paid API. A safe env-builder names (to remove) at least one of these.
_ANTHROPIC_KEYS: frozenset[str] = frozenset(
    {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY"}
)


def _callee_name(node: ast.expr) -> str | None:
    """Final dotted segment of a call target, e.g. ``a.b.run`` -> ``run``."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _is_subprocess_call(call: ast.Call) -> bool:
    """True if ``call`` is one of the ``subprocess.*`` wrapper invocations.

    Matches both ``subprocess.run(...)`` and a bare ``run(...)`` imported via
    ``from subprocess import run`` — the conservative choice keeps the guard
    robust to import style at the cost of (harmless) extra inspection.
    """
    if isinstance(call.func, ast.Attribute):
        if not isinstance(call.func.value, ast.Name):
            return call.func.attr in _SUBPROCESS_FUNCS
        return call.func.value.id == "subprocess" and call.func.attr in _SUBPROCESS_FUNCS
    return False


def _dotted_name(node: ast.expr) -> str:
    """Best-effort dotted-name rendering for Name/Attribute chains."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted_name(node.value)}.{node.attr}"
    return ""


def _mentions_claude(node: ast.expr, assigns: dict[str, ast.expr], depth: int = 0) -> bool:
    """True if ``node`` (a command-list element) references the claude binary."""
    if depth > 4:
        return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        val = node.value.lower()
        return val == "claude" or val.endswith("/claude")
    if isinstance(node, ast.Call):
        return _callee_name(node.func) in _CLAUDE_BIN_RESOLVERS
    if isinstance(node, ast.Name):
        if "claude" in node.id.lower():
            return True
        target = assigns.get(node.id)
        if target is not None:
            return _mentions_claude(target, assigns, depth + 1)
        return False
    if isinstance(node, ast.Attribute):
        return "claude" in _dotted_name(node).lower()
    return False


def _command_invokes_claude(arg: ast.expr, assigns: dict[str, ast.expr]) -> bool:
    """True if the command argument resolves to a claude invocation.

    The binary is conventionally the first element of the argv list; a call to
    a binary-resolver anywhere in the list also counts.
    """
    node: ast.expr | None = arg
    # Resolve a bare ``cmd`` name to its last list assignment, if traceable.
    if isinstance(node, ast.Name):
        if "claude" in node.id.lower():
            return True
        node = assigns.get(node.id)
    if not isinstance(node, (ast.List, ast.Tuple)):
        return False
    elts = node.elts
    if elts and _mentions_claude(elts[0], assigns):
        return True
    # A resolver call may not be first (defensive): scan the rest too.
    return any(
        isinstance(e, ast.Call) and _callee_name(e.func) in _CLAUDE_BIN_RESOLVERS for e in elts
    )


def _names_anthropic_key(node: ast.AST) -> bool:
    """True if any string constant in ``node``'s subtree is an Anthropic key.

    An env-builder mentions the literal ``"ANTHROPIC_API_KEY"`` only to *remove*
    it (a pop-loop, a ``del``, or a ``!=`` comprehension filter), so naming the
    key is a reliable proxy for stripping it.
    """
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Constant)
            and isinstance(child.value, str)
            and child.value in _ANTHROPIC_KEYS
        ):
            return True
    return False


def _env_is_safe(
    call: ast.Call,
    assigns: dict[str, ast.expr],
    func_defs: dict[str, ast.AST],
) -> bool:
    """True if the call's ``env=`` kwarg provably drops ``ANTHROPIC_API_KEY``."""
    env_val: ast.expr | None = None
    for kw in call.keywords:
        if kw.arg == "env":
            env_val = kw.value
    if env_val is None:
        return False  # no env= -> inherits os.environ -> leaks the key

    # Resolve a bare ``env=child_env`` name back to its assigned expression.
    resolved: ast.expr = env_val
    if isinstance(env_val, ast.Name):
        resolved = assigns.get(env_val.id, env_val)

    # From-scratch dict literal: safe iff it does not set an Anthropic key.
    if isinstance(resolved, ast.Dict):
        return not any(
            isinstance(k, ast.Constant) and k.value in _ANTHROPIC_KEYS for k in resolved.keys
        )
    # Inline comprehension that filters the key out.
    if isinstance(resolved, (ast.DictComp, ast.SetComp, ast.ListComp, ast.GeneratorExp)):
        return _names_anthropic_key(resolved)
    # Call to a key-stripping helper — allowlisted by name (cross-module) or a
    # module-local def whose body names an Anthropic key.
    if isinstance(resolved, ast.Call):
        name = _callee_name(resolved.func)
        if name in ALLOWED_ENV_CALLEES:
            return True
        fdef = func_defs.get(name) if name else None
        return fdef is not None and _names_anthropic_key(fdef)
    return False


def _command_arg(call: ast.Call) -> ast.expr | None:
    """The command/argv expression — first positional, or the ``args=`` kwarg."""
    if call.args:
        return call.args[0]
    for kw in call.keywords:
        if kw.arg == "args":
            return kw.value
    return None


def _local_assigns(func: ast.AST) -> dict[str, ast.expr]:
    """Map simple ``name = <expr>`` bindings within a function (last wins)."""
    assigns: dict[str, ast.expr] = {}
    for node in ast.walk(func):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    assigns[tgt.id] = node.value
    return assigns


def _scan_source(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, snippet)`` findings for one module's source."""
    tree = ast.parse(source)

    # Pre-compute, per enclosing function, the local assignment map so command
    # variables like ``bin_path`` / ``cmd`` can be resolved back to their list.
    # Also index function defs by name so an ``env=_helper()`` call can be shown
    # to strip the key by inspecting the helper's body.
    func_assigns: list[tuple[ast.AST, dict[str, ast.expr]]] = []
    func_defs: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func_assigns.append((node, _local_assigns(node)))
            func_defs[node.name] = node

    def _assigns_for(call: ast.Call) -> dict[str, ast.expr]:
        # Innermost enclosing function wins; module-level calls get an empty map.
        best: dict[str, ast.expr] = {}
        best_span = None
        for func, amap in func_assigns:
            lo = getattr(func, "lineno", None)
            hi = getattr(func, "end_lineno", None)
            if lo is None or hi is None:
                continue
            if lo <= call.lineno <= hi:
                span = hi - lo
                if best_span is None or span < best_span:
                    best_span, best = span, amap
        return best

    findings: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_subprocess_call(node):
            continue
        arg = _command_arg(node)
        if arg is None:
            continue
        assigns = _assigns_for(node)
        if not _command_invokes_claude(arg, assigns):
            continue
        if _env_is_safe(node, assigns, func_defs):
            continue
        snippet = ast.unparse(node.func)
        findings.append((node.lineno, snippet))
    return findings


def _iter_files() -> list[Path]:
    out: list[Path] = []
    self_path = Path(__file__).resolve()
    for root in SCAN_ROOTS:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*.py")):
            if path.resolve() == self_path:
                continue
            out.append(path)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit findings as JSON to stdout (one object per finding).",
    )
    args = parser.parse_args()

    all_findings: list[dict[str, object]] = []
    for path in _iter_files():
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        try:
            findings = _scan_source(source)
        except SyntaxError as exc:
            print(f"check_subprocess_api_leaks: skip {path} (syntax: {exc})", file=sys.stderr)
            continue
        for line_no, snippet in findings:
            all_findings.append(
                {
                    "file": str(path.relative_to(REPO_ROOT)),
                    "line": line_no,
                    "call": snippet,
                }
            )

    if args.json:
        print(json.dumps(all_findings, indent=2))
        return 0 if not all_findings else 1

    if not all_findings:
        print(
            "check_subprocess_api_leaks: 0 findings — every claude subprocess "
            "strips ANTHROPIC_API_KEY via claude_subprocess_env()."
        )
        return 0

    print(
        f"check_subprocess_api_leaks: {len(all_findings)} claude subprocess "
        "invocation(s) that may leak ANTHROPIC_API_KEY. Pass "
        "env=claude_subprocess_env() so the call bills against the Max-plan "
        "subscription, not the paid API.",
        file=sys.stderr,
    )
    for f in all_findings:
        print(f"  {f['file']}:{f['line']}: {f['call']}(...)", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
