"""Festina post-run Claude review dispatcher.

Triggered by ``ExecStopPost=`` on ``sibyl-festina-run.service``: when
the weekly Festina run finishes, this script:

1. Reads the latest ``festina_runs`` row + the previous one (for diff).
2. Pulls the last 14 days of lessons from the lessons store.
3. Builds a structured prompt + a manifest at
   ``data/festina_dispatch/<run_id>.json`` (dedup so re-fires of the
   timer don't re-spawn).
4. Forks itself in ``--worker`` mode — the worker invokes Claude
   non-interactively, captures the review markdown to
   ``data/festina/review_<run_id>.md``, and posts a Telegram digest.

The dispatcher returns immediately (detaches the worker) so the
systemd unit's stop transition isn't gated on Claude latency.

Skipping
--------
* ``SIBYL_FESTINA_REVIEW_DISABLED=1`` — short-circuit the dispatch.
* ``--dry-run`` — build manifest + show prompt; do not spawn worker.

Note: while this script lifts shapes (manifest + dedup + detached
spawn) from ``ci_fail_dispatch.py``, the prompt + post-run Telegram
delivery are festina-specific. A shared base will land later if a
third event source needs the same primitive.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("sibyl.festina_review_dispatch")

DEFAULT_DISPATCH_DIR = Path("data/festina_dispatch")
DEFAULT_REVIEW_DIR = Path("data/festina")


# Pinned binary path: SIBYL_CLAUDE_CLI_BIN env > /home/sibyl/.local/bin/claude
# > PATH lookup. Avoids systemd-context PATH issues that previously caused
# `claude --print` invocations to exit 1 (Phase 1 of stabilization plan).
def _resolve_claude_bin_default() -> str:
    import shutil

    override = os.environ.get("SIBYL_CLAUDE_CLI_BIN")
    if override and Path(override).is_file():
        return override
    pinned = "/home/sibyl/.local/bin/claude"
    if Path(pinned).is_file():
        return pinned
    return shutil.which("claude") or "claude"


DEFAULT_FIXER_CMD = f"{_resolve_claude_bin_default()} --print --dangerously-skip-permissions"

# Safe upper bound on context size we feed Claude. Lessons + leaderboard
# diff can balloon past this if the operator went wild for a week — cap
# at ~30 KB so the prompt fits comfortably under any model's window.
MAX_CONTEXT_BYTES = 30_000

# Top-N movers attached to the prompt by default.
DEFAULT_TOP_N = 10


@dataclass
class FestinaReviewManifest:
    """Self-contained record of one festina-review dispatch event."""

    schema_version: int
    run_id: int
    run_at: str
    prev_run_id: int | None
    prev_run_at: str | None
    config_hash: str
    n_tickers: int
    n_sources: int
    notes: str
    triggered_at: str
    top_movers: list[dict[str, Any]]
    new_arrivals: list[str]
    departures: list[str]
    lesson_count: int
    prompt: str
    review_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ─── Pure helpers (unit-tested) ─────────────────────────────────────────


def _have(binary: str) -> bool:
    return shutil.which(binary) is not None


def manifest_path(dispatch_dir: Path, run_id: int) -> Path:
    return dispatch_dir / f"{int(run_id)}.json"


def review_path(review_dir: Path, run_id: int) -> Path:
    return review_dir / f"review_{int(run_id)}.md"


def already_dispatched(dispatch_dir: Path, run_id: int) -> bool:
    return manifest_path(dispatch_dir, run_id).is_file()


def write_manifest(dispatch_dir: Path, manifest: FestinaReviewManifest) -> Path:
    dispatch_dir.mkdir(parents=True, exist_ok=True)
    path = manifest_path(dispatch_dir, manifest.run_id)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest.to_dict(), indent=2, default=str))
    os.replace(tmp, path)
    return path


def load_manifest(path: Path) -> FestinaReviewManifest:
    data = json.loads(path.read_text())
    return FestinaReviewManifest(**data)


def _scores_dict(scores_field: Any) -> dict[str, dict[str, Any]]:
    """Coerce a festina_runs.scores JSONB column to ``{ticker: {...}}``.

    The column is JSONB in PG (already a dict in psycopg) but tests
    sometimes pass a JSON-encoded string. Tolerate both shapes.
    """
    if isinstance(scores_field, str):
        try:
            scores_field = json.loads(scores_field)
        except json.JSONDecodeError:
            return {}
    if not isinstance(scores_field, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for ticker, raw in scores_field.items():
        if isinstance(raw, dict):
            out[str(ticker)] = raw
    return out


def compute_diff(
    current_scores: dict[str, dict[str, Any]],
    previous_scores: dict[str, dict[str, Any]],
    *,
    top_n: int = DEFAULT_TOP_N,
    score_field: str = "composite",
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Return (top_movers, new_arrivals, departures).

    * ``top_movers`` — ``top_n`` tickers by absolute change in
      ``score_field``, each row carrying ``ticker, prev, curr, delta``.
    * ``new_arrivals`` — sorted list of tickers in current but not prior.
    * ``departures`` — sorted list of tickers in prior but not current.
    """
    movers: list[dict[str, Any]] = []
    cur_keys = set(current_scores)
    prev_keys = set(previous_scores)

    for ticker in sorted(cur_keys & prev_keys):
        try:
            curr = float(current_scores[ticker].get(score_field) or 0.0)
            prev = float(previous_scores[ticker].get(score_field) or 0.0)
        except (TypeError, ValueError):
            continue
        delta = curr - prev
        movers.append(
            {
                "ticker": ticker,
                "prev": round(prev, 4),
                "curr": round(curr, 4),
                "delta": round(delta, 4),
            }
        )
    movers.sort(key=lambda r: abs(r["delta"]), reverse=True)
    return (
        movers[: int(top_n)],
        sorted(cur_keys - prev_keys),
        sorted(prev_keys - cur_keys),
    )


