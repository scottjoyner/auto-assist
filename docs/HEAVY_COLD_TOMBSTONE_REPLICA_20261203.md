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

## Witness checkpoint handoff

The client now exposes
`build_successor_payload_from_verified_replica()`. It accepts the actual
`VerifiedColdReplica` result and rejects a mismatch between its receipt
digest, manifest digest, manifest generation, and the exact cold-manifest
audit before constructing the witness checkpoint payload. The checkpoint
therefore carries the replica receipt digest and the matching cold manifest
identity together.

The focused integration test creates a synthetic exact index, compacts it,
publishes a real local replica, verifies that replica, and then checks that the
witness payload contains the matching receipt digest, manifest digest,
generation, and content root.

This is a client-side binding guard only. The witness implementation is still
not deployed. Its production `compare_and_swap()` must use witness-owned
credentials to fetch and independently verify every replica object, validate
the manifest chain and exact-set continuity against its own previously
witnessed partition streams, and validate source-owner archive evidence before
durable CAS and signing. Signing a client-supplied digest without those checks
would only make the client's claim monotonic, not independently true.

## Exact continuity handoff integration

The replica branch now includes
`verify_and_build_replica_successor()` in the exact-continuity module. It
combines the signed predecessor, all 256 old/new key streams, the exact cold
manifest audit, and the verified replica result into one frozen canonical
successor payload. The payload rebuilt from the cold audit and replica must
byte-match the proposal that passed the exact set-inclusion scan.

The integration tests cover both an append-only successor using real cold
snapshot readers and a net-growth substitution attempt that removes a prior
key. The latter is rejected before any witness publication.

This is a client-side admission guard, not an independent custodian. The
external witness must independently repeat the exact set scan from its own
stable evidence, validate source-owner archive completeness and replica
custody, and only then commit/sign the exact candidate bytes.

### Custodied archive head binding

The handoff now also has a stricter entry point that accepts a
`GraphArchiveReader` opened through the separately pinned archive-custody
loader. It audits the trusted archive prefix before and after exact-set and
replica validation, then derives the checkpoint cursor/head from that verified
archive instead of trusting caller-supplied values.

A real archive/custody integration test verifies the separate transport and
archive keys, pinned anchor digest, complete archive audit, cold snapshot,
replica, and resulting witness payload. The independent witness must still
repeat this validation and establish source-owner completeness; this client
path does not establish administrative separation by itself.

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

## Observed NAS qualification — 2026-12-03

All runs below use synthetic HMAC keys and disposable replica namespaces.
They do not open or alter production tombstone data.

### X1-370 initial 100k smoke (before batched directory fsync)

- 100,000 keys; 256 active partitions.
- Local compaction: 0.934 s.
- CIFS replication including initial read-back: 14.202 s.
- Separate same-host verification: 0.034 s.
- Local restore: 0.810 s.
- Peak RSS: 99.5 MiB.
- Replica ID: `2f750dc90a95f01306c56e42b1870bbd`.
- Report: `/nas/.assistx-cold-replica-qualification-20261203/benchmark-100k-20261203.json`.

This run predates the batched directory-fsync optimization and is not a
before/after controlled comparison.

### Deathstar 100k smoke (batched directory fsync)

- 100,000 keys; 256 active partitions.
- Local compaction: 3.042 s.
- CIFS replication including initial read-back: 18.136 s.
- Separate same-host verification: 0.405 s.
- Local restore: 1.908 s.
- Peak RSS: 32.5 MiB.
- Replica ID: `9f82fd7f08de29cf8bfd9a0585a56305`.
- Report: `/nas/.assistx-cold-replica-qualification-20261203/deathstar-batched-100k/benchmark-100k-20261203.json`.

The different host and workload conditions mean this timing must not be
interpreted as a regression or improvement relative to the X1-370 run.

### Deathstar 1M bounded benchmark (batched directory fsync)

Executed at low process priority (`nice 19`, idle I/O priority) on Deathstar
with local NVMe scratch and a disposable CIFS replica target.

| Measurement | Result |
| --- | ---: |
| Synthetic keys | 1,000,000 |
| Active partitions | 256 / 256 |
| SQLite insertion | 5.893 s |
| Local cold compaction | 5.307 s |
| NAS replication including initial read-back | 20.305 s |
| Separate same-host read-back verification | 2.185 s |
| Local restore | 6.157 s |
| 100k exact hit lookups | 6.102 s |
| 100k exact miss lookups | 5.934 s |
| SQLite source | 42,131,456 bytes |
| Local cold snapshot | 32,091,429 bytes |
| NAS replica including receipt | 32,124,175 bytes |
| Restored snapshot | 32,091,429 bytes |
| Peak process RSS | 72.2 MiB |
| SQLite integrity / WAL checkpoint | ok / [0, 0, 0] |

