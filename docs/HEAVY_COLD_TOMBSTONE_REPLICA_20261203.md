# Cold tombstone replica and restore protocol — 2026-12-03

## Status

This is an isolated review candidate stacked on exact tombstone set continuity
PR #676. It adds an untrusted replica protocol and a bounded synthetic
benchmark. It does not change the authoritative SQLite index, source archive,
production retention path, or deletion behavior.

No production database or existing NAS data is opened or changed by this code.
The benchmark uses synthetic HMAC keys and a disposable local SQLite database.

## NAS capability boundary

The X1-370 disposable CIFS probe recorded:

| Operation | Observed result |
| --- | --- |
| File fsync | PASS |
| Directory fsync | PASS |
| Single atomic file replacement | PASS |
| mmap reads | PASS |
| Hard-link creation | EINVAL |
| chmod(0700) | observed 0755 |
| chmod(0444) | observed 0555 |
| flock attempt | EACCES |

The current CIFS mount is therefore not qualified for authoritative cold
publication. In particular, neither hard-link no-overwrite publication,
POSIX mode enforcement, nor cross-host writer exclusion can be assumed.

## Replication model

The authoritative publisher remains on a qualified local POSIX volume. The
NAS is an untrusted byte replica.

Each transfer creates a new 128-bit random replica-attempt namespace:

- replicas/<replica-id>/objects/manifest-<sha256>.blob
- replicas/<replica-id>/objects/segment-<sha256>.blob
- replicas/<replica-id>/RECEIPT.json

The object identity is its SHA-256 digest. The attempt namespace prevents a
new transfer from reusing or overwriting a prior verified replica. Objects are
copied through same-directory temporary files, flushed, fsynced, atomically
replaced into their unique names, and read back for digest and length checks.
The objects directory receives one fsync barrier after the complete object
batch and before the receipt can be published; a failed barrier leaves the
attempt without a receipt.

The implementation does not call link, flock, or chmod on the NAS. It does
not rely on NAS ownership or permission bits. It does rely on the probed
file/directory fsync and atomic-replacement behavior; those operations still
require physical interruption qualification.

The transfer includes the full manifest ancestry to generation zero and every
content-addressed segment referenced by that ancestry. Identical segment
objects are copied once per replica attempt. No automatic garbage collection
or cleanup of incomplete attempts is performed.

## Receipt and verification

RECEIPT.json is canonical JSON and records:

- replica attempt ID and namespace/database/key-epoch binding;
- current manifest digest, generation, and content root;
- every manifest and segment object digest, byte length, kind, and partition;
- object count and total byte count.

The receipt is written only after every object has been copied and read back.
A failed transfer has no receipt and is not eligible for verification or
restore. Existing receipts are never replaced.

verify_cold_replica() re-reads every object and verifies:

1. Exact receipt schema, canonical encoding, ordering, and object inventory.
2. Every object's byte length and SHA-256 content address.
3. The complete manifest predecessor chain and generation sequence.
4. Namespace, database binding, and key-epoch consistency.
5. Every referenced segment's digest, length, partition placement, strict key
   ordering, count, bounds, and partition root.
6. Exact correspondence between receipt objects and manifest references.

A successful content verification is not authentication or freshness. A
locally restored older but internally valid replica could still pass. Supplying
expected_manifest_sha256 and expected_receipt_sha256 binds verification to
both digests obtained from a separately trusted live witness. The receipt
itself is unsigned and cannot authorize retention.

The manifest predecessor chain proves digest linkage, not append-only key-set
inclusion or source completeness. The external witness must run the exact-set
continuity verifier from PR #676 against independently obtained predecessor
and candidate partition streams, and separately validate archive/source-owner
completeness before signing the replica receipt digest. This replica module
does not replace either proof.

## Restore

restore_cold_replica() requires both the current manifest digest and the
replica receipt digest from the external witness. It:

1. Verifies the complete replica and its manifest ancestry.
2. Copies all objects into a new local staging directory.
3. Reconstructs the local cold-store layout, fsyncs the segment and manifest
   directories, and publishes the CURRENT pointer.
4. Opens and fully validates the reconstructed snapshot.
5. Uses Linux `renameat2(RENAME_NOREPLACE)` to atomically publish the staging
   directory. If the destination appears after the preflight check, publication
   fails without replacing the concurrent creator's directory.
6. Reopens the published destination and checks its manifest identity.

A failed restore does not overwrite an existing destination. The NAS copy is
never made authoritative merely because it contains a receipt.

## Bounded benchmark

scripts/benchmark-heavy-cold-replica.py is capped at 1,000,000 synthetic
keys. It measures:

- source-index insertion and local cold compaction;
- replica transfer and same-host read-back verification;
- content-addressed restore to local scratch;
- restored exact hit/miss lookups;
- SQLite integrity, source/cold/replica/restore byte footprints, and peak RSS.

Example local-only run:

    python scripts/benchmark-heavy-cold-replica.py \
      --rows 1000000 \
      --tmp-dir /home/scott/.cache

Example using an already-mounted disposable NAS directory:

    python scripts/benchmark-heavy-cold-replica.py \
      --rows 1000000 \
      --tmp-dir /home/scott/.cache \
      --replica-dir /mnt/nas/assistx-cold-replica-qualification

When --replica-dir is supplied, the script leaves its unique replica attempt
on that target for inspection. The run report explicitly distinguishes
same-host read-back from independent-host verification and external witness
anchoring. Omitting --replica-dir keeps the replica in disposable local
scratch and does not qualify NAS behavior.

## Qualification gates

1. Run the 1M synthetic benchmark on X1-370 with local NVMe source/restore and
   a disposable NAS target; retain the JSON report and replica ID.
2. Kill the process during object transfer, after the last object, during
   receipt publication, and during restore. Confirm that only a complete,
   read-back-verified receipt is selectable and that the previous replica is
   unchanged.
3. Disconnect and recover the NAS mount; re-verify every object and restore
   from the replica after remount.
4. Verify the same replica from a second host, not only from the publisher.
5. Provision an independently administered witness and have its service fetch
   and validate the exact replica evidence before signing the receipt digest.
6. Advance to 10M keys only after the bounded 1M run, restore, and interruption
   gates pass.

These steps are not yet completed by this code change. No NAS benchmark result,
power-loss guarantee, independent custodian, billion-key performance claim,
or production retention authorization is asserted.

Production deletion, hot-index reclamation, and retention remain disabled.