def truncate_lessons_block(text: str, *, max_bytes: int = MAX_CONTEXT_BYTES) -> str:
    """Drop oldest lessons until the block fits in the byte budget."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    keep = raw[-max_bytes:]
    s = keep.decode("utf-8", errors="replace")
    if "\n" in s:
        s = s.split("\n", 1)[1]
    return f"...[older lessons truncated]...\n{s}"


def format_movers(movers: list[dict[str, Any]]) -> str:
    if not movers:
        return "(no overlap with prior run; treat as a fresh slate)"
    lines = []
    for m in movers:
        sign = "+" if m["delta"] >= 0 else ""
        lines.append(
            f"  - {m['ticker']:6s} {m['prev']:+.3f} → {m['curr']:+.3f} ({sign}{m['delta']:+.3f})"
        )
    return "\n".join(lines)


def format_lessons(lessons: list[dict[str, Any]]) -> str:
    if not lessons:
        return "(no lessons in the last 14 days)"
    lines = []
    for ll in lessons:
        kind = ll.get("kind", "?")
        source = ll.get("source", "?")
        ts = (ll.get("created_at") or "")[:19]
        summary = (ll.get("summary") or "").strip().replace("\n", " ")
        lines.append(f"  - [{ts}] [{kind}] [{source}] {summary}")
    return "\n".join(lines)


def build_prompt(
    *,
    run_id: int,
    run_at: str,
    prev_run_id: int | None,
    prev_run_at: str | None,
    n_tickers: int,
    n_sources: int,
    config_hash: str,
    top_movers: list[dict[str, Any]],
    new_arrivals: list[str],
    departures: list[str],
    lessons: list[dict[str, Any]],
    review_path_str: str,
) -> str:
    """Seed prompt for the post-run review session.

    Goal: a 3-paragraph operator-facing review that a human can scan
    in 60 seconds before deciding whether to override the engine.
    """
    movers_block = format_movers(top_movers)
    arrivals_block = ", ".join(new_arrivals) if new_arrivals else "(none)"
    departures_block = ", ".join(departures) if departures else "(none)"
    lessons_text = format_lessons(lessons)
    lessons_text = truncate_lessons_block(lessons_text)

    prev_str = (
        f"prior run #{prev_run_id} at {prev_run_at}"
        if prev_run_id is not None
        else "no prior run on file"
    )

    return (
        f"# Festina post-run review (run #{run_id}, {run_at})\n"
        f"\n"
        f"You are the operator's pre-shift briefing for this week's Festina\n"
        f"conviction-composite run. Compare the new leaderboard against\n"
        f"{prev_str}, factor in lessons from the last 14 days, and write\n"
        f"a 3-paragraph review tuned for a human glancing at it before\n"
        f"deciding whether to override the engine's verdicts.\n"
        f"\n"
        f"Length: ~3 paragraphs, max ~250 words.\n"
        f"Audience: the operator (familiar with Festina, doesn't need definitions).\n"
        f"Tone: terse, opinionated, surface concrete tickers + the *why*.\n"
        f"Required structure:\n"
        f"  P1: what shifted vs last week (which names moved + why it likely matters).\n"
        f"  P2: cross-reference vs the recent lessons — does anything in the leaderboard\n"
        f"       reinforce or contradict an open hypothesis? Name the lesson id if so.\n"
        f"  P3: one specific recommendation — either 'no override needed', or\n"
        f"       'consider overriding HOLD→TRIM on TICKER because X' with the rationale.\n"
        f"\n"
        f"Do NOT include a summary list of every ticker; this is a review, not a dump.\n"
        f"Do NOT speculate beyond what the data + lessons support.\n"
        f"\n"
        f"--- run metadata ---\n"
        f"run_id: {run_id}\n"
        f"run_at: {run_at}\n"
        f"config_hash: {config_hash}\n"
        f"n_tickers: {n_tickers}, n_sources: {n_sources}\n"
        f"\n"
        f"--- top movers vs {prev_str} ---\n"
        f"{movers_block}\n"
        f"\n"
        f"new in this run: {arrivals_block}\n"
        f"dropped from this run: {departures_block}\n"
        f"\n"
        f"--- lessons (last 14d, oldest first) ---\n"
        f"{lessons_text}\n"
        f"--- end lessons ---\n"
        f"\n"
        f"Write the review to {review_path_str} (overwriting if present), then\n"
        f"print to stdout. Do not include any commentary outside the review itself.\n"
    )


# ─── Repo / lessons / telegram adapters (best-effort) ────────────────────


def fetch_run_pair(run_id: int | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (current, previous) festina_runs rows.

    If ``run_id`` is None, grab the latest. Previous = newest row strictly
    older than current. Returns (None, None) on any DB failure so the
    caller can degrade gracefully.
    """
    try:
        from sibyl.trading.festina.repo import FestinaRunRepository
    except ImportError as exc:  # pragma: no cover — env-conditional
        logger.warning("FestinaRunRepository import failed: %s", exc)
        return None, None
    try:
        repo = FestinaRunRepository()
        current = repo.get_by_id(int(run_id)) if run_id is not None else repo.get_latest()
        if current is None:
            return None, None
        # Previous = newest row strictly older than current. Cheap enough
        # via iter_runs_in_window over the last 60 days; if more tact is
        # needed later, add a dedicated `get_prior_to(run_id)` to the repo.
        from datetime import timedelta

        run_at = current["run_at"]
        if not isinstance(run_at, datetime):
            run_at = datetime.fromisoformat(str(run_at))
        rows = repo.iter_runs_in_window(run_at - timedelta(days=60), run_at)
        prev = None
        for r in reversed(rows):
            if r["run_id"] != current["run_id"]:
                prev = r
                break
        return current, prev
    except Exception:  # noqa: BLE001 — fail soft
        logger.exception("fetch_run_pair failed")
        return None, None


