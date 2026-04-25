#!/usr/bin/env bash
# Build the OCaml Sibyl-DX derivatives engine.
#
# Run on the GMK production host (the dev Mac doesn't have opam configured
# the same way) before enabling sibyl-dx-paper.service or
# sibyl-dx-deribit-paper.service. Idempotent — safe to re-run.
#
# Prereqs:
#   - opam switch . 5.4.1 already created and dependencies installed
#     (`opam install . --deps-only --with-test` once at host bootstrap).
#   - Repository checked out at /home/sibyl/sibyl (paths in the systemd
#     units assume this layout).
#
# Usage:
#   bash deploy/scripts/build_ocaml_dx.sh           # default: build only
#   bash deploy/scripts/build_ocaml_dx.sh --test    # build + run tests
#
# Exits non-zero if dune build fails.

set -euo pipefail

REPO_ROOT="${REPO_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
OCAML_DIR="${REPO_ROOT}/ocaml"

if [ ! -d "${OCAML_DIR}" ]; then
    echo "ERROR: ${OCAML_DIR} not found." >&2
    exit 1
fi

cd "${OCAML_DIR}"

# Bring the local opam switch onto PATH. `eval $(opam env)` is the
# canonical incantation — it sets OPAM_SWITCH_PREFIX, PATH, etc.
if ! command -v opam >/dev/null 2>&1; then
    echo "ERROR: opam not on PATH. Install opam first." >&2
    exit 1
fi
eval "$(opam env)"

echo "[build_ocaml_dx] Switch: $(opam switch show 2>/dev/null || echo unknown)"
echo "[build_ocaml_dx] dune: $(dune --version 2>/dev/null || echo MISSING)"
echo "[build_ocaml_dx] Building bin/main.exe..."
dune build bin/main.exe

if [ "${1:-}" = "--test" ]; then
    echo "[build_ocaml_dx] Running dune test (full suite)..."
    dune test
fi

# Sanity: confirm the binary lands where systemd expects it.
BIN_PATH="${OCAML_DIR}/_build/default/bin/main.exe"
if [ ! -x "${BIN_PATH}" ]; then
    echo "ERROR: built binary not at ${BIN_PATH}" >&2
    exit 2
fi
echo "[build_ocaml_dx] OK: ${BIN_PATH}"
