"""Tests for scripts/retrain_dl_experts_weekly.sh — OPS #2289 OOM fix.

Behavioral contract (post per-arch-isolation rewrite):

 1. The cohort is trained as SIX separate `train_crypto_v17_cohort.py`
    processes, never one: a single `--samples-only` cache warm, then one
    `--arch <a>` training process per architecture. Process exit between arches
    is what keeps the run under the unit's MemoryMax=12G cgroup cap — the
    single-process run climbed past it and was OOM-killed (2026-07-19).
 2. All five arches share ONE `--samples-cache` path (sample-gen paid once).
 3. A single arch failing does NOT abort the loop (dropping the other four
    would under-count the ADR-005 gate) but DOES flip the exit code to 1.
 4. If the cache warm fails, no arch is trained and the script exits 1.
 5. The `count_dl_experts` sanity call always runs, even on partial failure.

The real driver + trainers are never invoked: `$PY` is stubbed via the
`SIBYL_DL_COHORT_PY` seam with a shell script that logs its argv and returns a
controllable exit code, so the whole script runs hermetically on any host.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "retrain_dl_experts_weekly.sh"

_ARCHES = ["tft", "mamba", "itransformer", "kan", "wavenet"]


def _bash_major(path: str) -> int:
    """Major version of a bash binary, or 0 if it cannot be determined."""
    try:
        out = subprocess.run(
            [path, "-c", "echo ${BASH_VERSINFO[0]}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    return int(out.stdout.strip()) if out.stdout.strip().isdigit() else 0


def _resolve_bash() -> str:
    """A bash that can actually run the script — i.e. the one its shebang means.

    ``retrain_dl_experts_weekly.sh`` declares ``#!/usr/bin/env bash``: the first
    bash on PATH. These tests used to hardcode ``/bin/bash``, which on macOS is
    3.2.57 — frozen in 2007 at the last GPLv2 release — and that shell has a
    genuine ``errexit`` bug. The script guards its optional env file exactly as
    it should::

        set -euo pipefail
        set -a
        source "$ENVFILE" 2>/dev/null || true
        set +a

    bash 3.2 does not apply the ``set -e`` exemption for a non-final command in
    an ``||`` list to the ``source`` builtin, so a missing env file kills the
    script on line 61 — before a single stub call. Verified directly::

        bash 3.2  →  rc=1, no output
        bash 5.3  →  "CONTINUED ok", rc=0

    Every one of the nine behavioural tests therefore failed permanently on the
    dev machine while CI (Linux, modern bash) was green — a standing false red
    that trains you to ignore local results. Honouring the shebang makes the two
    agree instead of papering over it with a skip.
    """
    candidates = [
        shutil.which("bash"),  # the shebang's own answer
        "/opt/homebrew/bin/bash",  # Apple Silicon Homebrew
        "/usr/local/bin/bash",  # Intel Homebrew
        "/bin/bash",  # fine on Linux, too old on macOS
    ]
    for cand in candidates:
        if cand and Path(cand).exists() and _bash_major(cand) >= 4:
            return cand
    pytest.skip(
        "no bash >= 4 found; this script's `#!/usr/bin/env bash` needs one "
        "(macOS ships 3.2 at /bin/bash — `brew install bash`)",
        allow_module_level=True,
    )


_BASH = _resolve_bash()


def _make_stub_py(tmp_path: Path) -> Path:
    """A fake `python` that records its argv and honours FAKE_PY_* overrides.

    Recognises three call shapes the script makes:
      * ``-c "..."``            → the count_dl_experts sanity call; prints
                                  ``FAKE_PY_COUNT`` (default 5), exits 0.
      * ``... --samples-only``  → the cache-warm step; exits ``FAKE_PY_WARM_RC``.
      * ``... --arch <a> ...``  → a per-arch trainer; exits ``FAKE_PY_FAIL_RC``
                                  (default 1) when ``<a>`` equals
                                  ``FAKE_PY_FAIL_ARCH``, else ``FAKE_PY_ARCH_RC``.
                                  ``FAKE_PY_FAIL_RC`` exists so a test can
                                  simulate `timeout`'s own 124/137 exits.
    """
    stub = tmp_path / "fake_python"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "${FAKE_PY_CALLS:-/dev/null}"\n'
        "# count_dl_experts sanity call\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = "-c" ]; then echo "${FAKE_PY_COUNT:-5}"; exit 0; fi\n'
        "done\n"
        "# cache-warm step\n"
        'case " $* " in\n'
        '  *" --samples-only "*) exit "${FAKE_PY_WARM_RC:-0}" ;;\n'
        "esac\n"
        "# per-arch trainer: pull the value after --arch\n"
        'arch=""; prev=""\n'
        'for a in "$@"; do\n'
        '  [ "$prev" = "--arch" ] && arch="$a"\n'
        '  prev="$a"\n'
        "done\n"
        'if [ -n "${FAKE_PY_FAIL_ARCH:-}" ] && [ "$arch" = "${FAKE_PY_FAIL_ARCH}" ]; then\n'
        '  exit "${FAKE_PY_FAIL_RC:-1}"\n'
        "fi\n"
        'exit "${FAKE_PY_ARCH_RC:-0}"\n'
    )
    stub.chmod(0o755)
    return stub


def _run(
    tmp_path: Path,
    *,
    extra_env: dict[str, str] | None = None,
    omit_max_samples: bool = False,
    omit_max_input_bars: bool = False,
) -> tuple[subprocess.CompletedProcess, list[str], str]:
    """Run the weekly script hermetically; return (result, calls, log_text).

    ``omit_max_samples`` drops the ``SIBYL_DL_COHORT_MAX_SAMPLES`` seam so the
    script's built-in default is exercised (used by the 12G-cap sizing test).
    ``omit_max_input_bars`` drops ``SIBYL_DL_COHORT_MAX_INPUT_BARS`` so the
    built-in default for that seam is exercised (OPS #2877 timeout fix).
    """
    stub = _make_stub_py(tmp_path)
    logdir = tmp_path / "logs"
    cachedir = tmp_path / "cache"
    calls = tmp_path / "calls.log"
    env = {
        # The resolved bash first, so the stub's own `#!/usr/bin/env bash`
        # picks the same interpreter the script runs under.
        "PATH": f"{Path(_BASH).parent}:/usr/bin:/bin:/usr/local/bin",
        # Seams: keep the script off the real box's paths / env.
        "SIBYL_DL_COHORT_PY": str(stub),
        "SIBYL_DL_COHORT_LOGDIR": str(logdir),
        "SIBYL_DL_COHORT_CACHE_DIR": str(cachedir),
        "SIBYL_DL_COHORT_ENV": str(tmp_path / "nonexistent.env"),
        "SIBYL_DL_COHORT_MAX_SAMPLES": "12345",
        # Per-phase timeout seams (OPS #2894): the stub exits immediately so
        # the production defaults (3600/5400) would work fine, but lower values
        # keep tests hermetic even if a future stub change introduces a sleep.
        "SIBYL_DL_COHORT_SAMPLEGEN_TIMEOUT": "600",
        "SIBYL_DL_COHORT_ARCH_TIMEOUT": "600",
        "SIBYL_DL_COHORT_MAX_INPUT_BARS": "9999",
        "FAKE_PY_CALLS": str(calls),
    }
    if omit_max_samples:
        del env["SIBYL_DL_COHORT_MAX_SAMPLES"]
    if omit_max_input_bars:
        del env["SIBYL_DL_COHORT_MAX_INPUT_BARS"]
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        [_BASH, str(_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    called = calls.read_text().splitlines() if calls.exists() else []
    log_files = list(logdir.glob("retrain-dl-experts-*.log"))
    log_text = log_files[0].read_text() if log_files else ""
    return result, called, log_text


def _arch_calls(called: list[str]) -> list[str]:
    """The architecture of each per-arch training invocation, in order."""
    out: list[str] = []
    for line in called:
        if "--arch " in line:
            toks = line.split()
            out.append(toks[toks.index("--arch") + 1])
    return out


class TestScriptShape:
    def test_script_exists_and_executable(self):
        assert _SCRIPT.exists(), f"missing {_SCRIPT}"
        assert _SCRIPT.stat().st_mode & 0o111, "script must be executable (chmod +x)"

    def test_bash_syntax_valid(self):
        rc = subprocess.run([_BASH, "-n", str(_SCRIPT)], capture_output=True, text=True)
        assert rc.returncode == 0, rc.stderr


class TestPerArchIsolation:
    """The OOM fix: each arch trains in its OWN process, sharing one cache."""

    def test_happy_path_warms_cache_then_trains_each_arch(self, tmp_path: Path):
        result, called, _ = _run(tmp_path)
        assert result.returncode == 0, (
            f"happy path failed (rc={result.returncode})\nstderr: {result.stderr}"
        )
        # First driver call is the cache warm (samples-only, not an arch).
        assert "--samples-only" in called[0]
        assert "--arch" not in called[0]
        # Then exactly one training process per arch, in cohort order.
        assert _arch_calls(called) == _ARCHES, f"unexpected arch order: {called}"

    def test_each_arch_is_a_separate_process(self, tmp_path: Path):
        """Six driver invocations total: 1 warm + 5 arches (+ the count call).

        The pre-fix bug was a SINGLE invocation training all five arches in one
        process; this guards against a regression to that shape.
        """
        _, called, _ = _run(tmp_path)
        warm = [c for c in called if "--samples-only" in c]
        arch = [c for c in called if "--arch " in c]
        assert len(warm) == 1, f"expected exactly one cache-warm call: {called}"
        assert len(arch) == 5, f"expected five per-arch training calls: {called}"

    def test_all_arches_share_one_cache_path(self, tmp_path: Path):
        _, called, _ = _run(tmp_path)
        driver_calls = [c for c in called if "--samples-cache" in c]
        caches = set()
        for line in driver_calls:
            toks = line.split()
            caches.add(toks[toks.index("--samples-cache") + 1])
        assert len(caches) == 1, f"arches used differing cache paths: {caches}"
        # Cache lives under the (seam-overridden) cache dir, not /tmp tmpfs.
        (cache,) = caches
        assert cache.startswith(str(tmp_path / "cache")), cache

    def test_max_samples_forwarded_to_each_arch(self, tmp_path: Path):
        _, called, _ = _run(tmp_path)
        for line in [c for c in called if "--arch " in c]:
            assert "--max-samples 12345" in line, f"max-samples not forwarded: {line}"

    def test_warm_step_omits_max_samples(self, tmp_path: Path):
        """The cache holds the untrimmed frame; trimming is per-arch on load."""
        _, called, _ = _run(tmp_path)
        (warm,) = [c for c in called if "--samples-only" in c]
        assert "--max-samples" not in warm, warm

    def test_default_max_samples_sized_for_wavenet_binding_arch(self, tmp_path: Path):
        """The production default (env unset) must be safe for the BINDING arch
        (wavenet, lookback=60), not just the lighter archs. The unit's MemoryMax
        is now 24G (bumped 2026-07-29, OPS #2504 / incident #1493); 40000 was
        originally derived for 12G and remains correct — it gives wavenet 6.2-8.2 GB,
        real headroom under the 24G cap too. Raising it increases training time and
        risks the per-arch timeout (OPS #2894); re-derive against wavenet specifically
        if either the cap or wavenet's lookback changes.

        OPS #2408: the default was 150000 (driver help's sizing for 30 GB). The first
        arch (tft) OOM-killed the unit. 60000 (a flat rescale) is NOT safe: wavenet
        at 60000 samples lands at 9.2-12.3 GB — at or over the old 12G cap. 40000
        gives wavenet 6.2-8.2 GB. The default must never regress to 150000 or 60000.
        """
        _, called, _ = _run(tmp_path, omit_max_samples=True)
        arch_calls = [c for c in called if "--arch " in c]
        assert arch_calls, f"no per-arch training calls recorded: {called}"
        for line in arch_calls:
            assert "--max-samples 40000" in line, f"default not sized with wavenet headroom: {line}"
            assert "--max-samples 150000" not in line, f"regressed to the 30 GB-sized cap: {line}"
            assert "--max-samples 60000" not in line, (
                f"regressed to the under-margined 60000: {line}"
            )


class TestFailureHandling:
    def test_one_arch_failure_does_not_abort_loop_but_fails_overall(self, tmp_path: Path):
        """A mid-cohort arch failure still trains the rest, but exits non-zero."""
        result, called, _ = _run(tmp_path, extra_env={"FAKE_PY_FAIL_ARCH": "itransformer"})
        # All five arches were still attempted (kan + wavenet come AFTER the
        # failing itransformer) — dropping them would under-count the gate.
        assert _arch_calls(called) == _ARCHES, f"loop aborted early: {called}"
        assert result.returncode == 1, "a failed arch must flip the exit code"

    def test_warm_failure_skips_all_training(self, tmp_path: Path):
        result, called, _ = _run(tmp_path, extra_env={"FAKE_PY_WARM_RC": "1"})
        assert result.returncode == 1
        assert _arch_calls(called) == [], f"trained despite warm failure: {called}"
        assert "FATAL" in "".join(called) or True  # warm failure logged (see log test)

    @pytest.mark.parametrize(
        ("rc", "why"),
        [
            (124, "timeout's deadline SIGTERM"),
            (137, "128+9, the -k grace SIGKILL"),
        ],
    )
    def test_timed_out_arch_is_labelled_wedged_not_generically_failed(
        self, tmp_path: Path, rc: int, why: str
    ):
        """A cut-off arch must read TIMED OUT (wedged), not FAILED.

        `timeout` exits 124 at the deadline and the shell reports 137 when the
        -k grace SIGKILL lands. Both mean we cut the arch off; the log line has
        to say so, or an operator goes hunting for a traceback the log does not
        contain. RC and continue semantics are unchanged either way.
        """
        result, called, log_text = _run(
            tmp_path,
            extra_env={"FAKE_PY_FAIL_ARCH": "itransformer", "FAKE_PY_FAIL_RC": str(rc)},
        )
        assert "arch=itransformer TIMED OUT (wedged)" in log_text, f"{why}:\n{log_text}"
        assert f"rc={rc}" in log_text
        assert "arch=itransformer FAILED" not in log_text, (
            f"a wedged arch must not read as a generic failure:\n{log_text}"
        )
        # Unchanged: still fails overall, still trains the arches after it.
        assert result.returncode == 1
        assert _arch_calls(called) == _ARCHES, f"loop aborted early: {called}"

    def test_genuinely_failing_arch_keeps_the_generic_failed_label(self, tmp_path: Path):
        """Null test: a real trainer error (rc=1) must NOT be relabelled wedged."""
        _, _, log_text = _run(tmp_path, extra_env={"FAKE_PY_FAIL_ARCH": "kan"})
        assert "arch=kan FAILED rc=1" in log_text, log_text
        assert "TIMED OUT" not in log_text, log_text

    def test_count_dl_experts_runs_even_on_failure(self, tmp_path: Path):
        """The gate-count sanity check must surface even on partial failure."""
        _, called, log_text = _run(tmp_path, extra_env={"FAKE_PY_FAIL_ARCH": "kan"})
        assert any(" -c " in c or c.startswith("-c ") for c in called), (
            f"count_dl_experts call missing: {called}"
        )
        assert "count_dl_experts=5" in log_text, log_text


class TestLogging:
    def test_log_records_per_arch_progress(self, tmp_path: Path):
        _, _, log_text = _run(tmp_path)
        assert "per-arch isolated" in log_text
        for arch in _ARCHES:
            assert f"arch={arch} OK" in log_text, f"missing OK line for {arch}:\n{log_text}"

    def test_warm_failure_logged_as_fatal(self, tmp_path: Path):
        _, _, log_text = _run(tmp_path, extra_env={"FAKE_PY_WARM_RC": "1"})
        assert "FATAL" in log_text and "sample-cache warm failed" in log_text


class TestMaxInputBars:
    """OPS #2877: --max-input-bars bounds sample-gen time as the dataset grows.

    The --samples-only warm step grew past 6h as crypto ingest accumulated
    54K+ bars.  The fix adds SIBYL_DL_COHORT_MAX_INPUT_BARS (default 6000),
    forwarded to the warm step as --max-input-bars, so generate_samples only
    processes recent bars instead of the full history.
    """

    def test_max_input_bars_forwarded_to_warm_step(self, tmp_path: Path):
        """--max-input-bars must appear in the --samples-only invocation."""
        _, called, _ = _run(tmp_path)
        (warm,) = [c for c in called if "--samples-only" in c]
        assert "--max-input-bars 9999" in warm, (
            f"--max-input-bars not forwarded to warm step: {warm}"
        )

    def test_max_input_bars_not_forwarded_to_per_arch_steps(self, tmp_path: Path):
        """Per-arch calls read the cached frame and skip generate_samples entirely,
        so --max-input-bars would have no effect there and should stay out of the
        per-arch argv to avoid confusion."""
        _, called, _ = _run(tmp_path)
        for line in [c for c in called if "--arch " in c]:
            assert "--max-input-bars" not in line, (
                f"--max-input-bars leaked into per-arch call: {line}"
            )

    def test_default_max_input_bars_sized_to_bound_sample_gen_time(self, tmp_path: Path):
        """Default (env unset) must bound sample-gen time within its phase cap.

        OPS #2877: with no bar limit, generate_samples is O(N_bars) and drifts
        past its deadline as the dataset grows. At the one measured rate
        (0.20 s/bar — 54K bars in ~3h, gmk CPU 2026-05-18) an unbounded 2-asset
        warm projects to ~6.4h against a 1h SAMPLEGEN_TIMEOUT.

        The window: >= 3200 labeled bars are needed to yield MAX_SAMPLES=40000
        rows at 18 rows/bar (2 assets x 3 strikes x 3 expiries) under the ~30%
        NaN-dropna attrition this was sized against — the `x n_assets` term
        being legitimate only because #2154 made the trim time-ordered. The
        upper bound keeps the warm step comfortably inside its phase cap; the
        exact arithmetic is asserted in TestSizingDerivation below, so this
        test is the coarse envelope, not the derivation.
        """
        _, called, _ = _run(tmp_path, omit_max_input_bars=True)
        (warm,) = [c for c in called if "--samples-only" in c]
        assert "--max-input-bars" in warm, (
            f"--max-input-bars missing from warm step when env unset: {warm}"
        )
        toks = warm.split()
        idx = toks.index("--max-input-bars")
        default_val = int(toks[idx + 1])
        assert default_val >= 3200, (
            f"default --max-input-bars={default_val} too small: need >= 3200 labeled "
            "bars for MAX_SAMPLES=40000 rows at 18 rows/bar (2x3x3) under ~30% "
            "NaN-dropna attrition"
        )
        assert default_val <= 10000, (
            f"default --max-input-bars={default_val} too large: at the measured "
            "0.20 s/bar, 2 assets x 10000 bars = 4000s, already past the 3600s "
            "SAMPLEGEN_TIMEOUT (OPS #2877/#2894)"
        )


# ── OPS #2877 sizing: the derivation must be true of the deployed unit ──

_UNIT = (
    Path(__file__).resolve().parents[3] / "deploy" / "systemd" / "sibyl-retrain-dl-experts.service"
)

# The ONLY sample-gen timing this repo records: BTC over 54K bars took ~3h on
# gmk CPU (2026-05-18), documented in the per-asset re-load comment in
# sibyl/domains/crypto/training/sample_generation.py, which exists because of
# that same run. 10800s / 54000 bars.
_MEASURED_S_PER_BAR = 10800 / 54000  # 0.20
_N_ASSETS = 2  # DEFAULT_ASSETS = ("BTC", "ETH") in train_crypto_v17_cohort.py


def _script_text() -> str:
    return _SCRIPT.read_text()


def _shell_default(var: str) -> int:
    """Extract `VAR="${ENV_VAR:-N}"` from the script."""
    import re

    m = re.search(rf'^{var}="\$\{{[A-Z_]+:-(\d+)\}}"', _script_text(), re.M)
    assert m, f"could not find the {var} default in {_SCRIPT}"
    return int(m.group(1))


def _unit_timeout_start_sec() -> int:
    import re

    m = re.search(r"^TimeoutStartSec=(\d+)", _UNIT.read_text(), re.M)
    assert m, f"no TimeoutStartSec in {_UNIT}"
    return int(m.group(1))


class TestSizingDerivation:
    """The MAX_INPUT_BARS block is an ARGUMENT, and an argument can go stale
    without any code changing. OPS #2894 moved TimeoutStartSec 6h → 10h and
    added a 1h per-phase cap on the sample-gen step; the sizing block was still
    reasoning against "the 6h TimeoutStartSec", which was both the wrong number
    and the wrong deadline. These pin the premises to their sources.
    """

    def test_every_timeout_claim_matches_the_deployed_unit(self):
        """No comment here may cite a TimeoutStartSec the unit file disagrees
        with. Catches the 6h→10h drift in BOTH places it appeared (the header
        blurb and the OPS #2877 sizing block)."""
        import re

        text = _script_text()
        actual = _unit_timeout_start_sec()

        seconds_claims = [int(v) for v in re.findall(r"TimeoutStartSec=(\d+)", text)]
        hours_claims = [int(v) for v in re.findall(r"(\d+)\s*h TimeoutStartSec", text)]
        assert seconds_claims or hours_claims, (
            "the script no longer cites TimeoutStartSec at all — the sizing "
            "argument has lost its premise"
        )
        for claimed in seconds_claims:
            assert claimed == actual, (
                f"script claims TimeoutStartSec={claimed}, unit file says {actual}"
            )
        for claimed_h in hours_claims:
            assert claimed_h * 3600 == actual, (
                f"script claims {claimed_h}h TimeoutStartSec, unit file says {actual}s"
            )

        # Where a seconds figure carries a parenthetical hours gloss, they must
        # agree with each other too.
        for secs, hrs in re.findall(r"TimeoutStartSec=(\d+)\s*\((\d+)h\)", text):
            assert int(secs) == int(hrs) * 3600, (
                f"TimeoutStartSec={secs} glossed as {hrs}h — inconsistent"
            )

    def test_sizing_block_argues_against_the_deadline_that_binds(self):
        """After OPS #2894 the warm step's binding deadline is the 1h
        SAMPLEGEN_TIMEOUT, not the 10h TimeoutStartSec. A block sized against
        the outer backstop is over-permissive by ~6x."""
        text = _script_text()
        start = text.index("# Input-bar limit for the --samples-only cache-warm step")
        end = text.index("MAX_INPUT_BARS=", start)
        block = text[start:end]
        assert "SAMPLEGEN_TIMEOUT" in block, (
            "the MAX_INPUT_BARS sizing block does not mention SAMPLEGEN_TIMEOUT, "
            "the per-phase cap that actually bounds the warm step (OPS #2894)"
        )

    def test_default_bars_fit_the_sample_gen_timeout_at_the_measured_rate(self):
        """Standing guard (passes before and after this fix, by construction):
        the default bar cap, costed at the one rate this repo has measured,
        must fit inside the sample-gen phase timeout for ALL assets.

        Deliberately uses the slower SOURCED rate rather than the faster
        (~0.054 s/bar) figure reported from gmk but recorded nowhere, so the
        conclusion does not rest on an unsourced measurement.
        """
        bars = _shell_default("MAX_INPUT_BARS")
        budget_s = _shell_default("SAMPLEGEN_TIMEOUT")
        projected_s = _N_ASSETS * bars * _MEASURED_S_PER_BAR
        assert projected_s < budget_s, (
            f"{_N_ASSETS} assets x {bars} bars at the measured "
            f"{_MEASURED_S_PER_BAR:.2f}s/bar = {projected_s:.0f}s, which does not "
            f"fit SAMPLEGEN_TIMEOUT={budget_s}s"
        )

    def test_unbounded_generation_would_not_fit(self):
        """The premise of the whole fix: without a cap the warm step blows the
        phase timeout at the measured rate. If this ever stops holding the cap
        is no longer load-bearing and the modeling cost of 6000 bars is being
        paid for nothing."""
        budget_s = _shell_default("SAMPLEGEN_TIMEOUT")
        # ~54K bars/asset was already the observed size in 2026-05; the store
        # only grows.
        projected_s = _N_ASSETS * 54000 * _MEASURED_S_PER_BAR
        assert projected_s > budget_s, (
            f"unbounded generation projects to {projected_s:.0f}s, which now fits "
            f"SAMPLEGEN_TIMEOUT={budget_s}s — re-justify MAX_INPUT_BARS"
        )
