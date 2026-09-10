#!/usr/bin/env python3
"""Content-signature index for the Claude auto-memory directory.

WHY: the auto-memory dir holds ~380 files, ~126 of them ``feedback_*``, and the
same lesson ("verify before asserting") exists under 21 distinct names — nine
files carry explicit "this is the 2nd/3rd time" markers. Nothing prevented a
22nd. This module is the shared recipe behind the PreToolUse write-gate
(``_claude_memory_write_gate.py``) and the operator CLI that collapses the
duplicates.

SIGNATURE RECIPE (deterministic; change it here and ONLY here)
  1. Decode as UTF-8 (undecodable bytes replaced), lowercase.
  2. Split a leading YAML frontmatter block (``---`` … ``---``). Take the
     ``description:`` value (surrounding quotes stripped).
  3. From the body, drop headings and blank lines, take the FIRST paragraph
     (lines up to the next blank line).
  4. Text = description + " " + first paragraph, with markdown punctuation
     (``# * _ ` > [ ] ( ) | ~``) and every non-``[a-z0-9']`` byte turned into a
     space.
  5. Tokens = ``[a-z][a-z0-9']{2,}`` (≥3 chars, must start with a letter),
     minus STOPWORDS.
  6. Top 12 tokens by (count desc, token asc); the surviving set is sorted
     alphabetically, joined with single spaces, sha256-hexed.

Two files share a signature only when their description + opening paragraph
say the same twelve content words. Two different lessons CAN collide there
("cache allows reads; db denies writes" ↔ the swap), so the gate confirms a
collision with :func:`jaccard` over :func:`content_tokens` — the FULL
content-word set of each file — and blocks only at overlap ≥ 0.5. A
paraphrase evades both; ``--report-duplicates --near J`` is the human pass.

CLI::

    memory_signature_index.py --rebuild                 # rewrite .signatures.json
    memory_signature_index.py --report-duplicates       # exact-signature groups
    memory_signature_index.py --report-duplicates --near 0.5   # + Jaccard ≥ 0.5 pairs
    memory_signature_index.py --memory-dir <dir> …      # override the target dir

``just memory-index`` runs ``--rebuild`` against the derived memory dir. The
write-gate builds the index lazily under a time budget and skips its
signature rule when the budget is exceeded — a full rebuild belongs offline.

Index file: ``<memory dir>/.signatures.json`` = ``{signature: filename}``,
written atomically (a uniquely-named temp file in the same dir + ``os.replace``,
so two concurrent first Writes cannot tear or clobber each other's temp). When
several files share a signature at rebuild time the alphabetically-first
filename is kept (the report shows every member).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

INDEX_NAME = ".signatures.json"
LOCK_NAME = ".signatures.lock"
TOP_N = 12
#: The memory index file is never a lesson; it is exempt from signatures.
EXEMPT_FILES = frozenset({"MEMORY.md"})

STOPWORDS = frozenset(
    """
    a about above after again against all also always am an and any are aren't as at
    be because been before being below between both but by can can't cannot could
    couldn't did didn't do does doesn't doing don't down during each even every few
    for from further get gets got had hadn't has hasn't have haven't having he he'd
    he'll he's her here here's hers herself him himself his how how's i i'd i'll i'm
    i've if in into is isn't it it's its itself just let's may me might more most
    much must mustn't my myself never no nor not now of off on once one only or other
    ought our ours ourselves out over own same shan't she she'd she'll she's should
    shouldn't since so some still such than that that's the their theirs them
    themselves then there there's these they they'd they'll they're they've this those
    through to too under until up upon us very via was wasn't we we'd we'll we're
    we've were weren't what what's when when's where where's which while who who's whom
    why why's will with won't would wouldn't yes yet you you'd you'll you're you've
    your yours yourself yourselves
    the's it'll also already another back been being both came come does done etc
    first found gave give given goes going gone made make makes making many need
    needs new next non old per put rather really said say says see seen set
    take taken than then things think though three time times two use used using
    want way ways well went whether within without
    """.split()
)

_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_TOKEN = re.compile(r"[a-z][a-z0-9']{2,}")
_MD_PUNCT = re.compile(r"[#*_`>\[\]()|~]")
_NON_WORD = re.compile(r"[^a-z0-9']+")


def split_frontmatter(text: str) -> tuple[str, str]:
    """Return ``(frontmatter, body)``; frontmatter is ``""`` when absent."""
    m = _FRONTMATTER.match(text)
    if not m:
        return "", text
    return m.group(1), text[m.end() :]


def description_of(text: str) -> str:
    """The frontmatter ``description:`` value (lowercased, quotes stripped), or ``""``."""
    fm, _ = split_frontmatter(text.lower())
    for line in fm.splitlines():
        if line.startswith("description:"):
            val = line[len("description:") :].strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            return val.strip()
    return ""


def first_paragraph(body: str) -> str:
    """First non-heading paragraph of a lowercased markdown body."""
    para: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            if para:
                break
            continue
        if stripped.startswith("#"):
            continue
        para.append(stripped)
    return " ".join(para)


def _tokens(text: str) -> list[str]:
    cleaned = _NON_WORD.sub(" ", _MD_PUNCT.sub(" ", text.lower()))
    return [t for t in _TOKEN.findall(cleaned) if t not in STOPWORDS]


def signature_tokens(text: str) -> list[str]:
    """The sorted top-``TOP_N`` content tokens of ``text`` (see the recipe above)."""
    lowered = text.lower()
    desc = description_of(lowered)
    _, body = split_frontmatter(lowered)
    para = first_paragraph(body)
    counts = Counter(_tokens(f"{desc} {para}"))
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]
    return sorted(tok for tok, _ in ranked)


def content_tokens(text: str) -> set[str]:
    """The FULL content-word set of a file (frontmatter + body, stopwords removed) —
    the basis for the Jaccard confirmation of a signature collision."""
    return set(_tokens(text))


def content_overlaps(
    memory_dir: Path,
    tokens: set[str],
    exclude: str | None = None,
    budget_s: float | None = None,
) -> list[tuple[float, str]] | None:
    """``(jaccard, filename)`` for EVERY memory file, best first — None over budget.

    The write-gate used to compute Jaccard only after an exact SIGNATURE hit, so
    a paraphrase that changed the opening paragraph's top-12 words skipped the
    confirmation entirely (round 2, R14). ~380 token sets is cheap; comparing
    against all of them is the whole gate.
    """
    t0 = time.monotonic()
    out: list[tuple[float, str]] = []
    for p in memory_files(memory_dir):
        if budget_s is not None and time.monotonic() - t0 > budget_s:
            return None
        if exclude is not None and p.name == exclude:
            continue
        try:
            other = content_tokens(p.read_bytes().decode("utf-8", errors="replace"))
        except OSError:
            continue
        out.append((jaccard(tokens, other), p.name))
    out.sort(key=lambda t: (-t[0], t[1]))
    return out


def jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def signature_of_text(text: str) -> str:
    return hashlib.sha256(" ".join(signature_tokens(text)).encode("utf-8")).hexdigest()


def signature_of_file(path: Path) -> str:
    return signature_of_text(path.read_bytes().decode("utf-8", errors="replace"))


def memory_files(memory_dir: Path) -> list[Path]:
    return sorted(p for p in memory_dir.glob("*.md") if p.is_file() and p.name not in EXEMPT_FILES)


def build_index(memory_dir: Path, budget_s: float | None = None) -> dict[str, str] | None:
    """``{signature: filename}`` over every memory ``.md`` (first name wins on a tie).

    With ``budget_s`` the build is abandoned — returning None, never a partial
    index — once ``time.monotonic()`` has advanced past the budget.
    """
    t0 = time.monotonic()
    index: dict[str, str] = {}
    for p in memory_files(memory_dir):
        if budget_s is not None and time.monotonic() - t0 > budget_s:
            return None
        try:
            sig = signature_of_file(p)
        except OSError:
            continue
        index.setdefault(sig, p.name)
    return index


def load_index(memory_dir: Path) -> dict[str, str] | None:
    path = memory_dir / INDEX_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return {str(k): str(v) for k, v in data.items()}


def save_index(memory_dir: Path, index: dict[str, str]) -> None:
    """Atomic write: a uniquely-named temp file in the same dir + ``os.replace``, so a
    crashed hook never leaves a torn index and two concurrent writers never share
    a temp path."""
    path = memory_dir / INDEX_NAME
    fd, tmp_name = tempfile.mkstemp(prefix=".signatures.", suffix=".tmp", dir=str(memory_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(index, indent=1, sort_keys=True) + "\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def index_lock(memory_dir: Path, timeout_s: float = 5.0) -> Iterator[bool]:
    """Hold an exclusive ``flock`` on ``<memory dir>/.signatures.lock``.

    :func:`save_index` is atomic per WRITE, which stops a torn file but not a
    LOST UPDATE: two hooks that both read the index, each add their own entry
    and each replace the file leave one entry gone (OpenAI, R21). The whole
    read-modify-write runs under this lock instead.

    Yields False when the lock could not be taken within ``timeout_s`` — the
    caller then skips the index UPDATE rather than blocking a session; a hook
    that waits is worse than an index that is one entry stale (``just
    memory-index`` rebuilds it).
    """
    path = memory_dir / LOCK_NAME
    fh = None
    try:
        fh = path.open("a+")
    except OSError:
        yield False
        return
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        try:
            yield True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def load_or_build_index(memory_dir: Path, budget_s: float | None = None) -> dict[str, str] | None:
    """The on-disk index, else a fresh build (saved) — None when the build ran out of budget."""
    index = load_index(memory_dir)
    if index is None:
        index = build_index(memory_dir, budget_s=budget_s)
        if index is not None:
            save_index(memory_dir, index)
    return index


def duplicate_groups(memory_dir: Path) -> list[list[str]]:
    """Filenames grouped by identical signature (groups of ≥2 only)."""
    by_sig: dict[str, list[str]] = {}
    for p in memory_files(memory_dir):
        try:
            by_sig.setdefault(signature_of_file(p), []).append(p.name)
        except OSError:
            continue
    return sorted([sorted(v) for v in by_sig.values() if len(v) > 1])


def near_duplicate_pairs(memory_dir: Path, threshold: float) -> list[tuple[float, str, str]]:
    """Pairs whose signature token sets overlap with Jaccard ≥ ``threshold``."""
    toks: dict[str, set[str]] = {}
    for p in memory_files(memory_dir):
        try:
            toks[p.name] = set(signature_tokens(p.read_bytes().decode("utf-8", errors="replace")))
        except OSError:
            continue
    names = sorted(toks)
    pairs: list[tuple[float, str, str]] = []
    for i, a in enumerate(names):
        sa = toks[a]
        if not sa:
            continue
        for b in names[i + 1 :]:
            sb = toks[b]
            if not sb:
                continue
            j = jaccard(sa, sb)
            if j >= threshold:
                pairs.append((round(j, 3), a, b))
    pairs.sort(key=lambda t: (-t[0], t[1], t[2]))
    return pairs


def default_memory_dir() -> Path:
    """``$SIBYL_MEMORY_DIR`` else ``$CLAUDE_CONFIG_DIR/projects/<slug of main checkout>/memory``."""
    env = os.environ.get("SIBYL_MEMORY_DIR")
    if env:
        return Path(env)
    here = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd())
    root = here
    try:
        common = subprocess.run(
            ["git", "-C", str(here), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
        if common:
            c = Path(common)
            root = (c if c.is_absolute() else (here / c).resolve()).parent.resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(root))
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude"))
    return base / "projects" / slug / "memory"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="memory_signature_index", description=__doc__.split("\n\n")[0]
    )
    ap.add_argument(
        "--memory-dir", type=Path, default=None, help="auto-memory dir (default: derived)"
    )
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--rebuild", action="store_true", help="rewrite <dir>/.signatures.json")
    g.add_argument(
        "--report-duplicates", action="store_true", help="print groups sharing a signature"
    )
    ap.add_argument(
        "--near",
        type=float,
        default=None,
        metavar="J",
        help="with --report-duplicates: also list pairs with Jaccard token overlap >= J",
    )
    args = ap.parse_args(argv)

    memory_dir = args.memory_dir or default_memory_dir()
    if not memory_dir.is_dir():
        print(f"memory dir not found: {memory_dir}", file=sys.stderr)
        return 2

    if args.rebuild:
        index = build_index(memory_dir)
        assert index is not None  # no budget ⇒ never None
        save_index(memory_dir, index)
        n_files = len(memory_files(memory_dir))
        print(f"rebuilt {memory_dir / INDEX_NAME}: {len(index)} signatures over {n_files} files")
        return 0

    groups = duplicate_groups(memory_dir)
    n_files = len(memory_files(memory_dir))
    print(f"memory dir: {memory_dir}  ({n_files} files)")
    print(f"exact-signature duplicate groups: {len(groups)}")
    for grp in groups:
        print(f"  [{len(grp)}] " + "  ".join(grp))
    if args.near is not None:
        pairs = near_duplicate_pairs(memory_dir, args.near)
        print(f"near-duplicate pairs (Jaccard >= {args.near}): {len(pairs)}")
        for j, a, b in pairs:
            print(f"  {j:.2f}  {a}  ~  {b}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
