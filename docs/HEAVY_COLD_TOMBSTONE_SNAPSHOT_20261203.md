# Immutable cold tombstone snapshots — 2026-12-03

## Status and scope

This is an isolated synthetic storage prototype, stacked on the monotonic
witness client review. It does not replace the authoritative SQLite replay
indexes and does not delete or rewrite their rows. No production database,
NAS share, retention grant, or deletion path was used.

The prototype tests whether exact 32-byte binding-scoped HMAC tombstones can
be represented as immutable, content-addressed, sorted partition files while
keeping the existing SQLite index available as the hot source.

## On-disk layout

- Up to 256 immutable segment files, one per active first-byte partition.
- Each segment is a strictly sorted stream of fixed-width 32-byte keys.
- Segment names are SHA-256 content addresses; files are owner-owned and
  read-only after publication.
- An immutable canonical manifest records namespace, database binding, key
  epoch, generation, predecessor digest, per-partition counts and roots,
  segment digests and bounds, total cardinality, and aggregate content root.
- A small mutable CURRENT pointer names the latest manifest digest.
- All segment and manifest files are fsynced before the pointer is atomically
  replaced. A crash before pointer replacement leaves the previous snapshot
  authoritative; unreferenced files are harmless and are not automatically
  deleted.
- A same-host flock serializes local writers. It is not a cross-host lock or
  a substitute for the external witness CAS.

The aggregate content root and per-partition roots use the exact same domain
separation and byte ordering as PartitionedExactTombstoneIndex.audit().
The cold audit also exposes its manifest digest and generation. Those fields
are now included in the monotonic witness checkpoint payload so a future
external witness can anchor the exact immutable manifest, not only its logical
key-set root.

## Compaction behavior

compact_partitioned_index_to_cold() requires a caller-owned SQLite read
transaction. It streams the existing cold partition and the source index's
sorted iterator through a merge, removes overlap duplicates, and writes a new
immutable snapshot. This supports both a full current index and a hot-delta
index layered over prior cold keys.

Important properties:

- Memory use is bounded by streaming iterators and SQLite/mmap page caching;
  the complete key set is not materialized in Python.
- Membership is exact binary search over the sorted fixed-width segment.
- There is no Bloom filter in the authoritative lookup path.
- Segment digest, key ordering, partition placement, cardinality, bounds, and
  partition root are checked when a snapshot is opened. This is a full streaming
  O(N) verification pass, not a constant-time startup. A changed file stat
  fingerprint triggers revalidation before subsequent lookup.
- The source SQLite index is never changed. There is no hot-row deletion API.
- Previous manifests and segment files are retained; no automatic garbage
  collection or destructive compaction is implemented.

## Integrity and rollback boundary

The manifest and segment hashes detect corruption, truncation, wrong-partition
placement, and mismatched content. They do not authenticate the publisher or
prove freshness. CURRENT is a local pointer and can be restored to an older
valid manifest; the tests demonstrate that this local restore is internally
consistent and is not detected by the cold store alone.

The witness checkpoint now carries both cold_manifest_generation and
cold_manifest_sha256. Once a separately administered witness is deployed,
local restore must compare the live witness head and verify that the current
cold audit matches the witnessed counts, roots, and manifest identity. The
witness service must independently fetch and validate the manifest and its
archive/replica evidence before signing. A client-supplied digest by itself is
not an independent content attestation.

No fleet TPM, local lock file, SQLite table, or local manifest is treated as a
monotonic authority. If the external witness is unavailable, admission remains
HOLD. The local writer lock only serializes cooperating processes on one host;
it does not provide cross-host NAS coordination.

## Capacity interpretation

This is a storage-layout prototype, not a compression claim. The segment payload
remains 32 bytes per key: one billion keys still require 32 GB of raw key bytes
per logical index, before filesystem, manifest, replication, and backup
amplification. At one billion keys, an evenly distributed partition averages
about 125 MB of key payload, but that is arithmetic, not a measured capacity
result.

The representation changes the operational shape: immutable files, bounded
manifest metadata, exact mmap lookup after validation, streaming rebuild, and a
clear cold/hot boundary. No at-rest encryption layer is implemented; the
payload contains keyed HMAC digests rather than raw identifiers, but filesystem
permissions are not a substitute for encrypted storage. It does not establish
100M or 1B throughput, cold-tier SLA, NAS behavior, or restore capacity.

## Tests and evidence

The focused cold-store suite covers exact hit/miss lookup, root equivalence with
the source index, full-to-delta union, overlap deduplication, source-row
preservation, crash-before-pointer publication, segment corruption after open,
corrupt pointer rejection, wrong identity/key epoch, symlink rejection,
missing predecessor rejection, empty snapshots, and the expected limitation of
local pointer rollback.

The witness tests additionally cover binding the cold manifest digest and
generation into the signed checkpoint, checking a local audit against the
witnessed receipt, and rejecting manifest-generation rollback.

These are local filesystem and software-contract tests. They do not qualify a
real CIFS/NAS interruption, power-loss behavior, cross-host locking, external
witness availability, independent custodian administration, or production
retention.

## Next gates

1. Provision the independently administered witness and validate source-owner
   archive/replica evidence on the witness side.
2. Exercise the cold snapshot on a disposable real CIFS share with process
   death, lost acknowledgements, server restart, and stale-mount recovery.
3. Add a read-only cold-tier deployment principal and verify segment immutability
   across process restart and host reboot.
4. Measure repeated 10M and 100M key builds, exact hit/miss latency, cold lookup,
   disk amplification, and restore time before considering 1B tests.
5. Keep the source SQLite index authoritative until a separately reviewed
   witness-backed retention transaction proves that every tombstone is
   durably represented in the cold snapshot and replica.

Production deletion, hot-index reclamation, and retention authorization remain
disabled.
