# Partitioned exact tombstone index prototype — 2026-12-03

## Status and boundary

This is an isolated storage prototype. It is not yet wired into the qualified
inbox or graph-staging retention schemas, and it does not replace their current
exact HMAC-keyed indexes. No production database was opened, no production
retention authority was granted, and no production deletion was performed.

The prototype answers one narrow question: can exact 32-byte replay keys be
distributed across independently auditable B-trees without adding a
cross-database transaction boundary?

## Data model

- Input keys are already domain-separated HMAC-SHA256 digests, exactly 32
  bytes. The HMAC root key and source binding remain outside the database.
- The first digest byte selects one of 256 partitions.
- Each active partition is a separate SQLite WITHOUT ROWID table with a
  BLOB primary key and CHECK(length(key)=32).
- A binding manifest records schema version, partition count, key width and
  database binding.
- A partition catalog records each created shard in the same SQLite database.
  Table creation, catalog insertion and tombstone insertion occur in the
  caller's transaction.
- Duplicate insertion fails closed. Tombstones are append-only through this
  API; there is no delete or overwrite method.
- A lookup probes exactly one partition and uses its primary-key B-tree.
  There is no Bloom filter in the authoritative path.
- Streaming audits validate every key's width and partition placement, table
  schema, catalog agreement and exact cardinality. They also produce a stable
  SHA-256 content root plus 256 partition roots, including empty partitions.
  These are deterministic fingerprints, not authenticated receipts.

The catalog detects a missing table when its catalog row remains. It is not a
monotonic external anchor: restoration of an older database image that omits
both a partition and its catalog row still requires comparison with the
authenticated archive/checkpoint evidence. The prototype does not claim
rollback resistance. An older valid database can carry its older content root
with it; a separate trusted monotonic receipt is still required.

## Synthetic microbenchmark

### Historical initial-prototype comparison

The following paired runs were performed on the X1-370 local root ext4
filesystem using SQLite WAL and synchronous=FULL. Both the partitioned and
single-table baseline runs used the same 32-byte HMAC-SHA256 key-generation
method, 10,000,000 synthetic keys, 4,096-row insert batches, a 64 MiB SQLite
cache, 512 cached statements, 100,000 hit lookups, 100,000 miss lookups, a
full streaming key scan and `PRAGMA integrity_check`. Temporary databases
were removed after each run. These measurements are from the initial
prototype before per-lookup binding/catalog checks and content-root auditing.

| Measurement | 256 partitions | Single exact B-tree |
|---|---:|---:|
| Rows | 10,000,000 | 10,000,000 |
| Insert throughput | 186,606 rows/s | 183,342 rows/s |
| Hit lookup throughput | 208,380 lookups/s | 203,404 lookups/s |
| Miss lookup throughput | 214,826 lookups/s | 197,670 lookups/s |
| Full streaming audit | 2.418 s | 2.462 s |
| SQLite integrity check | 0.935 s | 0.942 s |
| Database bytes | 415,760,384 | 413,732,864 |
| Raw key payload | 320,000,000 | 320,000,000 |
| Integrity | ok | ok |

This is one run per configuration, not a statistically repeated benchmark.
The results are directional for that initial build only. They are not the
current hardened implementation and should not be used as its performance
claim. The roughly 0.5% database-size difference is expected partition
metadata and table overhead. It is not evidence of billion-event capacity.

### Current hardened 10-million-key qualification

The current implementation, including per-lookup binding/catalog validation
and deterministic content-root calculation, completed two 10-million-key runs.
Machine-readable reports:

- `reports/partitioned-exact-tombstone-10m-hardened-20261203.json`
- `reports/partitioned-exact-tombstone-10m-hardened-repeat2-20261203.json`

Both runs inserted 10,000,000 keys across all 256 partitions (320,000,000 raw
key bytes), returned exact hit/miss results, passed SQLite integrity checks,
and completed WAL checkpoints with `[0,0,0]`. Across the two runs:

- Insert throughput: 170,582–174,361 rows/s (57.35–58.62 s).
- Exact hit lookups: 63,605–67,286/s.
- Exact miss lookups: 60,597–67,921/s.
- Full streaming audit plus content-root calculation: 2.857–3.035 s.
- SQLite integrity check: 0.909–0.910 s; result `ok`.
- Database size: 415,485,952–415,490,048 bytes.

The two independent synthetic local-filesystem runs provide a preliminary
repeatability check, not a statistically powered benchmark. They do not
establish NAS behavior, 100M/1B capacity, or production retention readiness.

A separate 1,000,000-key run also passed with all 256 partitions active:
313,913 inserts/s, 233,935 hit lookups/s, 262,403 miss lookups/s, 0.238 s
full partition audit, 0.101 s SQLite integrity check and a 42,127,360-byte
database.

