# Inbox v3 archive projection and replica qualification — 2026-12-03

## Scope and safety boundary

This qualification exercises the synthetic inbox-v3 path on the current
review candidate. It does not open a production inbox database, use production
keys, advance a live retention cursor, delete records, or authorize
reclamation.

The benchmark builds a real synthetic graph staging stream and authenticated
archive, derives the two inbox replay-index namespaces independently,
compacts them into exact cold snapshots, publishes replicas, reads replicas
back, restores them, and verifies exact archive-derived tombstone projection
and predecessor continuity.

The benchmark is implemented in
`scripts/benchmark-heavy-inbox-v3.py`, capped at 1,000,000 synthetic events.
It records separate flags for external witness anchoring, freshness, source
owner completeness, independent administrative custody, physical power-loss
qualification, production retention authorization, and production deletion.

## Implementation changes

At review head `2382fc90803ce22dfcc636441954eb36554d086f`:

- `GraphArchiveReader.segments_with_evidence()` yields authenticated batches
  with their verified start cursor, end cursor, and sealed segment digest.
- `verify_inbox_archive_projection()` derives event and terminal-task
  tombstones from those authenticated batches in one traversal, using a
  private disk-backed SQLite proof store and 4,096-key insertion batches.
- The verifier checks both predecessor and candidate archive/retention
  commitments against actual sealed segment boundaries.
- The handoff no longer performs a separate archive pre-scan before the
  projection; it re-audits the pinned archive after proof completion.
- Existing fail-closed behavior remains for wrong inbox key, source identity,
  delivery destination, duplicate projection keys, substitutions, forks,
  unsealed boundaries, byte limits, and incomplete replica inventories.

The optimization was introduced after the initial 100k run showed that the
handoff was scanning the same authenticated archive more than once. The
post-change 100k local run reduced full handoff time from 14.94 s to 7.83 s
for the event namespace and from 13.75 s to 6.87 s for the task namespace.
These are same-host synthetic comparisons, not production SLA claims.

## 100,000-event local qualification

Host: Deathstar XPS-8920. Scratch and replica were local NVMe. Process ran
with `nice 19` and idle I/O priority. Review head:
`2382fc90803ce22dfcc636441954eb36554d086f`.

| Measurement | Event index | Terminal-task index |
| --- | ---: | ---: |
| Projected keys | 100,000 | 33,333 |
| Cold snapshot | 3.31 MB | 1.18 MB |
| Candidate replica objects | 258 | 258 |
| Replica read-back | 1.665 s | 1.578 s |
| Archive projection | 3.462 s | 2.946 s |
| Complete replica handoff | 7.831 s | 6.867 s |
| SQLite integrity | PASS | PASS |
| WAL checkpoint | PASS | PASS |
| Exact continuity | PASS | PASS |
| Restore | PASS | PASS |

Additional results:

- Staging ingest: 35.462 s.
- Archive seal: 4.745 s.
- Archive: 63 segments and 1,000 batches.
- Archive size: 29.55 MB.
- Staging SQLite: 89.65 MB.
- Peak process RSS: 48.59 MiB.
- Total benchmark runtime: 82.19 s.
- Run ID: `326552a8c561c874a67ee7ca`.
- JSON report SHA-256:
  `b0dc2363a701a2bc6d1230dc393e64af926dcb3bb0c6db5fce8ed0c419469aee`.

## 100,000-event real NAS qualification

Host: Deathstar XPS-8920. Replica target was a new, isolated directory on the
mounted CIFS share `//100.85.72.121/fileserver`:

`/nas/assistx-qualification/inbox-v3-20261203-2136`

The target directory was empty before the run. No production path was used.

| Measurement | Event index | Terminal-task index |
| --- | ---: | ---: |
| Projected keys | 100,000 | 33,333 |
| Candidate replica objects | 258 | 258 |
| Candidate replica bytes | 3,311,352 | 1,177,749 |
| NAS publication + read-back | 27.126 s | 21.875 s |
| Archive projection | 3.535 s | 3.040 s |
| Complete replica handoff | 11.129 s | 10.646 s |
| Exact continuity | PASS | PASS |
| Restore | PASS | PASS |

Additional results:

- NAS filesystem type: CIFS.
- Total run time: 133.75 s.
- Peak process RSS: 48.74 MiB.
- Archive: 63 segments and 1,000 batches.
- NAS free space at qualification: approximately 25 TB.
- Run ID: `68117fda21a4f620aa4dd0dd`.
- JSON report SHA-256:
  `dd177869b3deb52f61e4480ca0f54f421febbf40a13303099b5460c8c0014eef`.

