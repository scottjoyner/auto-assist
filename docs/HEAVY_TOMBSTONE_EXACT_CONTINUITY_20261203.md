# Exact tombstone continuity — 2026-12-03

## Defect closed by this prototype

A monotonically increasing count plus a changed SHA-256 root does not prove
that the new set contains all prior tombstones. A replacement concealed by
net growth could otherwise satisfy the client-side successor rules.

The isolated verifier accepts a pinned-key signed predecessor receipt,
a candidate successor payload, and independently obtained partition readers.
It validates and freezes the exact canonical candidate before scanning.
For each of 256 partitions it:

1. Checks both streams for 32-byte keys, correct partition and strict order.
2. Recomputes both committed counts and domain-separated SHA-256 roots.
3. Uses a streaming merge comparison to require every old key in the new set.
4. Requires both streams to reach their verified end on success.

The result carries the exact canonical proposal bytes, its SHA-256 digest,
the signed predecessor receipt digest, and old/new/added cardinalities.
Reader errors and mismatches are fail-closed. There is no retry or signing.

Complexity: O(old + new) key reads and constant additional key working memory,
excluding reader buffering and fixed 256-partition metadata. This is not a
Merkle inclusion-proof system or a measured billion-key SLA.

## Combined replica-to-witness client gate

The review branch now provides
`verify_and_build_replica_successor()` to join exact set continuity with the
read-back-verified replica handoff:

1. Verify the pinned-key predecessor receipt.
2. Freeze the exact candidate payload bytes before calling partition readers.
3. Stream and compare all 256 predecessor and candidate partitions.
4. Require the supplied exact cold audit to match the verified replica's
   manifest digest, generation, and content root.
5. Rebuild the successor payload from that cold audit and replica result.
6. Require the rebuilt canonical payload bytes to equal the exact candidate
   bytes that passed the continuity scan.

The function returns the exact canonical bytes and digest that passed both
checks; callers should hand off those bytes rather than reconstructing a
mutable payload later.

Two integration cases use actual cold snapshot streams and a real disposable
replica: the valid append-only successor passes, while a count-increasing
candidate that substitutes two new keys for a predecessor key is rejected.
The latter models a compromised/corrupt proposed audit; the underlying cold
snapshot remains unchanged.

This remains a client-side guard. The independently administered witness must
repeat the stream comparison using witness-owned readers and independently
validate source-owner archive completeness and replica custody before its
durable CAS and signature. The client helper cannot establish independent
administration or prove that all source events entered the original index.

### Custodied archive binding

A second entry point,
`verify_and_build_replica_successor_from_custodied_archive()`, now accepts
only a `GraphArchiveReader` created from the separately pinned archive-custody
path. It audits the complete trusted archive prefix before and after the
partition/replica handoff and derives the candidate archive cursor and head
from that audit rather than accepting free-standing cursor/head strings.

The integration test creates a real graph archive, separate custody directory,
distinct transport/archive keys, and a pinned anchor digest; it then binds that
audited archive head to a real cold snapshot and replica. The archive is
re-audited after the handoff to detect a changed trusted prefix.

This proves the client payload is tied to a locally verified, separately
anchored archive reader. It does not prove the anchor was provisioned by an
independent administrator, that the archive contains every required source
event, or that the remote witness independently checked it. Those remain
source-owner and witness-service responsibilities.

## 1.01M-key streaming handoff measurement

Deathstar exercised the combined exact-continuity and verified-replica path
with a 1,000,000-key predecessor and a 1,010,000-key candidate (10,000 new
keys). All 256 predecessor and candidate partition streams were consumed and
verified.

- Exact continuity + replica handoff: 1.007 seconds.
- Peak process RSS: 35.2 MiB.
- Candidate cold compaction: 4.534 seconds.
- NAS replication/read-back of both retained generations: 71.222 seconds.
- OptiPlex independently verified all 514 replica objects and restored
  1,010,000 rows with an exact content-root match.

The report and cross-host restore evidence are recorded in
`HEAVY_COLD_TOMBSTONE_REPLICA_20261203.md`. This is a synthetic 1.01M-key
qualification, not a billion-key SLA. The benchmark receipt is not externally
witnessed (`freshness_anchored=false`).

## Integration boundary

This is a pure evidence verifier for a future independently administered
witness. It does not implement the external witness or publish receipts.
The witness must fetch stable evidence itself, validate actual archive,
replica and cold manifest identity (including manifest predecessor linkage),
then enforce atomic durable CAS on the exact validated proposal and current
receipt digest. The returned object is not a signature or authorization.
A client-side call does not prove independence. The key-set verifier does
not prove that all required source events were represented in the initial
set; source-owner completeness is a separate obligation.