## Scale interpretation

At one billion 32-byte keys, raw key payload alone is 32 GB per index before
SQLite page, table, WAL, catalog and backup overhead. The inbox event index
and staging node index can each carry event-scale cardinality. Partitioning
does not reduce that raw payload, make SQLite a multi-writer engine, or
establish a cold-tier lookup SLA.

The 256-table prototype is a first partitioning primitive, not the final
billion-event architecture. A billion-event design still needs:

1. Integration with the synthetic inbox and staging retention transactions,
   including a verified streaming migration from current monolithic indexes.
2. Immutable cold partition segments with authenticated manifests, exact
   range/cardinality receipts, atomic publication, fsync and crash recovery.
3. A bounded hot delta for newly retired keys; cold lookup must remain exact.
4. Optional Bloom filters only as a negative-lookup accelerator. A positive
   Bloom result must always be confirmed by an exact lookup.
5. Compaction and key-rotation policy, plus a monotonic external checkpoint
   anchor to detect restoration of an older but internally valid database.
6. Repeated 10M/100M/1B tests on the actual local/NAS failure domains, with
   process restart, power-loss simulation, NAS interruption, cold lookup,
   restore time, disk amplification and sustained throughput measured.

## Production gates

The partitioned index has nineteen focused tests covering exact membership,
false-positive absence, duplicate rejection, partition balance, transaction
rollback, missing-shard detection, wrong-shard detection, manifest/catalog
schema tampering, binding mismatch, streaming iteration, transaction-required
binding, cross-database object reuse, second-connection reuse, cached schema
drift, catalog-row removal, trigger injection on manifest, catalog and partition
tables, manifest binding mutation, deterministic content roots across insertion
orders, and content-root change after exact-set mutation.

### Binding and schema hardening

The first review found that the index object could be rebound implicitly to a
second SQLite connection without checking that connection's manifest. It also
cached validated partition schemas without invalidating that cache after DDL.
The prototype now:

- Requires `bind()` to run inside the caller's transaction.
- Binds the object to one exact database binding and rechecks that manifest on
  every operation.
- Revalidates manifest, catalog, and all partition schemas when the connection
  changes or SQLite's schema version changes.
- Checks catalog/table agreement on every exact lookup, including after the
  partition was previously cached.
- Rejects triggers on manifest, catalog, and partition tables so hidden SQL
  side effects cannot silently rewrite the index during inserts.
- Detects a catalog row removed while its physical partition still exists.

The hardened one-million-key synthetic run is recorded in
`reports/partitioned-exact-tombstone-1m-hardened-20261203.json`: 280,976 inserts/s,
68,540 exact hit lookups/s, 57,220 exact miss lookups/s, 0.516 s full index
audit including the deterministic content-root calculation, 0.145 s SQLite
integrity check, and 42,131,456 database bytes. The content root is
`bb8939200c78f05c7f6ec0fd3003cb0d03dbebf83160b7dc4300a60b7fccd08b`.
This is one run, not a repeated benchmark. The earlier ten-million-key figures
above are from the initial prototype before the additional per-lookup binding
and catalog checks and before the deterministic content-root audit was added;
they should not be compared as if they were the same build.

### Non-destructive synthetic shadow migration

A separate helper, `shadow_copy_retired_tombstones`, now exercises the actual
source table shapes used by `inbox_retired_event(event_key)` and
`staging_retired_node(node_key)`. It requires an explicit synthetic-only flag
and owner callback, runs under a caller-owned transaction plus a private
savepoint, rechecks authority between bounded batches, copies keys into the
partitioned index, and performs a streaming exact-set comparison. The source
monolithic table is never deleted or rewritten. A partial destination, binding
mismatch, source schema drift, trigger, or mid-copy authorization revocation
fails closed and rolls back the entire shadow copy to the savepoint.

The shadow-migration helper has ten focused cases covering both source table
shapes, exact-copy preservation, idempotence, partial-destination holds,
synthetic-only and owner-authorization gates, source-trigger rejection,
binding mismatch, mid-copy authorization revocation with savepoint rollback,
and end-to-end copies from actual synthetic inbox and staging retention output.
It is a qualification path, not yet wired into either retention transaction. It
does not change the authoritative lookup path or production schemas.

The content root and partition roots are useful for a future authenticated
receipt, but they are not authenticated by this module and are not monotonic.
The prototype remains separate from production retention and still has no
external rollback anchor; a coordinated restoration of an older index and its
matching old root must be detected by comparing against separately protected
archive/checkpoint evidence.

Production deletion and destructive recovery remain disabled. A passing
microbenchmark, including the 10-million-key run, is not a production
admission decision.
