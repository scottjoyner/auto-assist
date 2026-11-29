# Scoped claim binding contract — static review note (2026-11-29)

Scope: bounded survey of branch `agent/repo6-assist-scoped-claim-ca` at base
`bc2aa67` (`security(fleet): bind machine approval and active allocation in
scoped claim`). Source-only review under `FLEET_LAUNCH_HOLD IO_PRESSURE`
(SSD 205 GiB). No builds, test execution, services, live graph or network
access beyond the git push of this note. No production changes.

## FACT — what the binding contract actually is

`src/assistx/scoped_machine_claim.py` is an unregistered, disabled-by-default
source-only transaction contract. `scoped_claim_task()` is not exposed through
FastAPI or the fleet worker; it requires `ASSISTX_ENABLE_SCOPED_NODE_CLAIMS=1`,
an authenticated exact node identity and a server-owned policy. All graph
authority is rechecked inside one write transaction, after the capacity
serial write lock.

The base commit `bc2aa67` binds two authorities that were previously
independent of the claiming node:

1. **Approval-ID binding.** The Task's machine-authorization approval ID must
   equal the approved node machine principal's approval ID, both resolved
   from the graph:
   `AND t.machine_authorization_approval_id=auth.approval_id` (line 110),
   where `auth` is `MachinePrincipalAdmission {node_id:$node_id,
   status:'approved'}` with matching generation, token epoch and artifact
   fingerprint (lines 85-90). No client-supplied approval ID is accepted.
2. **Foreign active-allocation exclusion.** A Task with a live active
   `AllocationReservation` owned by a *different* node cannot be claimed:
   `NOT EXISTS { MATCH (t)-[:HAS_ALLOCATION]->
   (other:AllocationReservation {status:'ACTIVE'})
   WHERE other.expires_at_ts>timestamp() AND other.node_id<>$node_id }`
   (lines 112-115). The comparison value is the authenticated node, not a
   client field; a same-node reservation is not a fence.

Both predicates are ANDed with the pre-existing claim fences (no claim ID,
claimed-by, session, lease, execution attempt or Paperclip dispatch) and the
capacity / active-Task bound. A rejected claim raises `ScopedClaimDenied`
inside the transaction so the serial-lock write rolls back.

## VERIFICATION — what was actually checked here

- Read back `src/assistx/scoped_machine_claim.py`,
  `docs/SCOPED_MACHINE_CLAIM_CAS_20261103.md`,
  `tests/test_scoped_machine_claim.py`,
  `tests/test_scoped_machine_claim_neo4j.py` and the `bc2aa67` diff; both
  bindings above are present in source and in the recorded contract.
- Static checks on this change: `git diff --check` and read-back. `py_compile`
  is not applicable (no Python added). No tests were run.
- Coverage recorded in source, not executed here:
  `tests/test_scoped_machine_claim.py::test_success_synthetic_contract_is_exact_and_only_uses_transactional_cas`
  asserts the literal strings `t.machine_authorization_approval_id=auth.approval_id`
  and `other.node_id<>$node_id`;
  `tests/test_scoped_machine_claim_neo4j.py` adds `wrong_machine_approval` and
  `foreign_allocation` negative modes through its disposable `neo4j_container`
  fixture.
- No production source, config, policy or graph was modified; this note is
  documentation only.

## NO_DATA — what was not verified

- No live Neo4j, canonical projection, `MachinePrincipalAdmission`, Task or
  `AllocationReservation` record was read or written.
- No real approval, allocation, lease or claim identifier was synthesized,
  backfilled or approved; no production slot was made available.
- No test, build or service was executed, and no network access beyond this
  branch's git push occurred.
- No evidence that the two bindings hold for any real node/task pair. The
  contract remains disabled and unexposed, and the production NO-GO in
  `docs/SCOPED_MACHINE_CLAIM_CAS_20261103.md` still stands.
