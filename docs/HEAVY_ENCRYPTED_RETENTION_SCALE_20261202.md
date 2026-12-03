# Heavy encrypted-retention scale qualification — 2026-12-02

## Scope and safety

Both runs used synthetic task, transition, and artifact identifiers only. The
replica destination was the mounted CIFS NAS. No production graph, queue, or
retention target was opened. All encryption, archive-authentication, and
transport keys remained on the X1-370. The benchmark deliberately ran a
source-independent restore after renaming the source archive, inbox, and
staging database. `production_retention_authorized` remained false.

The first run measured full-history replica re-verification on every cycle.
The second run used per-segment AES-GCM readback receipts and bounded
single-segment retention. Both used 30 cycles × 300 tasks = 9,000 tasks and
27,000 transitions across 30 archive segments.

## Results

| Measurement | Full-history verification | Incremental segment receipts |
| --- | ---: | ---: |
| End-to-end cycle time | 68.05 s | 19.04 s |
| End-to-end throughput | 397 transitions/s | 1,418 transitions/s |
| Encrypted replication time | 24.75 s | 2.50 s |
| Paired retention time (excluding copy) | 30.96 s | 12.61 s |
| Source-independent restore | 5.27 s | 5.57 s |
| Peak process RSS | 100.3 MiB | 99.6 MiB |
| Plaintext archive segments | 30 | 30 |
| Encrypted NAS replica | 10.90 MB | 10.90 MB |

Incremental segment receipts improved cycle throughput by approximately
3.57× and reduced replication time by approximately 9.9×. Replication and
retention no longer re-read the entire historical prefix for every newly
sealed segment. A complete archive audit and complete replica readback still
run once at the end of the qualification.

## Safety properties exercised

- AES-256-GCM ciphertext is authenticated against source binding, archive
  binding, replica ID, and exact segment start position.
- Segment receipts bind destination path, previous digest, segment digest,
  exact cursor range, and measured encrypted/plaintext byte counts.
- The next segment is independently read back before either local retention
  transaction; readback is repeated immediately before each SQLite commit.
- Inbox and graph-staging retention advance over the same single segment.
- A one-database commit interruption remains recoverable by the paired
  coordinator; the lagging layer can resume after evidence is re-established.
- A full replica audit rejects missing, unexpected, or corrupted segment files.
- Source-independent import and restore reconstruct the expected graph counts.

## Remaining scale constraint

Hot payload reclamation does not yet bound every historical index. In the
27,000-transition run, the exact replay indexes retained:

- 27,000 inbox retired-event identifiers;
- 36,000 staging retired-node identifiers;
- 300 retired batch receipts.

The post-retention SQLite files were approximately 4.15 MB (inbox) and
6.61 MB (staging). These indexes are exact and safe, but still grow linearly
with history. The next storage slice is a compact, keyed exact replay index
with cold-tier partitioning and bounded hot lookup—not a Bloom filter used as
an authoritative duplicate decision. Task-state rows also remain and need a
separate lifecycle policy.

## Qualification boundary

This is a 27,000-transition synthetic qualification, not evidence of
100-million or billion-event capacity. Next gates are 90,000-transition and
then 1-million-transition runs, replay-index growth measurement, restart and
power-loss tests, independent NAS failure-domain proof, and key-custody
recovery. Production deletion remains disabled until those gates pass.

The local benchmark runtime reported `cryptography 41.0.7`; the repository
runtime requirement is `cryptography>=43.0.0,<46`. Hosted CI on the preceding
published PR revision passed, but the updated segment-receipt revision must
pass hosted CI before release qualification.

## Evidence paths

- Baseline report: `/home/scott/r9700-evaluation/heavy-encrypted-scale-20261202-2035/report.json`
- Incremental report: `/home/scott/r9700-evaluation/heavy-encrypted-scale-incremental-20261202-2045/report.json`
- Incremental encrypted synthetic replica:
  `/nas/backups/assistx-heavy-encrypted-scale-incremental-20261202-2045/`

## 90,000-transition qualification attempt — HOLD

A 100-cycle / 30,000-task run was started after the 27,000-transition pass.
The fleet memory-pressure guard stopped it after 38 complete segments; this is
an incomplete fixture, not a successful 90,000-transition qualification.

The captured checkpoints show:

- 38 sealed archive segments and 34,200 archived transitions;
- 38 encrypted NAS segment files (13,812,974 bytes);
- inbox and staging checkpoints at 35,100 transitions;
- 34,200 transitions reclaimed from both layers, leaving a 900-transition
  hot suffix that had not yet been archived;
- no final report or source-independent restore was produced.

The contemporaneous host snapshot showed Neo4j at approximately 21.2 GiB RSS,
Ornith 35B at 10.9 GiB RSS, and Bonsai 27B at 9.1 GiB RSS. The guard reported
`MEMORY_PRESSURE`; no processes were killed or restarted. The partial fixture
is retained as incomplete synthetic evidence and must not be treated as a
complete replica or restore point.


## Keyed replay-index compaction — implementation slice

The next storage slice replaces plaintext 64-character retired identifiers
with domain-separated HMAC-SHA256 BLOB keys (32 bytes):

- inbox retired event IDs use a key derived from the inbox owner/source key;
- staging retired transition and artifact node IDs use a key derived from the
  graph transport key;
- retired staging batch MACs and payload digests are stored as 32-byte BLOBs
  rather than 64-character hexadecimal strings;
- the existing archive remains the authoritative source for identity audits;
- an explicit staging-retention audit now checks archived event, artifact,
  batch-receipt and tombstone identity, plus the hot suffix;
- legacy TEXT tombstone tables are migrated transactionally and fail closed
  on malformed identities, unexpected schemas or digest collisions.

This halves the raw identifier width before SQLite index overhead and avoids
retaining readable event/node identifiers in the tombstone tables. The HMAC
keys are derived with distinct domain labels and the database binding, and are
never written to the DB. Their root keys must remain available across
restart/restore; key rotation requires an explicit migration. Cryptographic collision resistance is relied
upon, and any detected collision is rejected rather than silently accepted.

The existing 27,000-transition benchmark predates this change, so no storage
reduction percentage is claimed yet. A small end-to-end benchmark fixture now
records exact replay-index key payload bytes; the fixture asserts 32 bytes per
retired ID and 64 bytes per retired batch receipt. The complete heavy-graph,
archive, retention and replica regression selection passes (96 tests), along
with Ruff import ordering, syntax/undefined-name checks, compileall and
`git diff --check`. Hosted CI is the next gate. Task-state keys and live
staging-node identifiers remain un-compacted and are the next storage target
after this tombstone migration is qualified.