def fetch_recent_lessons(*, days: int = 14, limit: int = 40) -> list[dict[str, Any]]:
    """Return recent lessons as plain dicts. Empty list on any failure."""
    try:
        from sibyl.learning.lessons import LessonsStore
    except ImportError as exc:  # pragma: no cover
        logger.warning("LessonsStore import failed: %s", exc)
        return []
    try:
        rows = LessonsStore().list_recent(days=days, limit=limit)
        # Oldest-first reads better in the prompt.
        return [r.to_dict() for r in reversed(rows)]
    except Exception:  # noqa: BLE001
        logger.exception("fetch_recent_lessons failed")
        return []


def post_telegram(text: str, *, parse_mode: str | None = "Markdown") -> bool:
    """Best-effort Telegram delivery. Returns True iff send succeeded."""
    try:
        from sibyl.chat_ops.telegram_sender import send_telegram_text
    except ImportError as exc:  # pragma: no cover
        logger.warning("telegram_sender import failed: %s", exc)
        return False
    try:
        result = send_telegram_text(text, parse_mode=parse_mode)
        return bool(getattr(result, "ok", False))
    except Exception:  # noqa: BLE001
        logger.exception("telegram send failed")
        return False


def telegram_summary(manifest: FestinaReviewManifest, review_text: str) -> str:
    """Two-line header + first ~700 chars of the review."""
    head = (
        f"📒 *Festina review — run #{manifest.run_id}*\n"
        f"_{manifest.run_at[:19]} UTC · {manifest.n_tickers} tickers · "
        f"{manifest.n_sources} sources_\n\n"
    )
    body = (review_text or "").strip()
    # Telegram caps at 4096 chars. Keep margin for the header.
    if len(body) > 3500:
        body = body[:3500].rstrip() + "\n\n…(truncated; full review on disk)"
    return head + body


