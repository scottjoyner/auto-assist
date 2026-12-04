# Heavy inference slot no-reclaim policy

## Invariant

An expired lease is not evidence that the physical inference has stopped. All
broker paths therefore treat an occupied, expired ledger row as unavailable.
`FencedSlotLedger.acquire()` defaults to `allow_expired_reclaim=False`, and
all legacy and heavy inference brokers explicitly use no-reclaim mode.

`free_slots()` reports only rows with an empty token, empty task/claim fields,
zero expiry, and an available fence epoch. It is a snapshot, not a reservation;
the broker still needs its private per-slot lock, durable inflight marker, and
atomic ledger claim.

## Resource admission

- `HeavyFencedBroker` requires owner-supplied `memory_ready()` and
  `slot_ready(target, slot)` callbacks. Both are checked before dispatch and
  during lease renewal. Missing, false, or failing callbacks deny admission.
- `HeavySlotBroker` requires an owner-supplied `resource_guard(target, profile)`
  and rechecks it before dispatch and on every heartbeat.
- The legacy `FencedBroker` checks ledger free capacity and the durable drain
  gate before dispatch. It also refuses expired occupied leases.
- Cross-mode locks and the shared runtime gate prevent legacy and multi-slot
  dispatch from racing during marker creation. Maintenance drains block new
  dispatches while allowing already-running calls to reach a terminal state.

## Recovery after ambiguity

A timeout, process crash, lease expiry, resource-guard failure after dispatch,
missing terminal receipt, or physical-slot mismatch leaves the inflight marker
and occupied ledger row in place. The broker does not retry or reclaim it.

There is deliberately no automatic per-slot clear operation. An expired slot
requires owner-controlled proof that the old worker's dispatch authority was
revoked and all physical effects terminated. Until a separately reviewed
reconciliation path exists, the conservative recovery is to retire the old
runtime generation and provision a new owner grant and slot ledger. Time alone
never reopens capacity.

## Compatibility

`allow_expired_reclaim=True` remains available only as an explicit low-level
compatibility choice for isolated tests or a separately authorized migration.
No inference broker in this repository opts into it. Production readiness
still depends on real owner-provided resource callbacks and runtime custody;
test fixtures that return `True` are not production admission evidence.
