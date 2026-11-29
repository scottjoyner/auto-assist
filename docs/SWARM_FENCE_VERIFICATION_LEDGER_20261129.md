# Swarm completion-race / ownership fence verification ledger — 2026-11-29

**SOURCE-ONLY / PRODUCTION HOLD / NO LIVE DATA.** Static record only. Under
`FLEET_LAUNCH_HOLD IO_PRESSURE` no test that needs a disposable Neo4j, swarm,
network or credential was executed, and no graph, model, swap or service was
changed. This note complements (does not replace) the design/handoff note
`SWARM_TASK_FAILURE_LEASE_OWNERSHIP_20261103.md`.

## Scope audited

Base commit `8dd1b10` (`security(swarm): serialize completion races and fence
failure/lease ownership`) on branch `agent/repo6-assist-swarm-ownership-20261129`.
Only source read; no production code modified by this ledger.

## Fencing contract (as implemented in source)

### 1. Completion race serialization — `src/assistx/neo4j_client.py:1546` (`Neo4jClient.complete_task`)

- A **write** lock is taken on the exact Task row first:
  `SET t.completion_lock_serial=coalesce(t.completion_lock_serial,0)+1`
  (`:1571`–`:1578`). It is acquired *before* any prior completion ID, claim,
  lease or Task-status check, so competing fresh/replay completions serialize.
- The lock, Task transition, `AgentRun` creation and optional outcome memory
  all run inside **one** `session.execute_write(_tx_complete)` (`:1703`).
- Denial and valid replay abort via private exceptions (`_CompletionDenied`,
  `_IdempotentReceipt`), rolling back the preliminary lock increment;
  the wrapper converts them to `None` / the read-only receipt (`:1701`–`:1707`).
- Idempotency is a **read-only** receipt lookup (`:1579`–`:1621`). A prior
  `AgentRun` matching the completion ID is accepted only if agent, status,
  Task status, completed_by, non-empty claim/session, matching claim/session
  on both Task and run, matching `execution_attempt` (int, >= 1, equal on
  both), summary and `result_json` all agree. Any mismatch, or **duplicate
  completion keys** (`len(priors) != 1`), is denied — never picked from.
- A fresh completion requires `t.status IN ['CLAIMED','RUNNING']`, exact
  `claimed_by`, and (when supplied) matching claim/session, with a lease that
  is absent or in the future (`:1625`–`:1631`).

### 2. Failure fence — `src/assistx/swarm_core.py:899` (`fail_task`)

- Active Task only: status `CLAIMED`/`RUNNING`, `claimed_by=$agent_id`, exact
  **non-null** `claim_id` and `agent_session_id`, and an unexpired lease.
- `coalesce(machine_authorized,false)=false`: Tasks explicitly marked
  `machine_authorized=true` are refused.
- A retryable failure returns the Task to `READY` and clears old claim,
  session, owner and lease; a terminal failure keeps the claim and can never
  be reset by a replay. The legacy unclaimed-`READY` path requires *no*
  claim/session/owner and no caller credentials — it is operator-controlled,
  not machine authorization.

### 3. Lease-renewal fence — `src/assistx/swarm_core.py:958` (`set_task_lease`)

- Requires exact owner + session + claim, active status, an **unexpired**
  existing lease, `machine_authorized=false`, and an integer duration in
  `1..900` seconds. Bare Task-ID-only renewal returns `False` (safe no-op);
  an expired or foreign-owner lease is never extended.

### 4. Expired-lease sweep — `src/assistx/swarm_core.py:999` (`release_expired_task_leases`)

- Releases only an active Task with an **explicit** (`IS NOT NULL`) lease
  older than `now`, `machine_authorized=false`; a missing lease is never
  invented as expired, and `now_ms=0` now means zero (not "current time").
- Clears old owner, session, claim, claimed time and lease; no terminal/reset
  write is permitted.

## Verification performed (static only)

- `git diff --check` on this worktree: clean (no whitespace errors).
- Read-back of all four cited source regions and of the owning tests:
  `tests/test_swarm_task_ownership_fences.py` (disposable-Neo4j ownership/
  lease/race matrix, including competing failure/renewal and sweep-vs-late-
  write cases) and `tests/test_backend_completion_replay_cas.py` (the repeated
  10-round, two-writer completion race asserting exactly one persisted
  `AgentRun`). No real Task IDs, secrets or live endpoints are in those files.
- Python syntax (`py_compile`) of the cited source modules compiles; no test
  was run (see Hold below). No production change is part of this ledger.

## NO_DATA / remaining HOLD

- **NO_DATA** for live completion races: no production graph was observed, so
  the one-`AgentRun` invariant is verified only by source reading and the
  isolated test definitions, not by an executed run in this slice.
- Global Task authority is **not** certified. `maintenance.py` zombie reapers,
  passive-claim paths, `execution_control` revocations, generic claim/
  heartbeat writes, external task creators/cancellers and signed work supply
  are not shown to coordinate with this lock.
- Legacy unclaimed-`READY` failure remains reachable by operator credentials;
  machine Task claims stay disabled. Production admission, node identity,
  model/path custody and anti-rollback remain **NO-GO**.
- Do not merge or deploy this branch in isolation; do not count synthetic
  outcomes or outbox deliveries as productive LLM generations.