# ─── Build manifest ─────────────────────────────────────────────────────


def build_manifest(
    *,
    run_id: int,
    run_at: str,
    config_hash: str,
    n_tickers: int,
    n_sources: int,
    notes: str,
    prev_run_id: int | None,
    prev_run_at: str | None,
    top_movers: list[dict[str, Any]],
    new_arrivals: list[str],
    departures: list[str],
    lessons: list[dict[str, Any]],
    review_dir: Path,
    triggered_at: str | None = None,
) -> FestinaReviewManifest:
    rp = review_path(review_dir, run_id)
    prompt = build_prompt(
        run_id=run_id,
        run_at=run_at,
        prev_run_id=prev_run_id,
        prev_run_at=prev_run_at,
        n_tickers=n_tickers,
        n_sources=n_sources,
        config_hash=config_hash,
        top_movers=top_movers,
        new_arrivals=new_arrivals,
        departures=departures,
        lessons=lessons,
        review_path_str=str(rp),
    )
    return FestinaReviewManifest(
        schema_version=1,
        run_id=run_id,
        run_at=run_at,
        prev_run_id=prev_run_id,
        prev_run_at=prev_run_at,
        config_hash=config_hash,
        n_tickers=n_tickers,
        n_sources=n_sources,
        notes=notes,
        triggered_at=triggered_at or datetime.now(UTC).isoformat(),
        top_movers=top_movers,
        new_arrivals=new_arrivals,
        departures=departures,
        lesson_count=len(lessons),
        prompt=prompt,
        review_path=str(rp),
    )