The benchmark published four immutable replica attempts: genesis and candidate
snapshots for both namespaces. All candidate replicas were read back before
handoff acceptance.

## Independent X1-370 NAS verification and restore

X1-370 independently read the Deathstar-produced replica objects through its
own CIFS mount (`//192.168.1.202/fileserver`). It verified every object by
recomputing its SHA-256 digest and exact byte length from the receipt inventory.

| Check | Result |
| --- | ---: |
| Replica receipts | 4 |
| Object blobs checked | 518 |
| Object bytes checked | 4,530,498 |
| Hash/length mismatches | 0 |
| Event-index restored rows | 100,000 |
| Terminal-task restored rows | 33,333 |
| Partitions verified per namespace | 256 |
| Restores with matching content roots | 2/2 |

The two candidate snapshots were then restored from NAS to new local X1-370
directories using `restore_cold_replica()`. Their manifest digests, content
roots, row counts, and partition audits matched the NAS receipts.

Evidence retained on NAS:

- `cross-host-verification-x1-370.json`
  - SHA-256:
    `c350330894d0997bee783688d6074d2a4204629cdf57f38c05455fa67c9a6b25`
- `cross-host-restore-x1-370.json`
  - SHA-256:
    `afa96464efa8733629e1dcce81d9f6f7a1b805813106c7c27b2bcf9ce82b09d6`
- `benchmark-100k-local.json`
  - SHA-256:
    `b0dc2363a701a2bc6d1230dc393e64af926dcb3bb0c6db5fce8ed0c419469aee`
- `benchmark-100k-nas.json`
  - SHA-256:
    `dd177869b3deb52f61e4480ca0f54f421febbf40a13303099b5460c8c0014eef`

The report files and replica objects are under
`/nas/assistx-qualification/inbox-v3-20261203-2136`.

The cross-host restore used expected manifest and receipt digests read from
the replica receipts. This is independent-host content integrity and restore
evidence; it is not an external monotonic witness and does not prove freshness
or anti-rollback authority.

## Regression and hosted qualification

At review head `2382fc90803ce22dfcc636441954eb36554d086f`:

- Focused archive/projection/handoff tests: 17 passed.
- Expanded 12-module component regression: 180 passed in 45.93 s.
- Python compilation: PASS.
- `git diff --check`: PASS.
- Hosted CI: PASS.
- Hosted runtime image: PASS.
- Implementer handoff: PASS.
- PR #677 remains a mergeable draft.

## 1,000,000-event optimized v3 local qualification

Host: Deathstar XPS-8920. Scratch and replica were local NVMe. The run used
`nice 19` and idle I/O priority on the same review code head
`2382fc90803ce22dfcc636441954eb36554d086f`.

| Measurement | Event index | Terminal-task index |
| --- | ---: | ---: |
| Projected keys | 1,000,000 | 333,333 |
| Cold snapshot | 32.11 MB | 10.78 MB |
| Candidate replica objects | 258 | 258 |
| Replica read-back | 2.928 s | 1.988 s |
| Archive projection | 37.046 s | 29.118 s |
| Complete replica handoff | 64.223 s | 57.603 s |
| Cold compaction | 4.905 s | 3.555 s |
| SQLite integrity | PASS | PASS |
| WAL checkpoint | PASS | PASS |
| Exact continuity | PASS | PASS |
| Restore | PASS | PASS |

Additional measurements:

- Staging ingest: 387.583 s.
- Staging audit: 8.618 s.
- Archive seal: 47.785 s.
- Archive audit: 22.916 s.
- Archive reader audit: 26.944 s.
- Archive: 625 segments and 10,000 batches.
- Archive size: 296.33 MB.
- Staging SQLite: 898.62 MB.
- Peak process RSS: 64.83 MiB.
- Total benchmark runtime: 711.91 s (11 min 51.91 s).
- Available RAM after run: approximately 15 GiB.
- Swap after run: 16 GiB, unchanged from pre-run.
- Run ID: `25baddee8f60b6d2d197e5d0`.
- JSON report SHA-256:
  `d9ae454dbd940a61ed394f3002b509ef32f7fc51a6a9ece3bf5023d91a0f11a1`.