No production database, retention gate, live hot index or NAS data is changed.
No deletion, reclamation or garbage collection is introduced.

## Evidence

Focused actual checkout on x1-370, commit
8e283670cbb89bb2b758c07a8bfe1074ad211b8f:
48 tests passed in 6.61 seconds (witness and cold-store test files).
The source checkout was isolated under /tmp; no production test target.

The added cases cover hidden substitution during growth, both stream roots,
invalid ordering, duplicate/wrong-partition/short keys, reader failure in
the last partition, immutable proposal bytes, and real cold segment streams.
Hosted qualification of the new review candidate is separate.



## Checkpoint v3: sealed retention boundaries and archive projection

Checkpoint v3 commits both the archived high-water cursor/head and the
retired-prefix cursor/head. Retirement must not move backwards, exceed the
archived prefix, or change its head without advancing its cursor. v2
receipts are not silently upgraded; a separately reviewed migration is needed
if any previously enrolled checkpoint exists. Synthetic fixture builders must
supply explicit boundaries.

The custodied-archive handoff now streams the authenticated archive to verify
both predecessor and candidate archive/retention commitments against actual
sealed segment boundaries, before and after the continuity/replica check.
A cursor inside a segment, or a conflicting digest for a sealed boundary,
fails closed.

The new standalone `verify_staging_archive_projection()` independently
derives the exact staging transition/artifact tombstones from authenticated
archived events through the proposed retention boundary. It checks the graph
transport binding, re-derives domain-separated HMAC keys using the existing
staging format, sorts them in a disposable SQLite database with bounded
cache and an explicit key-count limit, and recomputes all 256 partition
roots and counts. Substituted keys, duplicates, incorrect boundaries, and
capacity violations are rejected. The scratch directory is removed on exit.
This verifier is staging-only; inbox keys require a separately authorized
source identity and distinct key derivation.

The projection helper is not yet mandatory in the generic client handoff or
an external witness CAS implementation. It does not establish independent
administrator custody, prove upstream source completeness, or grant deletion
authority. The earlier 1.01M-key benchmark qualified the v2 streaming
continuity/replica path, not this new disk-backed archive projection.

Focused X1-370 validation at code/test commit
`930d3ffed5e1d7cbd7bcf051e0aaa6120b0e13ad`: 56 passed in 12.82 seconds;
Python compilation and diff whitespace checks passed. No production
retention or live data was modified.


## Restored staging replica handoff

The stricter `verify_staging_replica_handoff()` entry point joins the archive
projection, signed predecessor, and actual replica objects. It does not
accept a caller-supplied replica verification object, audit, or partition
reader. It pins the exact candidate receipt digest before restoring into
private disposable scratch; checks the restored manifest identity and direct
predecessor against the signed checkpoint; rebuilds the candidate from the
restored audit; streams both exact sets; and independently derives the
candidate staging-node keys from authenticated archive events. All evidence
must refer to the same canonical candidate bytes. Both archive and retirement
boundaries are checked again after the proof. The scratch directory is
removed after success or failure.

This path requires an already enrolled cold predecessor and supports only
`staging_retired_node`. The caller supplies a custodian-controlled archive
reader, replica location, scratch directory, maximum projected keys and
maximum replica payload bytes. These are workload bounds, not filesystem
quotas. Candidate digest pins do not establish external freshness. The
function verifies the candidate projection, and relies on trusted predecessor
enrollment for historical source completeness. No signing, publication,
retention grant, production deletion, or independent custody is implemented.

Focused X1-370 validation at `de254e6ec34224508e3dbc45111416b8b1d59cd1`:
61 tests passed in 16.74 seconds. Five new cases cover a valid real archive and
replica, a coherent but substituted key set, a forked cold predecessor, a
replica byte limit, and a mismatched receipt commitment. Compilation and
diff whitespace checks passed. This is synthetic qualification only; the
earlier million-key continuity result does not qualify the new projection
and restore gate at scale.


## Inbox event and terminal-task archive projection

The inbox replay indexes have a different source identity from the downstream
graph archive transport. The inbox key is not the delivery/archive key. The
new `verify_inbox_archive_projection()` therefore requires the separately
custodied inbox key, source ID, owner, binding, and delivery destination.
It recomputes the original inbox binding from source ID/owner/key, then
recomputes the GraphDelivery binding from the archive reader's transport key
and destination. A key or destination substitution fails before projection.

Two namespaces are supported independently:

- `inbox_retired_event`: one domain-separated HMAC key for every archived
  event ID through the sealed retirement boundary.
- `inbox_retired_task`: one separately domain-separated HMAC key for every
  terminal task reference through that same boundary.

