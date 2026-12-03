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



## Restartable qualification and million-event restore hardening

The next benchmark slice is implemented in the isolated PR-head worktree. It
does not change production retention authorization.

### Local key custody

- The synthetic benchmark now creates an encrypted key-custody manifest at
  `.benchmark-key-custody.json` under the local benchmark root.
- Four independent 256-bit keys and the deterministic fixture seed are wrapped
  with AES-256-GCM using a PBKDF2-HMAC-SHA256 passphrase key (600,000 rounds).
- The passphrase is prompted interactively; it is not accepted as a command-line
  argument or persisted in the environment.
- The manifest is accepted only on an allow-listed persistent local filesystem
  backed by a `/dev/*` device. The root directory is owner-only (0700), the
  manifest is owner-only (0600), and reads reject symlinks, hard links, wrong
  ownership, unsafe modes and oversized content.
- Manifest updates use fresh GCM nonces, atomic publication, file fsync and
  directory fsync. An owner-only exclusive run lease prevents concurrent
  benchmark processes from sharing or mutating the same custody state; the
  lease is released on clean close or process exit.
- The manifest is local-only; the NAS receives encrypted archive segments and
  receipts, never the key manifest or plaintext keys.
- Resume rejects changed root/replica paths, changed workload dimensions,
  wrong passphrases, invalid checkpoints and out-of-range cursors.

### Restart recovery

The benchmark now accepts `--resume` with the same output root, replica path,
cycle count and tasks-per-cycle values. It recovers pending inbox delivery,
unsealed archive suffixes and orphan archive segments before generating more
deterministic synthetic work. The paired-retention coordinator reconciles a
one-database lead without replaying already-committed work. Existing encrypted
replica segments are read back and reused only when their authenticated bytes
match exactly.

The encrypted replica importer is also restartable: segment files are
published atomically, catalog changes are transactional, and an interrupted
import can verify/reuse already-published segment files. The finalization phase
is checkpointed before source databases are renamed offline. A later
`--resume` can continue encrypted import and the already restart-capable graph
restore without reopening the original source databases.

The CLI also supports `--wait-for-guard`: it requires 300 seconds of continuous
PASS by default (5-second polling), then starts the run. If the pressure or CIFS
guard changes to HOLD, the run persists its safe checkpoint, waits for the stable
window again, and resumes in-process with the passphrase retained only in memory.
Only the explicit guard-rejection exception is retried; database, integrity and
authorization failures still stop immediately.

A second retention audit now explicitly checks the staging graph layer as well
as the inbox layer. Both must agree at the final archive cursor and have zero
hot retained events before finalization begins.

### Restore capacity correction

The restore staging sink and `restore_archive` now accept a bounded maximum of
1,080,000 events. This aligns the restore limit with the benchmark's maximum
configuration (1,200 cycles × 300 tasks × 3 transitions), including the
1,000,800-transition target. It is a million-event qualification ceiling, not
a billion-event capacity claim.
### Restart and restore tests

The focused local regression selection now covers:

- passphrase-wrapped key manifest round-trip, wrong-passphrase rejection,
  local-filesystem rejection, scope binding and file permissions;
- separate-run restart simulation when inbox retention committed but staging
  retention did not, including byte-identical reuse of the existing encrypted segment;
- subprocess hard-exit with `os._exit` immediately after a durable cycle checkpoint,
  followed by a fresh process reopening the custody manifest and resuming without
  rewriting the existing encrypted segment;
- guard stability/retry tests, including a real small benchmark that hits HOLD
  after a durable cycle checkpoint and resumes automatically after PASS returns;
- an opt-in integration test using operator-supplied local and disposable replica
  directories on the live `/nas` CIFS mount; it tests replica-path unavailability
  and resume without unmounting or disrupting the shared NAS;
- interruption after encrypted segment publication but before SQLite catalog
  commit, followed by idempotent import recovery;
- interruption during source-independent restore after the source databases
  have been moved offline, followed by resume through import and restore;
- acceptance of a configured 1,000,800-event restore capacity and rejection
  above the 1,080,000-event hard limit (the fixture itself remains small).

The subprocess `os._exit` and SIGKILL tests both exercise process death followed
by fresh-process resume from a durable checkpoint. The optional CIFS test
checks replica-path unavailability on the live mount but does not disconnect
or unmount it. Power-loss and an actual SMB network-disconnect qualification
remain mandatory before the million-transition run.