def manifest_from_run(
    *,
    current: dict[str, Any],
    previous: dict[str, Any] | None,
    lessons: list[dict[str, Any]],
    review_dir: Path,
    top_n: int = DEFAULT_TOP_N,
) -> FestinaReviewManifest:
    """Build a manifest from a current run dict + (optional) prior dict + lessons."""
    cur_scores = _scores_dict(current.get("scores"))
    prev_scores = _scores_dict(previous.get("scores")) if previous else {}
    movers, arrivals, departures = compute_diff(cur_scores, prev_scores, top_n=top_n)

    run_at_raw = current.get("run_at")
    run_at = run_at_raw.isoformat() if isinstance(run_at_raw, datetime) else str(run_at_raw or "")
    prev_run_at_raw = previous.get("run_at") if previous else None
    prev_run_at = (
        prev_run_at_raw.isoformat()
        if isinstance(prev_run_at_raw, datetime)
        else (str(prev_run_at_raw) if prev_run_at_raw is not None else None)
    )

    return build_manifest(
        run_id=int(current["run_id"]),
        run_at=run_at,
        config_hash=str(current.get("config_hash") or ""),
        n_tickers=int(current.get("n_tickers") or 0),
        n_sources=int(current.get("n_sources") or 0),
        notes=str(current.get("notes") or ""),
        prev_run_id=int(previous["run_id"]) if previous else None,
        prev_run_at=prev_run_at,
        top_movers=movers,
        new_arrivals=arrivals,
        departures=departures,
        lessons=lessons,
        review_dir=review_dir,
    )


# ─── Worker (Claude + write + telegram) ─────────────────────────────────


def run_worker(
    manifest: FestinaReviewManifest,
    *,
    review_dir: Path,
    fixer_cmd: str = DEFAULT_FIXER_CMD,
    timeout_s: int = 300,
    telegram: bool = True,
) -> dict[str, Any]:
    """Synchronous worker — invokes Claude, writes review, posts Telegram.

    Returned dict captures what happened for logs / tests.
    """
    cmd = shlex.split(fixer_cmd)
    if not cmd or not _have(cmd[0]):
        return {"ok": False, "reason": "fixer_unavailable", "fixer_cmd": fixer_cmd}

    review_dir.mkdir(parents=True, exist_ok=True)
    rp = Path(manifest.review_path)
    # Strip ANTHROPIC_API_KEY from subprocess env so claude routes through
    # the operator's Max plan subscription instead of the API tier.
    # Phase 1 of stabilization: same fix as in weekly_lessons_synthesis.py.
    sub_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY")
    }
    try:
        proc = subprocess.run(  # noqa: S603 — operator-controlled cmd
            cmd,
            input=manifest.prompt,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=sub_env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "timeout", "timeout_s": timeout_s}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "reason": f"spawn_failed: {exc}"}

    review_text = (proc.stdout or "").strip()
    if not review_text:
        # Claude wrote nothing useful — fall back to the manifest header so
        # the operator at least sees that the run completed.
        review_text = (
            f"_(empty review from {fixer_cmd}; see manifest at "
            f"{manifest_path(DEFAULT_DISPATCH_DIR, manifest.run_id)})_"
        )

    rp.write_text(review_text + "\n")

    sent = False
    if telegram:
        sent = post_telegram(telegram_summary(manifest, review_text))

    return {
        "ok": True,
        "review_path": str(rp),
        "review_bytes": len(review_text),
        "telegram_sent": sent,
        "claude_returncode": proc.returncode,
        "claude_stderr_excerpt": (proc.stderr or "")[-500:],
    }


# ─── Detached spawn (dispatcher → worker) ───────────────────────────────