The report is retained at
`/nas/assistx-qualification/inbox-v3-20261203-2136/benchmark-1m-local.json`.
This million-event qualification uses a local replica target. The separate
100k NAS qualification remains the real-CIFS publication and cross-host
restore result; no million-event NAS throughput claim is made.

## 1,000,000-event real NAS qualification

The optimized v3 million-event workload was then repeated with the replica
target on the actual CIFS NAS:

`/nas/assistx-qualification/inbox-v3-1m-20261203-2200`

Host: Deathstar XPS-8920. Local scratch remained on `/tmp`; only the replica
target used the NAS. The directory was new and empty before the run.

| Measurement | Event index | Terminal-task index |
| --- | ---: | ---: |
| Projected keys | 1,000,000 | 333,333 |
| Cold snapshot | 32.11 MB | 10.78 MB |
| Candidate replica objects | 258 | 258 |
| Candidate replica bytes | 32,112,121 | 10,778,518 |
| NAS publication + read-back | 19.395 s | 14.811 s |
| Archive projection | 38.686 s | 29.585 s |
| Complete replica handoff | 72.974 s | 61.029 s |
| Exact continuity | PASS | PASS |
| Restore | PASS | PASS |
| SQLite integrity | PASS | PASS |
| WAL checkpoint | PASS | PASS |

Additional measurements:

- Staging ingest: 383.496 s.
- Staging audit: 9.265 s.
- Archive seal: 48.811 s.
- Archive audit: 25.369 s.
- Archive reader audit: 28.074 s.
- Archive: 625 segments and 10,000 batches.
- Archive size: 296.33 MB.
- Staging SQLite: 898.40 MB.
- Peak process RSS: 60.79 MiB.
- NAS free space after run: approximately 25 TB.
- Swap after run: 16 GiB, unchanged from pre-run.
- Run ID: `834dfb01819cfdb0339b74d4`.
- JSON report SHA-256:
  `80841d3df6697d9ca103558391326b91a6d12a983b6771bde0bf5fa840d9b9a7`.

## Independent X1-370 verification and restore of the 1M NAS replicas

X1-370 independently read the Deathstar-produced receipts and objects over its
own CIFS mount (`//192.168.1.202/fileserver`). The verifier matched all four
receipt digests to the benchmark run record, then recomputed every object hash
and byte length.

| Check | Result |
| --- | ---: |
| Replica receipts | 4 |
| Object blobs checked | 518 |
| Object bytes checked | 42,932,036 |
| Hash/length mismatches | 0 |
| Event-index restored rows | 1,000,000 |
| Terminal-task restored rows | 333,333 |
| Partitions verified per namespace | 256 |
| Restores with matching manifest/content roots | 2/2 |

The two candidate snapshots were restored from NAS to new local X1-370
directories. Their manifest digests, content roots, row counts, and full
partition audits matched the run record and receipt inventory.

Evidence retained in
`/nas/assistx-qualification/inbox-v3-1m-20261203-2200`:

- `benchmark-1m-nas.json`
  - SHA-256:
    `80841d3df6697d9ca103558391326b91a6d12a983b6771bde0bf5fa840d9b9a7`
- `cross-host-verification-x1-370.json`
  - SHA-256:
    `ba1d2356e23ff839426ba2ddf8a184ebb811ebcb68559350944aa9008ccc49db`
- `cross-host-restore-x1-370.json`
  - SHA-256:
    `91908b5e0fadb19be55b672bf79379bbb8b2634ae91e751ed0d810566e2e3d9a`

This is the million-event NAS plus independent second-host verification and
restore qualification. The report still marks external witness anchoring,
freshness anchoring, source-owner completeness, independent administrative
custody, and physical power-loss qualification false.

## Remaining qualification boundaries

The current reports explicitly leave these false:

- `external_witness_anchored`
- `freshness_anchored`
- `source_owner_completeness_proven`
- `independent_admin_custody`
- `physical_power_loss_qualified`
- `production_retention_authorized`
- `production_deletion_performed`

The 100k and 1M CIFS results demonstrate real NAS publication, read-back,
and independent second-host restore. They do not establish abrupt NAS
disconnect recovery, NAS server restart recovery, physical power-loss
durability, independent witness custody, anti-rollback freshness, or
completeness of a real production source archive.

The optimized v3 million-event local run is now complete and passed both
namespaces, exact archive projection, continuity, replica read-back, restore,
SQLite integrity, and WAL checkpoint checks. The NAS qualification remains at
100k events with independent X1-370 verification and restore. The remaining
gaps above still block production retention and deletion.