All 271 tests across the 44 `test_heavy_*.py` files pass locally (1 skipped),
including custody, SIGKILL/process-death recovery, guard retry, paired retention,
encrypted import and restore. Python compilation, targeted Ruff checks, local
secret detection and `git diff --check` pass. The run emitted one unrelated
Starlette/httpx deprecation warning. Full local repository collection still
reports six API-module errors because `langgraph` is absent from the host Python
environment. The immediately preceding hosted revision (`52c7aa3`) completed
successfully: 2,422 passed, 19 skipped, 60 deselected and 10 warnings in the
full non-integration suite. Push and PR CI, recovery canary, implementer handoff
and runtime-image build/smoke all passed. The guard-stability/retry follow-up below
has passed the full local heavy suite and live-CIFS smoke, but needs a fresh
hosted run before review.

The X1-370 system Python still reports `cryptography 41.0.7`; repository
requirements specify `cryptography>=43.0.0,<46`. Hosted CI installed
`cryptography 45.0.7`, so the declared dependency range is now verified in the
full hosted suite. The local environment discrepancy remains.

### Million-transition execution gate

The earlier 1,000,800-transition attempt remains incomplete and its ephemeral
keys are unrecoverable. It is not a trusted resume point. A new run must use a
fresh local root and fresh NAS replica destination, prompt for a new custody
passphrase, and require both the X1 pressure guard and the exact NAS CIFS mount.
After an interruption, rerun with the same paths and workload plus `--resume`.

Example command shape (paths must be new and preflighted):

```bash
python3 scripts/benchmark-heavy-encrypted-retention.py \
  --output-root /home/scott/.cache/heavy-encrypted-scale-1m-resumable \
  --replica /nas/backups/assistx-heavy-encrypted-scale-1m-resumable \
  --cycles 1112 --tasks-per-cycle 300 \
  --require-x1-pressure-pass --require-nas-cifs \
  --wait-for-guard --guard-stable-seconds 300 --guard-poll-seconds 15
```

Resume the same fixture with the identical arguments and add `--resume`.
Do not reuse the old incomplete replica. Do not enable production retention.
The custody ancestor-permission gate rejects the earlier
`/home/scott/r9700-evaluation` path because it is group-writable (0775). Use a
private directory under `/home/scott/.cache` (0700, local root ext4) instead.
The NAS has 25 TB free. The separate 4 TB SSD is 95% used with approximately
207 GB free, only 7 GB above the pressure guard's 200 GB floor. The guard passed
at individual checks, but the million-transition run remains HOLD until the
pressure guard and I/O reserve remain healthy for the full 300-second stability
window. `--wait-for-guard` now preserves the in-memory passphrase and retries
from the durable checkpoint after a guard HOLD; after a process restart, rerun
with the same passphrase and add `--resume`.



### Live CIFS interruption smoke — 2026-12-03

The opt-in integration test was run separately with a fresh owner-only local
root and a unique disposable directory on the live `/nas` CIFS mount. The
pressure guard returned PASS. The test used a subprocess hard exit after the
first durable cycle checkpoint, reopened custody in a fresh process, made the
replica directory temporarily unavailable by renaming that test directory,
verified resume failed closed without changing the custody manifest, restored
the directory path, and resumed successfully. The shared `/nas` mount was
never unmounted or disrupted.

| Result | Verified |
|---|---:|
| Synthetic tasks | 68 |
| Transitions | 204 |
| Archive segments | 2 |
| Restored graph edges | 272 |
| Restored batches | 4 |
| Encrypted NAS replica | 84,204 bytes |
| Resume count | 1 |
| Source databases offline during restore | Yes |
| Key manifest on NAS | No |
| Production retention | Disabled |

The local report and custody manifest remain under
`/home/scott/heavy-benchmark-cifs-test-root/`; the encrypted replica remains
under `/nas/benchmarks/94a1013796b0dbb8/replica` for inspection. The NAS
directory contains only the two encrypted segment files; the key manifest,
source databases, imported archive and restored graph are local.

This is a successful small-volume live-CIFS path-interruption smoke. It does
not simulate an SMB network disconnect, mount loss, power failure or
million-event throughput.

### SIGKILL recovery follow-up — 2026-12-03

A separate test now sends `SIGKILL` to the benchmark subprocess immediately
after its first durable cycle checkpoint. The parent verifies the kernel
releases the custody lease, SQLite recovers the committed inbox/staging state
at cursor 102, and a fresh process resumes to 204 transitions. The original
encrypted replica segment remains byte-identical. This closes the process-kill
recovery gate for the small fixture; power-loss and a true SMB disconnect remain
unqualified.