Both are sorted in a private, disk-backed SQLite proof store with a bounded
cache and explicit maximum key count. All 256 committed partition roots,
counts, the archive high-water mark, and the exact sealed retention boundary
are recomputed. Duplicate terminal-task identities, substituted keys, a
wrong inbox key, wrong delivery destination, invalid boundary, and capacity
overflow fail closed.

## Inbox replica handoff

`verify_inbox_replica_handoff()` joins the inbox projection to the actual cold
replica and signed predecessor. It checks the replica receipt digest and byte
limit, restores every object into disposable local storage, validates the
candidate manifest and direct predecessor chain, rebuilds the successor from
the restored cold audit, streams exact predecessor/candidate continuity, and
compares the archive-derived projection to the exact canonical candidate.
Source identity and archive projection are checked before replica restoration;
archive boundaries are rechecked after the proof. Temporary proof and restore
directories are removed on exit.

This is a synthetic client-side qualification of both inbox namespaces. It
does not provide independently administered inbox-key custody, upstream
source completeness, key-epoch provisioning/rotation, external witness CAS,
signing, retention authority, or production deletion. The 1.01M-key v2
benchmark does not establish v3 inbox projection or handoff performance.

Focused X1-370 validation at `b5a0647aca1e9e1401d82934cf0be6119d6be1b2`:
16 inbox projection/handoff cases passed in 8.04 seconds. These include
substituted source ID and owner in addition to wrong key and destination.
The broader related component suite passed 169 tests in 42.73 seconds,
covering witness, cold storage/replica, graph archive, delivery, inbox,
restore, retention, partition migration, staging retention, and archive
custody. Python compilation and `git diff --check` passed. No production
records, schemas, or retention settings were modified.


## Protected inbox source-key custody

The raw inbox key no longer needs to be passed through the top-level handoff
caller. `open_custodied_inbox_identity()` reads a separate, owner-protected
directory containing exactly 32 bytes in `inbox.key` and a canonical
`inbox.identity.json` record with source ID, normalized owner, binding and
key epoch. It derives the binding from the key/source/owner, compares both
binding and key epoch to the signed predecessor, verifies the key differs
from the downstream archive transport key, and calls a separate source
authorization callback. Key rotation remains a separate migration; this
loader only pins the currently enrolled epoch.
Duplicate JSON fields, noncanonical identity documents, symlinks, permissive
modes, wrong source/owner/key, wrong expected binding, and denied authorization
are rejected. The returned identity suppresses the key from its repr.

`verify_inbox_replica_handoff_from_custody()` now provides the complete
entry point: it verifies the signed predecessor, loads the inbox identity
from protected custody, and invokes the same actual-replica restore, exact
continuity and archive-projection checks. Callers supply neither raw key bytes
nor source/owner strings. This is filesystem custody under the current OS UID;
it is not a second-administrator boundary and does not establish an external
witness.

Focused component qualification on X1-370 at
`aa256bb4e7abb61662b1e233c91daf7fab6f8814`: **179 tests passed in 41.96
seconds** across 12 related modules. This includes ten custody-loader cases
(valid load plus permissions, symlink, wrong binding, wrong key epoch, key
reuse, denied authorization, duplicate JSON, wrong source ID and
non-normalized owner). Python compilation and `git diff --check` passed. No production keys, source
records, schemas or retention settings were modified.


## Latest inbox-v3 scale and real-NAS qualification

The inbox-specific v3 path now has its own bounded benchmark and evidence
record in `HEAVY_INBOX_V3_QUALIFICATION_20261203.md`.

At review code head `2382fc90803ce22dfcc636441954eb36554d086f`:

- The expanded 12-module component suite passed **180 tests in 45.93 s**.
- A 1,000,000-event local run projected 1,000,000 event tombstones and
  333,333 terminal-task tombstones. Both archive projections, exact
  continuity checks, local replica read-backs, restores, SQLite integrity
  checks, and WAL checkpoints passed. Peak RSS was 64.83 MiB.
- A 100,000-event CIFS run published both namespaces to the actual NAS,
  read back all candidate replica objects, and completed both handoffs.
- The optimized 1,000,000-event CIFS run also passed for both namespaces:
  1,000,000 event tombstones and 333,333 terminal-task tombstones, with NAS
  read-back, archive projection, exact continuity, and restore all passing.
- X1-370 independently hashed all 518 object blobs from the 1M NAS run
  (42,932,036 bytes) and restored both candidate snapshots from its own CIFS
  mount. The restored counts were 1,000,000 and 333,333 across all 256
  partitions, with matching manifest and content roots.

The million-event NAS result now includes independent second-host verification
and restore, not just a Deathstar-side round trip. Neither run supplies an
external monotonic witness, proves source-owner completeness for production
data, qualifies physical power-loss durability, or authorizes production
retention/deletion.
