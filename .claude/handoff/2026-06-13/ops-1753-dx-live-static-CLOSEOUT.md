# OPS_TICKET #1753 — `sibyl-dx-live.service` static/inactive — CLOSE-OUT

**Conclusion: already fixed in merged `main`. No code change. Operator action: deploy the merged digest to gmk + close OPS #1753.**

OPS #1753 (`origin=ops`, payload `{sub_state: dead, active_state: inactive,
is_oneshot: false, load_state: loaded, unit_file_state: static, journal_tail: []}`)
is a stale-code recurrence of the well-characterized static-unit false positive.
`sibyl-dx-live.service` is the **canonical example** of the class — it is the unit
named in OPS #1734 / PR #908, the fix that first taught the digest to skip
`static` + `inactive` units. It is the ADR-002-deprecated OCaml `live` trader
(Deribit/Kalshi/Polymarket), deliberately shipped with **no `[Install]` block**
(hence `UnitFileState=static`), so it cannot be `systemctl enable`d and sits
`inactive (dead)` forever by design. That is its intended idle state, not a
failure.

This is the same class as OPS #1734 / #1737 / #1738 / #1739 / #1740 — see
`docs/runbooks` n/a; the canonical triage is `deploy/SYSTEM_UNITS_TRIAGE.md` and
the `project_dx_paper_service_enable_gap` memory.

## Verification done this session (all against HEAD `e769bc7b`)

| Check | Result |
|---|---|
| Unit is genuinely the deprecated static daemon | **Confirmed.** `deploy/systemd/sibyl-dx-live.service` carries the ADR-002 deprecation banner + has **no `[Install]` block** (`Type=simple`, matching `is_oneshot:false`). |
| `is_failure` skips this exact shape | ✓ `static ∈ _NOT_ENABLED_STATES` (`service_failure_digest.py:83`); the check runs **before** the oneshot/grace branch (`:415` before `:417`), so a non-oneshot static daemon returns `False`. |
| Unit test for the shape | ✓ `test_inactive_static_is_not_failure` (`test_service_failure_digest.py:190`) — `{ActiveState:inactive, Type:simple, UnitFileState:static}` → `False`, comment names `sibyl-dx-live.service`. |
| End-to-end gather test for the **exact** ticket payload | ✓ `test_static_deprecated_unit_is_not_gathered` (`:680`) — monkeypatches `list_units→[sibyl-dx-live.service]`, `show→{inactive,dead,simple,static,loaded}`, `journalctl→[]`, asserts `gather_failures() == []`. Byte-for-byte the #1753 payload. |
| Honest cause_hint (defensive, if the skip is ever narrowed) | ✓ `synthesize_cause_hint` `static` branch (`:361`) explains the idle state instead of the impossible "verify it's enabled" (#913, `bec26070`). |
| Triage doc names the unit + remediation | ✓ `SYSTEM_UNITS_TRIAGE.md:168, :192, :197` — names `sibyl-dx-live`, states "no longer files a spurious OPS_TICKET (#1734)", and "An OPS_TICKET for one of these units … means gmk is running pre-#908 digest code. Remediation is **operational, not a code change**." (#914, `7c91f441`). |
| No second ticketing path bypasses the skip | ✓ `portal_routes.py:7041` + `kill_switch_investigator.py:815` are comments/docstrings; the only producer is `supervisor_cli.py → run_digest → gather_failures → is_failure`. |
| Fix commits are ancestors of HEAD | ✓ #908 `afb655be`, #913 `bec26070`, #914 `7c91f441`. |

**The cause_hint shown in the #1753 payload** ("…the unit has never started
(UnitFileState=static). Verify it's enabled…") is the **pre-#908/#913 fallback**
(`service_failure_digest.py:385-389`). Current code never reaches it for a static
unit (the unit isn't ticketed at all), and even if reached, the `static` branch
at `:361` fires first. Its presence in the payload is itself proof the ticket was
emitted by stale gmk code.

## Why it still reached a dispatch session

The digest on gmk ran **pre-#908 code**. `sibyl-service-failure-digest.service`
is a `Type=oneshot` fired daily at 06:30 by `sibyl-service-failure-digest.timer`
— each fire is a fresh `sibyl supervisor service-failure-digest` process that
imports whatever code is on disk. So gmk's `/home/sibyl/sibyl` checkout (and/or
its `.venv`) is behind `main`: it predates #908 (merged 2026-06-12). This is
**self-clearing** — once the merged digest is deployed, the next 06:30 fire emits
zero tickets for this unit. The cluster has produced #1734→#1740 and now #1753
purely because the deploy lag outpaces the daily timer.

## Durable change this session: none (and why)

Unlike OPS #1691 (which had a genuinely stale runbook to refresh), #1753 has **no
durable code/doc gap left to close**:

- **Suppression**: merged (#908) with an *exact-shape* regression test (`:680`,
  literally `sibyl-dx-live.service`). Re-adding one would duplicate it verbatim.
- **cause_hint honesty**: merged (#913); further refined by **open PR #917**
  (dispatch-57), which already (a) makes the timer suggestion conditional and
  (b) explicitly names the "ADR-002-deprecated daemon" sub-class — i.e. dx-live.
- **Triage doc**: merged (#914) already names dx-live + the operational
  remediation. The one line that *enumerates* instance numbers
  (`SYSTEM_UNITS_TRIAGE.md:197`, "#1734 / #1737 / #1738 / #1739") is **edited by
  open PR #917** (adds #1740). Touching it here would textually conflict.

Every code/test/doc locus is therefore already merged or claimed by open #917. A
new PR would be redundant or conflict with #917, so this session deliberately
adds **no logic** — only this close-out note (matching the sanctioned
"handoff-only PR" precedent, e.g. PR #881 for the recon-escalation cluster).

## Operator action

1. **Deploy the merged digest to gmk** — `scripts/deploy-local.sh` (or `git pull`
   in `/home/sibyl/sibyl` + `uv sync` so the `.venv` picks up #908). This drains
   the entire #1734→#1753 static-unit cluster at once; the next 06:30 digest fire
   emits no ticket for any of these units.
2. **Close OPS #1753** (and any sibling static-unit tickets) — covered in `main`,
   not a code defect.
3. Optional: land open PR #917 to ship the sharper static cause_hint, but it is
   **not required** to resolve #1753.

## Triage shortcut for the next one (#1754+ of this shape)

`unit_file_state ∈ {static, disabled, masked}` + `active_state=inactive` +
empty `journal_tail` in an OPS_TICKET payload ⇒ **stale-code false positive**.
Current `main` (`is_failure`, #908) never emits these. Do **not** re-investigate:
deploy the digest to gmk and close the ticket. (A `failed` unit — distinct from
`inactive` — is always a real failure and IS reported; don't conflate them.)
