"""Extract .result text from a `claude -p --output-format json` envelope.

Helper for shell scripts that pipe claude CLI output through. Stripped
out of inline `python3 -c` because Python 3.13 made f-string quoting
strict and `2>/dev/null` was hiding the SyntaxError.

Usage:
    claude -p --output-format json ... | python3 _extract_claude_result.py
Exit codes:
    0  result printed to stdout
    1  parse / error envelope / empty result
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    raw = sys.stdin.read()
    try:
        env = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"ERROR parsing claude output: {exc}", file=sys.stderr)
        return 1
    if env.get("is_error"):
        result = env.get("result", "")
        print(f"ERROR: claude is_error=true result={result}", file=sys.stderr)
        return 1
    result = (env.get("result") or "").strip()
    if result.startswith("```"):
        result = result.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    if not result:
        print("ERROR: empty result", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
