# Witness-side inbox checkpoint acceptance engine — 2026-12-03

## Status

This is a reference implementation of the witness-side verification and
durable compare-and-swap (CAS) engine. It is stacked on PR #677.

It is **not deployed**, is **not yet an independent administrative custodian**,
and does not authorize production retention or deletion. The tests use
isolated temporary custody roots and ephemeral signing keys.

## What changed

New module: `src/assistx/heavy_tombstone_witness_service.py`

`SQLiteInboxCheckpointWitness` implements the existing
`MonotonicCheckpointWitness` client protocol with witness-owned inputs:

- Local witness state directory and a separate witness signing-key directory.
- A separately pinned Ed25519 public key/fingerprint.
- A pinned archive anchor digest and independently custodied archive transport
  and archive keys.
- A separately custodied inbox key and owner/source identity.
- A configured replica root, delivery destination, projection key limit, and
  replica byte limit.
- An out-of-band genesis authorization callback bound to the exact genesis
  payload and replica locator.

The client supplies a checkpoint candidate and an untrusted `replica_id`
locator. The witness does not trust the locator by itself: it loads the receipt
from its own replica root and verifies that the full receipt SHA-256 equals the
candidate's `replica_receipt_sha256`, and that the receipt embeds the same
replica ID.

Each instance and state directory represents one checkpoint chain, pinned to
one namespace, inbox binding, and key epoch. Event and terminal-task chains
therefore use separate witness state instances/roots.

## Genesis enrollment

Genesis is not accepted through the ordinary client CAS path.

`enroll_genesis()` requires the configured out-of-band authorization
callback to approve the exact candidate payload and replica ID. It then:

1. Validates the sequence-zero checkpoint and pinned namespace, inbox binding,
   and key epoch.
2. Opens the archive through `open_custodied_reader()` using witness-owned
   archive custody and the independently pinned anchor digest.
3. Loads the inbox identity/key through `open_custodied_inbox_identity()`.
4. Re-derives the inbox event/task tombstone projection from authenticated
   archive segments.
5. Resolves the candidate replica and verifies its receipt digest, manifest,
   object inventory, and byte limit.
6. Restores the replica into isolated witness scratch and recomputes all 256
   partition inventories, roots, content root, and manifest identity.
7. Requires a generation-zero cold manifest before signing and storing genesis.

## Successor CAS

`compare_and_swap()` does not accept client-supplied partition counts or
content roots as proof. Before it can sign a successor, it:

1. Reads and verifies the current signed witness receipt.
2. Checks the caller's expected sequence and receipt digest.
3. Validates monotonic checkpoint succession.
4. Opens the archive and inbox identity from witness-owned custody.
5. Calls `verify_inbox_replica_handoff_from_custody()` to restore the actual
   candidate replica, re-derive the archive projection, verify the predecessor
   and candidate snapshots, and run exact set continuity.
6. Signs the exact candidate payload only after all proof gates pass.
7. Performs a second expected-head check inside a SQLite
   `BEGIN IMMEDIATE` transaction before updating the head.
8. Reads the committed signed receipt back and verifies its signature, digest,
   and sequence history before returning it.

The witness database uses SQLite `journal_mode=DELETE` and
`synchronous=FULL`. It stores immutable receipt history and a single head
pointer. Reads reject missing, forked, truncated, or digest-inconsistent
history. The transaction re-verifies the stored predecessor receipt before
advancing the head.

The client protocol now accepts an optional `replica_id` locator argument.
Existing in-memory test witnesses may omit it; this witness-side engine
requires it. The locator is not itself a signed checkpoint commitment: the
receipt digest in the signed payload binds the complete receipt, including its
embedded replica ID.

## Failure and retry semantics

- Wrong/missing replica locator: reject before advancing the head.
- Wrong receipt digest or replica contents: reject before signing.
- Wrong source identity, inbox key, archive anchor, or delivery destination:
  fail closed.
- Invalid or incomplete predecessor/candidate set: reject before signing.
- Stale expected sequence/digest: reject as a CAS conflict.
- Truncated witness receipt history: fail closed.
- Lost acknowledgement after durable commit: the client receives an
  `outcome unknown` error and must call `read_latest()`; it must not retry
  the write blindly.

## Local qualification

At the PR #684 review candidate:

- New witness-service integration tests: **6 passed**.
- Expanded 13-module storage/continuity/custody regression: **187 passed in
  45.73 s**.
- Python compilation: PASS.
- `git diff --check`: PASS.

The tests cover verified genesis enrollment, a signed successor, wrong replica
locator rejection, out-of-band genesis denial, truncated receipt history,
replayed expected-head rejection, and an acknowledgement lost after commit.

## Deployment and trust boundaries still open

This engine is a necessary service-side verification layer, not a deployed
external witness. The following are still required before it can be treated
as an independent monotonic authority:

- Deploy it on a host administered separately from the fleet operator.
- Provision its signing key, archive keys, inbox key, pinned public key, and
  archive anchor through independent custody procedures.
- Add an authenticated remote transport (for example, mutually authenticated
  TLS) and operator-only genesis enrollment. No network server or mTLS layer
  is included in this slice.
- Protect the witness state against whole-directory rollback. SQLite
  `synchronous=FULL` makes commits durable against ordinary process/power
  interruption, but an administrator who can restore an old copy of the
  entire state directory can roll the history back. Production deployment
  needs a separately administered monotonic anchor, such as a TPM NV counter
  or remote witness.
- Establish source-owner completeness evidence. Re-deriving tombstones from a
  pinned authenticated archive proves consistency with that archive; it does
  not prove that the upstream owner delivered every source event.
- Qualify NAS disconnect, NAS server restart, physical power loss, and witness
  backup/restore recovery.
- Keep production retention authorization and deletion disabled until those
  gates pass.

No service was deployed to Deathstar, X1-370, or the NAS. The test signing key
and custody files were generated under temporary test directories only.
