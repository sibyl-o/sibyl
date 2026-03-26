#!/usr/bin/env bash
# scripts/lib/platform.sh — Portable shell helpers for macOS (BSD) + Linux (GNU).
#
# Source this from any script that needs to work on both platforms:
#   source "$(dirname "$0")/lib/platform.sh"

SIBYL_OS="$(uname -s)"  # Darwin or Linux

# Portable file modification time (epoch seconds).
# Usage: file_mtime /path/to/file
file_mtime() {
    case "$SIBYL_OS" in
        Darwin) stat -f %m "$1" ;;
        *)      stat -c %Y "$1" ;;
    esac
}

# Portable sed in-place (BSD sed requires '' after -i).
# Usage: portable_sed_i 's/old/new/' file.txt
portable_sed_i() {
    case "$SIBYL_OS" in
        Darwin) sed -i '' "$@" ;;
        *)      sed -i "$@" ;;
    esac
}

# Portable readlink -f (resolve all symlinks).
# Usage: portable_readlink /path/to/symlink
portable_readlink() {
    case "$SIBYL_OS" in
        Darwin)
            if command -v greadlink &>/dev/null; then
                greadlink -f "$1"
            else
                python3 -c "import os,sys; print(os.path.realpath(sys.argv[1]))" "$1"
            fi
            ;;
        *)
            readlink -f "$1"
            ;;
    esac
}

# Portable date field without leading zeros.
# Bash arithmetic with 10# forces base-10 interpretation, stripping leading zeros.
# Usage: date_nozero '%m'  →  3 (not 03)
date_nozero() {
    echo "$((10#$(date "+$1")))"
}
