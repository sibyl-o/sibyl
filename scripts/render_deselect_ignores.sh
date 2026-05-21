#!/usr/bin/env bash
# Read .github/deselect-ttls.yaml and emit `--ignore=PATH` args for pytest.
#
# Companion to scripts/check_deselect_ttl.py. Single source of truth for
# which integration tests are deferred is the YAML; this script renders
# it into pytest's CLI shape so ci.yml's integration step doesn't have
# to duplicate the list.
#
# Tier-2 audit follow-up (2026-05-21).

set -uo pipefail

CONFIG="$(cd "$(dirname "$0")/.." && pwd)/.github/deselect-ttls.yaml"
if [ ! -f "$CONFIG" ]; then
    # No deferred entries — emit nothing (caller's `--ignore=` list is empty).
    exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "render-deselect-ignores: python3 missing; emitting empty list" >&2
    exit 0
fi

# Inline YAML parser — only needs the `ignores:` list of `- path: …`
# entries from .github/deselect-ttls.yaml. Original PyYAML-dependent
# version silently emitted an empty list in CI (where the integration
# job's `python3` lacks PyYAML), so deferred tests ran anyway and
# failed loudly. Schema is constrained by scripts/check_deselect_ttl.py
# so a small hand parser is enough — anything outside the expected
# shape is dropped.
python3 - "$CONFIG" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
in_ignores = False
current_path = None
for raw in path.read_text().splitlines():
    line = raw.rstrip()
    if not line or line.lstrip().startswith("#"):
        continue
    stripped = line.lstrip()
    indent = len(line) - len(stripped)
    if indent == 0:
        in_ignores = stripped.startswith("ignores:")
        continue
    if not in_ignores:
        continue
    if stripped.startswith("- "):
        if current_path:
            print(f"--ignore={current_path}")
        current_path = None
        kv = stripped[2:]
        if kv.startswith("path:"):
            current_path = kv.split(":", 1)[1].strip().strip('"').strip("'")
    elif stripped.startswith("path:"):
        current_path = stripped.split(":", 1)[1].strip().strip('"').strip("'")
if current_path:
    print(f"--ignore={current_path}")
PY
