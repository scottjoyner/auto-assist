# Mobile physical execution lifecycle

Status: review-only implementation candidate. No production route, host,
runtime, credential, model endpoint or dispatch path is wired by this document.

## Required ordering

1. The trusted host coordinator acquires a real FencedSlotLedger lease.
2. It constructs MobilePhysicalEffectLease with that lease, the exact
   MobileTarget, signed-claim-derived MobileAdmissionIdentity, a private
   owner-controlled marker directory, and mandatory owner/persistence callbacks.
3. It supplies lambda: effect.lease as MobilePhysicalLeaseCheck.lease_supplier and
   effect.check_lock as MobilePhysicalLeaseCheck.effect_lock_check.
4. It consumes the v2 dispatch permit. The physical checker now requires both
   the exact SQLite lease and the held OS effect lock/marker.
5. Immediately before calling the native transport, it calls
   effect.begin_effect(). The returned cancellation event is advisory: a
   cancellation request is not proof that the upstream model server stopped.
6. The transport returns a terminal observation bound to execution ID, runtime,
   generation, artifact, slot, epoch, lease-token digest and response digest.
7. effect.finish() calls the durable terminal writer, independently verifies
   its signed witness receipt, writes the receipt reference into the fsynced
   marker, stops renewal, revalidates custody, releases the SQLite lease, and
   finally removes the marker.

The terminal writer must be idempotent by execution ID. Its receipt must bind
the exact target, slot lease, response digest, persisted timestamp and a fresh
witness generation/root. The independent verifier must validate the signature
and witness freshness; a local callback returning True is only a synthetic
test fixture, not production evidence.

## Failure behavior

- Before begin_effect, an explicit pre-effect refusal may call
  release_before_effect().
- After begin_effect, timeout, transport failure, lease-renewal failure,
  invalid terminal identity, persistence failure, witness rejection or process
  interruption retains the slot and marker.
- Lease renewal runs during both generation and terminal persistence. Renewal
  failure signals cancellation and moves the execution to HOLD; it never
  releases the lease or marker.
- A process crash releases the kernel flock but leaves the durable marker.
  A successor must reject that marker. Recovery requires an independently
  authorized owner to prove upstream quiescence and reconcile the terminal
  journal; there is no automatic reclaim or retry.
- If terminal persistence succeeds but lease release or marker removal fails,
  the journal remains authoritative evidence, but the request remains HOLD
  until owner-mediated reconciliation.

## Trust boundary

The SQLite lease and POSIX flock/marker are host-local controls. They do not
prove that every route to the model server is mediated by this coordinator,
that a privileged host administrator cannot bypass the lock, or that a
remote server has stopped after a client disconnect. Production requires
independent runtime-process/artifact attestation, exclusive upstream
network/credential custody, an independently witnessed terminal store,
bounded owner callbacks, and real hardware acceptance.

The tests use disposable SQLite databases, synthetic identities and callbacks.
They do not authorize production inference.