- Replica ID: `c574ed9080a0fabfbadbea521c341b6b`.
- Manifest SHA-256: `d2946e706a145621c84ee054aa857644449cc389226b1ce79c56c4707e2d8f7b`.
- Receipt SHA-256: `1af385ee703d63fb267e4f8c7ec54bb91d08e99266379d5b469e2c6ceed36e36`.
- Report: `/nas/.assistx-cold-replica-qualification-20261203/deathstar-1m-batched/benchmark-1m-20261203.json`.

### Independent OptiPlex verification and restore

OptiPlex 9030 independently fetched the current PR code at commit
`2893fc81f9d6451e88383eeeb9ac77ac0cbc0e1d`, read the Deathstar-produced
replica over CIFS, verified all 257 objects, and compared the manifest and
receipt digests with the benchmark report. It then restored into a new local
directory and audited 1,000,000 rows across 256 partitions with an exact
content-root match.

The verifier correctly reported `freshness_anchored=false`: the expected
digests were operator-supplied benchmark evidence, not an external witness.
This is independent-host integrity and restore evidence, not anti-rollback
authority.

**Remaining distinction:** the 1M capacity run is qualified on Deathstar and
the resulting replica is independently verified/restored on OptiPlex. The
planned X1-370 1M hardware-specific rerun remains outstanding while X1 I/O
pressure is elevated.

### Actual CIFS process-termination qualification

A separate disposable run on Deathstar exercised the real CIFS mount and
terminated child processes with `os._exit()` at three publication boundaries:

| Termination point | Observed state | Result |
| --- | --- | --- |
| After first object publication during transfer | 1 object, no receipt | PASS |
| After complete object batch and directory fsync, before receipt | 3 objects, no receipt | PASS |
| After first local restore object, before directory publication | Destination absent; staging orphan remains | PASS |

The previously verified replica remained readable and verified after all three
terminations. This demonstrates process-crash behavior against the mounted
CIFS share; it is not a power-loss or NAS-server crash test.

- Host: Deathstar XPS-8920.
- Repository commit: `e1226b4f93484ea5b44fa592673cd9d2c5101cf3`.
- Preserved prior replica ID: `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa`.
- Report: `/nas/.assistx-cold-replica-qualification-20261203/process-kill-cifs-deathstar-20261204/process-kill-cifs-report.json`.
- Report SHA-256: `c9a6661c0a21abee900fc5e44520219c304e7042470718eabdd2759fb0262cb8`.

## 1,010,000-key exact-continuity + replica qualification — PASS

A fresh synthetic workload on Deathstar exercised the combined continuity and
replica handoff, starting from a one-million-key predecessor and adding a
10,000-key delta. The candidate cold compaction merged the prior immutable
snapshot with the new hot delta.

| Measurement | Result |
| --- | ---: |
| Previous exact tombstones | 1,000,000 |
| Candidate exact tombstones | 1,010,000 |
| Added tombstones | 10,000 |
| Partitions | 256 |
| Previous snapshot compaction | 4.907 s |
| Candidate snapshot compaction | 4.534 s |
| CIFS replica publication/read-back | 71.222 s |
| Exact set-continuity + replica handoff | 1.007 s |
| Peak process RSS | 35.2 MiB |
| Replica objects | 514 |
| Replica bytes | 64,502,782 |

The 514 objects retain both immutable generations (historical and current
partition segments plus manifests), not just the latest manifest's files.
The exact continuity verifier streamed all predecessor and candidate
partitions and proved all 1,000,000 old keys survived.

- Host: Deathstar XPS-8920.
- Repository commit: `2d42b6a562e5631bdb5e8ec0416f240c6d5328a1`.
- Replica ID: `dddddddddddddddddddddddddddddddd`.
- Manifest SHA-256: `8d7516714da995d5393595d67f8ab36329b4f70680b65523a104deaccdb64447`.
- Receipt SHA-256: `c46b1cea73d3ac66e90ca6562ac10a5e1c1dd187273eefa81835dde8b4b06655`.
- Continuity report: `/nas/.assistx-cold-replica-qualification-20261203/continuity-1m-deathstar-20261204/exact-continuity-1m-report.json`.
- Continuity report SHA-256: `d9b15aba25e2cf91ea5678304326af1b50e4b1461c0b64a333a646e3fc2a053d`.