def spawn_worker_detached(
    *,
    manifest_file: Path,
    log_path: Path,
    fixer_cmd: str = DEFAULT_FIXER_CMD,
) -> int | None:
    """Re-execs this script with --worker, detached.

    Returns the worker pid, or None if spawn failed. The dispatcher
    returns immediately so the systemd unit's stop transition is not
    gated on Claude latency.
    """
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker",
        "--manifest",
        str(manifest_file),
        "--fixer-cmd",
        fixer_cmd,
    ]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh: Any = log_path.open("ab")
    try:
        proc = subprocess.Popen(  # noqa: S603 — self re-exec
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("worker spawn failed: %s", exc)
        return None
    return int(proc.pid)


# ─── Top-level dispatch + CLI ───────────────────────────────────────────


def dispatch(
    *,
    run_id: int | None = None,
    dispatch_dir: Path = DEFAULT_DISPATCH_DIR,
    review_dir: Path = DEFAULT_REVIEW_DIR,
    fixer_cmd: str = DEFAULT_FIXER_CMD,
    dry_run: bool = False,
    inline: bool = False,
    telegram: bool = True,
) -> dict[str, Any]:
    """End-to-end dispatch.

    ``inline=True`` runs the worker synchronously instead of detaching —
    useful for tests + manual operator-driven reviews.
    """
    if os.environ.get("SIBYL_FESTINA_REVIEW_DISABLED"):
        return {"dispatched": False, "reason": "SIBYL_FESTINA_REVIEW_DISABLED"}

    current, previous = fetch_run_pair(run_id)
    if current is None:
        return {"dispatched": False, "reason": "no_run_found"}

    rid = int(current["run_id"])
    if already_dispatched(dispatch_dir, rid):
        return {"dispatched": False, "reason": "already_dispatched", "run_id": rid}

    lessons = fetch_recent_lessons()
    manifest = manifest_from_run(
        current=current,
        previous=previous,
        lessons=lessons,
        review_dir=review_dir,
    )

    if dry_run:
        return {
            "dispatched": False,
            "reason": "dry_run",
            "run_id": rid,
            "manifest": manifest.to_dict(),
        }

    manifest_file = write_manifest(dispatch_dir, manifest)
    log_file = dispatch_dir / f"{rid}.worker.log"

    if inline:
        result = run_worker(manifest, review_dir=review_dir, fixer_cmd=fixer_cmd, telegram=telegram)
        return {
            "dispatched": True,
            "run_id": rid,
            "manifest_path": str(manifest_file),
            "inline": True,
            "worker_result": result,
        }

    pid = spawn_worker_detached(manifest_file=manifest_file, log_path=log_file, fixer_cmd=fixer_cmd)
    return {
        "dispatched": pid is not None,
        "run_id": rid,
        "manifest_path": str(manifest_file),
        "worker_log_path": str(log_file),
        "worker_pid": pid,
    }


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Festina post-run Claude review dispatcher (SSL festina-1)."
    )
    parser.add_argument("--run-id", type=int, default=None, help="Override run id (else latest).")
    parser.add_argument(
        "--dispatch-dir",
        type=Path,
        default=DEFAULT_DISPATCH_DIR,
    )
    parser.add_argument(
        "--review-dir",
        type=Path,
        default=DEFAULT_REVIEW_DIR,
    )
    parser.add_argument(
        "--fixer-cmd",
        default=os.environ.get("SIBYL_FESTINA_FIXER_CMD", DEFAULT_FIXER_CMD),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=bool(os.environ.get("SIBYL_FESTINA_REVIEW_DRY_RUN")),
    )
    parser.add_argument(
        "--inline",
        action="store_true",
        help="Run the worker synchronously instead of detaching (testing/manual).",
    )
    parser.add_argument("--no-telegram", action="store_true")
    parser.add_argument(
        "--worker",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.worker:
        if args.manifest is None or not args.manifest.is_file():
            print("--worker requires --manifest pointing at an existing file", file=sys.stderr)
            return 2
        manifest = load_manifest(args.manifest)
        result = run_worker(
            manifest,
            review_dir=args.review_dir,
            fixer_cmd=args.fixer_cmd,
            telegram=not args.no_telegram,
        )
        print(json.dumps(result, indent=2, default=str))
        return 0 if result.get("ok") else 2

    result = dispatch(
        run_id=args.run_id,
        dispatch_dir=args.dispatch_dir,
        review_dir=args.review_dir,
        fixer_cmd=args.fixer_cmd,
        dry_run=args.dry_run,
        inline=args.inline,
        telegram=not args.no_telegram,
    )
    print(json.dumps(result, indent=2, default=str))
    if result.get("dispatched"):
        return 0
    if result.get("reason") in {
        "already_dispatched",
        "dry_run",
        "no_run_found",
        "SIBYL_FESTINA_REVIEW_DISABLED",
    }:
        return 0
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_cli())
