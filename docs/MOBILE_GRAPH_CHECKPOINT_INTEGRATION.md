# Mobile graph-backed physical execution integration

Status: review-only integration candidate. No production route or runtime authority is enabled.

## Single physical owner

The HeavySlotBroker may be configured with a mobile effect factory. In that mode
it does not create its legacy slot lock/marker or start its own heartbeat.
The factory creates one MobilePhysicalEffectLease against the same
FencedSlotLedger and the same broker-private marker directory. The mobile
effect lease is the sole owner of the slot flock, durable inflight marker,
renewal loop, pre-effect release and post-effect HOLD semantics. Each bridge
binds one graph task to one signed mobile claim; fan-out requires separately
authorized child claims and one bridge per child.

The broker calls the injected pre-dispatch admission callback only after the
physical effect lease exists and before begin_effect. That callback must consume
the owner-signed mobile permit and invoke MobilePhysicalLeaseCheck with
lease_supplier=lambda: effect.lease and effect_lock_check=effect.check_lock.
No request-supplied lease or callback is trusted. The effect lease's one
heartbeat also rechecks HeavySlotBroker runtime authorization, absolute
deadline and resource admission; a failed check signals cancellation and
retains the slot. The pre-dispatch callback must return literal True only
after both permit consumption and physical lease checking succeed.

## Checkpoint-before-release

The graph partition workflow writes IN_FLIGHT and its external witness CAS
before invoking the broker. The mobile graph bridge converts the exact heavy
broker terminal to MobileTerminalObservation, then calls
MobilePhysicalEffectLease.finish. Its persistence callback appends the typed
Completion to PartitionCheckpoint; the checkpoint commits its FULL-synchronous
hash-chain event and advances its independently pinned witness. Only after
a fresh signed witness read, checkpoint history verification, and receipt
validation may the physical effect lease release the SQLite slot and remove
the marker.

The outer graph workflow recognizes an identical already-persisted terminal
event and does not append a duplicate. A mismatch or missing witness remains
HOLD and is never retried.

## Failure semantics

- Failure before begin_effect can release the slot after a positive pre-effect
  refusal.
- Once begin_effect is recorded, timeout, cancellation, transport failure,
  lease loss, checkpoint failure, witness failure, or process interruption
  retains the slot and marker.
- A terminal result is not enough by itself: graph checkpoint persistence and
  fresh independent witness verification precede release.
- The broker's legacy lock/heartbeat path remains unchanged when no mobile
  effect factory is configured.
- This adapter does not establish GPU process identity, upstream quiescence,
  signer custody, or production deployment. Those remain separate acceptance
  gates.