### Independent OptiPlex verification and restore

OptiPlex 9030 independently read and verified all 514 replica objects over
CIFS, matched the manifest and receipt digests, restored the snapshot to a
new local directory, and audited exactly 1,010,000 rows across all 256
partitions with an exact content-root match.

- Verifier/restorer: OptiPlex 9030 AIO.
- Restored rows: 1,010,000.
- Restored content root: matched Deathstar report.
- `freshness_anchored=false`: expected digests came from the benchmark report,
  not an independent monotonic witness.
- Restore report:
  `/nas/.assistx-cold-replica-qualification-20261203/continuity-1m-deathstar-20261204/optiplex-cross-host-restore-report.json`.
- Restore report SHA-256: `90463d5fe8fb00c945e3aa633af01b1b575cb7fd7744250808ce1d766bd49e9e`.

This demonstrates million-key exact-continuity performance and a second-host
restore of the resulting 1.01M-key replica. It does not establish external
freshness, anti-rollback authority, independent witness custody, or source
archive completeness.

## Qualification gates

1. Repeat the 1M benchmark on X1-370 with local NVMe source/restore and a
   disposable NAS target once its I/O pressure clears. The Deathstar 1M run and
   independent OptiPlex verification/restore are complete.
2. Actual process termination on the mounted CIFS share is complete for
   partial transfer, post-object-batch/pre-receipt, and interrupted restore.
   CI also exercises these boundaries in isolated subprocesses. Abrupt NAS
   disconnect, server restart, and power-loss qualification remain outstanding.
3. Disconnect and recover the NAS mount; re-verify every object and restore
   from the replica after remount.
4. Independent-host verification and restore are complete for the 1M Deathstar
   replica on OptiPlex; repeat after NAS remount as part of gate 3.
5. Provision an independently administered witness and have its service fetch
   and validate the exact replica evidence, source-owner archive proof, and
   PR #676 exact-set continuity before signing the receipt digest.
6. Advance to 10M keys only after X1-370 1M, physical interruption, remount,
   and witness gates pass.

The 1M capacity benchmark, independent-host restore, and process-termination
tests against the actual CIFS mount are now demonstrated. They do not establish
power-loss durability, NAS server restart/disconnect recovery, independent
custody, anti-rollback freshness, source completeness, a billion-key
performance claim, or production retention authorization.

Production deletion, hot-index reclamation, and retention remain disabled.


### Inbox tombstone projection qualification

The exact-continuity work now also has a synthetic inbox-specific path for
both `inbox_retired_event` and `inbox_retired_task`. It uses the separately
derived inbox source key and validates its source ID/owner binding and the
downstream delivery binding; it does not reuse the archive transport key as
the inbox key. The integrated handoff restores the actual cold replica,
checks predecessor manifest ancestry, streams exact continuity, and
re-derives the tombstones from authenticated archive events.

At X1-370, 16 focused inbox projection/handoff cases passed, including
wrong source ID, owner, inbox key, and delivery destination; the broader
related 12-module suite passed 169 tests in 42.73 seconds at
`b5a0647aca1e9e1401d82934cf0be6119d6be1b2`. This is synthetic
functional qualification, not a million-key v3 inbox performance benchmark.
Independent key custody, source completeness, external witness CAS, physical
NAS interruption/restart qualification, and production retention remain
outstanding. The existing 1.01M-key result is specifically a v2 continuity
benchmark and must not be extrapolated to the new inbox projection path.


### Protected inbox key custody entry point

The integrated inbox replica verifier now has a custody-loading entry point.
It reads the 32-byte inbox key and canonical source/owner/binding record from a
separate owner-protected directory, validates the binding against the signed
predecessor, checks key separation from the archive transport identity, and
applies a separate source authorization callback. The handoff caller no
longer supplies raw inbox key bytes or source/owner strings. This remains
same-UID filesystem custody, not independent administration or an external
witness. The 12-module focused component suite now passes 178 tests in 48.86
seconds at `d8ab6f0f2ef2c65af94bf53ee80bb4d11e77b6ca`.


### Signed key-epoch pinning

The canonical inbox custody identity now also records the key epoch. The
loader compares source ID, normalized owner, binding, and epoch to the
verified signed predecessor before returning the key to the handoff. A
mismatched epoch is rejected; actual key rotation remains a separately
reviewed migration and is not inferred from a changed file. The refreshed
12-module component suite passed 179 tests in 41.96 seconds on X1-370 at
`aa256bb4e7abb61662b1e233c91daf7fab6f8814`.
