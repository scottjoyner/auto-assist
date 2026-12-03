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

- inbox retired event IDs and task-state keys use separate keys derived from
  the inbox owner/source binding; terminal task states move to an exact keyed
  task tombstone when their final event is archived;
- staging task, transition and artifact node IDs, plus graph-edge endpoints,
  use binding-scoped HMAC-SHA256 BLOB keys derived from the graph transport key;
- staging retired transition and artifact node IDs reuse the same fixed-width
  node key, and terminal task nodes move to a separate exact keyed tombstone;
- retired staging batch MACs and payload digests are stored as 32-byte BLOBs
  rather than 64-character hexadecimal strings;
- the existing archive remains the authoritative source for identity audits;
- explicit inbox and staging retention audits now check archived event,
  artifact, batch-receipt, terminal-task and tombstone identity, plus the hot
  suffix;
- legacy TEXT task, node, edge, tombstone and batch-index tables are migrated
  transactionally, streaming rows rather than materializing the old index in
  RAM; malformed identities, unexpected schemas and digest collisions fail
  closed;
- legacy migrations require a disk-headroom preflight of at least the larger
  of 16 MiB or twice the current SQLite file size, and abort before copying if
  that headroom is unavailable;
- archive restore now rebuilds the BLOB-keyed staging graph and verifies its
  relationships against the authenticated archive.

This halves the raw identifier width before SQLite index overhead and avoids
retaining readable event/node identifiers in the tombstone tables. Transition
payloads and archived evidence still contain the source identifiers needed for
exact restoration; only primary/foreign-key index columns are pseudonymized.
The HMAC keys are derived with distinct domain labels and the database
binding, and are never written to the DB. Their root keys must remain available
across restart/restore; key rotation requires an explicit migration.
Cryptographic collision resistance is relied upon, and any detected collision
is rejected rather than silently accepted.

The existing 27,000-transition benchmark predates these index changes, so no
large-run storage reduction percentage is claimed yet. A small end-to-end
benchmark fixture now records exact replay-index and graph-index key payload
bytes; it asserts 32 bytes per event/task/node/tombstone key and 64 bytes per
edge or retired batch receipt. The complete heavy-graph, archive, retention
and replica regression selection passes (100 tests), along with Ruff import
ordering, syntax/undefined-name checks, compileall and `git diff --check`.
Hosted CI is the next gate. Terminal task-state rows and graph task nodes now
leave the hot tables after archive-verified retention. The exact 32-byte task
tombstone sets still grow with completed-task count, so cold-tier partitioning
and an exact online lookup policy remain necessary for billion-task scale.

## 90,000-transition encrypted NAS qualification — PASS

A fresh 100-cycle run completed after the fleet pressure guard returned PASS.
This is separate from, and does not reuse, the earlier incomplete 38-segment
fixture. The 90,000-transition run used 30,000 synthetic tasks, 100 archive
segments and the actual mounted NAS CIFS replica destination.

| Measurement | Result |
| --- | ---: |
| End-to-end throughput | 1,517 transitions/s |
| End-to-end benchmark time | 59.32 s |
| Encrypted replication | 7.67 s |
| Paired retention | 19.64 s |
| Independent restore | 20.64 s |
| Peak process RSS | 103.6 MiB |
| Plaintext archive segments | 27.24 MB |
| Encrypted NAS replica | 36.35 MB |
| Archive segments | 100 |

All 30,000 tasks reached terminal state and were removed from the live inbox
and staging task-state tables. The exact replay indexes retained 90,000 inbox
event keys, 30,000 inbox task tombstones, 120,000 staging transition/artifact
keys, 30,000 staging task tombstones, and 1,000 retired batch receipts. The
live inbox task index, staging node table and staging edge table were empty
at the final retained checkpoint.

Source-independent restore ran after the source inbox and staging databases
were renamed offline. It reconstructed exactly 30,000 task nodes, 90,000
transition nodes, 30,000 artifact nodes, 120,000 edges and 1,000 batches.
The encrypted replica was fully read back and verified; encryption, archive
and transport keys remained off the NAS. Production retention authorization
was false throughout.

Evidence report:
`reports/heavy-encrypted-retention-90k-20261202.json`

SHA-256: `1dab684036d08cc46f3062fcd9bfc1ed9aeadacefd0424b43f86eecf4fdc4c8f`

Evidence locations on the X1-370 and NAS:
- `/home/scott/r9700-evaluation/heavy-encrypted-scale-90k-compact-20261202-2130/report.json`
- `/nas/backups/assistx-heavy-encrypted-scale-90k-compact-20261202-2130/`

This qualifies 90,000 synthetic transitions, not million- or billion-event
capacity. The benchmark harness now permits bounded 1-million-transition
qualification (up to 1,112 cycles of 300 tasks); the next gate is that run with
the same host/NAS guard, then crash/restart and NAS interruption testing. The earlier
incomplete 90,000-transition attempt remains preserved separately and is not
treated as a restore point.

## 1,000,800-transition attempt — INCOMPLETE / HOLD

The bounded 1,112-cycle run reached 512 local archive segments and 511
encrypted NAS replica segments before the fleet pressure guard returned HOLD.
Both source SQLite databases passed `PRAGMA integrity_check`, but the run had
not produced its final replica receipt, source-independent restore or report.
The checkpoints were:

- inbox and staging event cursors: 460,800;
- archive cursor: 460,800 across 512 segments;
- paired retention cursor: 459,900;
- unretained hot suffix: 900 events;
- encrypted NAS replica: 511 segments;
- terminal tasks tombstoned: 153,300 in each layer, with 300 current task
  states still hot.

The process wrapper did not capture the guard's transient subreason; the guard
returned PASS after the process stopped. This attempt is not qualified. Its
keys were ephemeral and were lost with the process, so the partial replica
cannot be trusted, imported, restored or resumed. The partial local and NAS
fixtures are preserved for forensic inspection only. No production graph or
production retention was involved.

Evidence summary:
`reports/heavy-encrypted-retention-1m-incomplete-20261202.json`

Next engineering gate: add a local-only, permission-checked synthetic key
custody manifest and a crash-resumable benchmark protocol. Do not repeat the
million-transition run until that restart boundary is tested and the fleet
pressure guard has adequate sustained I/O headroom.
