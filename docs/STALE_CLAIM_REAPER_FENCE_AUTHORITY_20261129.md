# Stale-claim reaper fence — authority contract (29 November 2026)

**Static source review only. NOT a runtime attestation and NOT an authority
change.** Recorded under `FLEET_LAUNCH_HOLD IO_PRESSURE`: no builds, tests,
services, network, graph queries, or wall-clock sampling were run to produce
this note.

## Scope

Single source of truth reviewed: `src/assistx/maintenance.py` at base `a4b770a`.
This note records the contract already implemented there. It does not modify,
extend, authorize, or revoke any runtime behavior.

## FACT — what the reaper predicate actually matches

`_STALE_CLAIM_REAP_CYPHER` (lines 33-67) selects a `Task` only when all of the
following hold:

- `coalesce(t.machine_authorized,false)=false` — machine-authorized tasks are
  fenced out. The source comment states this is legacy cleanup, **not** an
  approved machine Task revoker, and that the caller's transaction must keep
  this mutation separate from any machine-authorized Task transition.
- Exactly one of two expired-lease branches, each using a strict `<` against
  `timestamp()` (status is compared case-insensitively via `toUpper`):
  - status `CLAIMED` or `RUNNING` with a non-null `lease_expires_at_ts` that
    has already passed; or
  - status `CLAIMED_PASSIVE` with a non-null `passive_claim_expires_at_ts`
    that has already passed.
- Bounded by `WITH t LIMIT 2000` per pass.

On match the reaper sets status `READY`, nulls the active claim fields
(`claimed_by`, `agent_session_id`, `claim_id`, `claimed_at_ts`,
`lease_expires_at_ts`, both heartbeat timestamp fields), sets
`last_passive_claim_result='expired_stale_reaped'`, stamps both `updated_at`
and `updated_at_ts`, and `REMOVE`s the passive-claim fields. It returns only
`count(t) AS reaped` — no Task payload crosses the boundary.

## FACT — one predicate, two callers

Both authority paths converge on the same helper, so there is no second,
divergent reap predicate in this module:

- RQ path: `maintenance_job()` → `_reap_stale_claims(session)`.
- Independent daemon path: `run_stale_claim_reaper_loop()` →
  `_reap_stale_claims(session)`.

`_reap_stale_claims` calls `session.run(_STALE_CLAIM_REAP_CYPHER)` against the
single module-level constant. Reap failures are caught and logged in
`maintenance_job` (so retention cleanup continues) and in the daemon loop (so
the thread survives). The daemon loop sleeps 30 s before its first pass, then
uses `STALE_CLAIM_REAP_INTERVAL_SECONDS` (default 300), independent of whether
the RQ worker is idle.

## VERIFICATION (static only)

- Read-back of `src/assistx/maintenance.py` at `a4b770a` — facts above are
  source-level observations, not observed behavior.
- Source-traced both call sites to the shared `_STALE_CLAIM_REAP_CYPHER`
  constant (FACT section above).
- `git diff --check` for this change: clean (no whitespace errors).
- `py_compile`/test execution: not applicable. No Python production file was
  changed and no test was run; this is a Markdown documentation addition.

## NO_DATA

- No live Neo4j session, claim record, lease timestamp, or `reaped` count was
  observed; all figures above are read from source, not measured.
- No clock-skew or wall-clock measurement — the `< timestamp()` fence is
  recorded from source only.
- No RQ job or daemon thread was executed. Concurrency or mutual exclusion
  between the two callers is **not** empirically verified; "identical
  predicate" is a source fact, not a runtime serialization guarantee.
- No admission, fencing, revocation, or recovery evidence for production
  dispatch was collected. This note does not lift the deployment HOLD.

## Decision

Documentation only. No production or test-code change. The
`FLEET_LAUNCH_HOLD IO_PRESSURE` posture and the production NO-GO decision
remain unchanged.
