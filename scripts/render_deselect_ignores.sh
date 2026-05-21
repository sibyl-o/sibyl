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

python3 - "$CONFIG" <<'PY'
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    # PyYAML unavailable — fail quiet (caller handles empty result).
    sys.exit(0)

path = Path(sys.argv[1])
data = yaml.safe_load(path.read_text()) or {}
for entry in data.get("ignores", []) or []:
    p = entry.get("path") if isinstance(entry, dict) else None
    if p:
        print(f"--ignore={p}")
PY
