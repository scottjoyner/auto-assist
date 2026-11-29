# Exact-claim heartbeat + unattributed-status quarantine: static contract note

**Date: 2026-11-29. Slice 41B/5. Status inherited from base 0657f2ff: research-only
HOLD / production NO-GO. Both guards remain opt-in and OFF by default.**

This note records only what is observable in the source on this worktree. It does
not change runtime behavior, run tests, open services, or relax any gate.

## Bounded survey (what was actually read)

Top-level tree, `README.md`, `src/assistx/` listing, and the four files touched by
base commit 0657f2ff:
- `src/assistx/legacy_task_writer_guard.py`
- `src/assistx/neo4j_client.py` (opt-in call sites, lines ~1500 and ~2424)
- `tests/test_legacy_task_writer_guard.py` (synthetic, no-network)
- `tests/test_legacy_task_writer_guard_neo4j.py` (disposable Neo4j)
- `docs/research/LEGACY_HEARTBEAT_STATUS_QUARANTINE_20261103.md`

## CONTRACT — FACT (read from source)

1. **Opt-in, not default.** `Neo4jClient.heartbeat_task` delegates to
   `strict_legacy_heartbeat` only when `ASSISTX_ENABLE_STRICT_LEGACY_HEARTBEAT=1`.
   `Neo4jClient.update_task_status` calls `reject_unattributed_status_change`
   only when `ASSISTX_ENABLE_STRICT_UNATTRIBUTED_TASK_STATUS=1`. Otherwise the
   legacy paths run unchanged (and remain unsafe by design).

2. **Pure pre-DB heartbeat predicate.** `strict_legacy_heartbeat` decides denial
   from injected arguments *before* any session is opened, returning `None` when:
   `task_id`/`agent_id`/`claim_id` are blank/non-string; `session_id` is present
   but blank/non-string; `status` is anything other than `None` or `"RUNNING"`;
   `lease_seconds` is not an `int` in `1..900` (`bool` is excluded); `metadata` is
   not a dict, is non-JSON-serializable/non-finite, or serializes past 4096
   bytes. No `_session()` call occurs on any of these paths.

3. **Exact-claim transaction contract.** Eligibility requires a unique
   `WorkSupplyState{name:'canonical'}` lock row (serial increments), then a
   separate post-lock match requiring `size(matches)=1`, exact `claimed_by` +
   `claim_id` (non-null), `execution_attempt>0`, fresh lease, status in
   `CLAIMED|RUNNING|PAUSING`, matching-or-null session, and absence of every
   machine/targeted/Hermes/projection/Dispatch marker. Terminal status cannot be
   set via heartbeat, `PAUSING` is never reopened, the claimed session is
   immutable, and lease extension is clamped to `1..900`. Denial raises
   `LegacyWriterDenied` internally and is returned to the caller as `None`.

4. **Quarantine predicate.** `reject_unattributed_status_change` has no actor,
   claim, session, or lease input, so it raises `LegacyWriterDenied` for *every*
   direct status value. It cannot authenticate a transition from `(task_id,
   status)` alone.

## VERIFICATION (performed in this slice)

- `git diff --check` on this note: PASS (no whitespace errors).
- `python -m py_compile` on the guard module and both test modules: PASS (source
  parses; no import/execution performed).
- Read-back of the note against the source contract above: consistent.
- Existing hermetic coverage (NOT run by this slice): `test_legacy_task_writer_guard.py`
  28 source cases with `FakeNeo`/`FakeTransaction` — no real lease, Bolt, or
  network; includes the "bad input denied without opening database" matrix and
  the full quarantine-rejection matrix. `test_legacy_task_writer_guard_neo4j.py`
  holds 20 disposable-loopback cases but is excluded from this static-only slice.

## NO_DATA

- No tests were executed, no Neo4j/container/service started, no Bolt port,
  lease, clock, or network call exercised in this slice.
- No production database, live Task, real claim, or signed admission was read or
  written; the two baseline bypasses remain reproduced only on synthetic data
  as recorded in the 2026-11-03 note.
- No timing, throughput, count of unresolved writer sites beyond the 45 already
  cited, or runtime readiness figure was re-measured here.
- No config, env, gate, rollout, credential, route, or production change made.
  Guards are still OFF by default; HOLD / production NO-GO unchanged.
