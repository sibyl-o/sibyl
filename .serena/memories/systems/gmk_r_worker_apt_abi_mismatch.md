mem:gmk_r_worker_apt_abi_mismatch

# gmk R-worker: apt r-cran-* packages carry a stale ABI vs the current R

**Symptom:** a package installed fresh into the user R library (`~/R/x86_64-pc-linux-gnu-library/4.x`, first in `.libPaths()`) fails to LOAD (not compile) with `unable to load shared object '.../libs/X.so': undefined symbol: <R-internal-symbol>` (e.g. `Rf_NonNullStringMatch`, `SETLENGTH`) — even though the freshly-compiled package built without error.

**Root cause:** the symbol comes from a DIFFERENT package — a transitive dependency (e.g. `proxy`, `htmltools`) that is NOT being freshly compiled because R considers the OS-packaged version (`/usr/lib/R/site-library`, installed via `apt install r-cran-*`) already "installed" and skips it. That apt package was compiled against R's ABI as of its `.deb` build date (`dpkg -S` shows the actual mtime, often 1-2 years stale) — a mismatch with the currently-running R (gmk runs R 4.6.1, built 2026-06-24) trips exactly this class of undefined-symbol error at `dyn.load()` time, not at compile time.

**Fix:** explicitly `install.packages("<transitive-dep>", lib=<user_lib>)` for the offending package BEFORE retrying the package that failed to load it — this shadows the stale apt copy since the user lib is first in `.libPaths()`. Repeat one level at a time; each retry surfaces the NEXT stale transitive dep if there is one (in the 2026-07-24 `dtwclust` install: `proxy` first, then `htmltools`, then clean).

**Diagnostic one-liner:** `Rscript -e 'ip <- installed.packages(); print(ip[ip[,"Package"]=="<pkg>", c("Package","Version","LibPath")])'` — if `LibPath` is `/usr/lib/R/site-library` for a package your fresh install needs, that's the suspect; cross-check with `dpkg -S /usr/lib/R/site-library/<pkg>` + `ls -la .../libs/*.so` (mtime) to confirm it predates the current R build.

**Also fix the polling-script gotcha this surfaced:** a background watcher of the shape `while pgrep -f install_r_deps; do sleep 60; done; <verify>` self-matches — the watcher's OWN command line contains the substring `install_r_deps`, so `pgrep -f` finds itself and the loop never exits. Use a more specific match (the actual script filename with a path segment, or a PID file) instead of a bare substring that appears in the watcher's own invocation.

**Where this bit:** wave-2 Phase 1 (`docs/superpowers/plans/2026-07-24-rstrat-wave2-phase1-breadth.md`) gmk deploy — `dtwclust` (needed by `dtw_pattern.R`) failed via `proxy` (undef `Rf_NonNullStringMatch`) then `htmltools` (undef `SETLENGTH`); both fixed by explicit user-lib reinstall, confirmed via `library(dtwclust)` succeeding + the full 6-package `library()` smoke test passing.

See [[project_rstrat_wave2_2026-07-23]] (mac auto-memory) for the full wave-2 arc; [[reference_gmk_r_worker_env]] (mac auto-memory) for the sibling renv-vs-user-lib split finding.
