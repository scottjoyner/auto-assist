# Archive-to-tombstone source completeness — 2026-12-03

## Purpose

Exact set continuity proves that a successor retains every key already present
in its predecessor. Manifest lineage proves that a replica descends from the
witnessed manifest. Neither proves that every archived source event that has
crossed the retention boundary has all of its required replay-protection keys.

This slice closes that third boundary for the isolated graph-staging and inbox
retention prototypes.

## Verification chain

For graph staging:

1. The independently pinned archive is streamed and authenticated.
2. The existing staging-retention audit derives every required transition key,
   artifact key, terminal-task key and retired-batch receipt from the archived
   events.
3. The audit checks that the legacy compact replay tables contain exactly those
   source-derived requirements and that the retained hot suffix is intact.
4. The new verifier compares the archive-audited `staging_retired_node` source
   table with the partitioned `staging_retired_node` index, byte-for-byte, in
   one read-only SQLite snapshot.

For the inbox, the same pattern validates each archived event key and terminal
task key, then compares `inbox_retired_event` with its partitioned index in one
read-only snapshot.

## Failure behavior

The verifier rejects:

- Missing keys, even if the candidate index count is otherwise plausible.
- Same-cardinality substitution (remove a required key and insert an unrelated
  key).
- Extra keys that do not correspond to an archived retention requirement.
- Wrong index namespace or binding.
- Missing or malformed source-table schemas, unexpected triggers, or a source
  table cardinality that differs from the archive-derived requirement.
- Archive anchor, retention boundary, task tombstone, or batch receipt failures
  already detected by the underlying retention audits.
- Authorization revocation or custody changes during verification.

All source and index reads share the same SQLite read snapshot. The verifier
does not migrate, insert, delete, compact, authorize retention, or publish a
witness receipt.

## Complexity and operational posture

The exact index comparison is a streaming merge of two ordered BLOB streams.
It uses constant additional key memory and O(N) key reads. No full key set is
loaded into RAM and no scratch database is created.

This is intentionally a lightweight correctness slice. It is not a 10M–1B
capacity benchmark, NAS disconnect/power-loss test, or proof of independent
administrator separation. Do not run large benchmarks while X1-370 I/O pressure
is elevated.

## Witness boundary

The returned report is not authority. A production witness must independently
obtain the pinned archive and source/index views using witness-owned credentials,
re-run the archive-derived completeness checks, verify the exact partitioned
index set, and only then perform durable CAS and signing. It must not accept a
client-supplied report, count, root or completeness assertion as proof.

No production records, retention settings, NAS configuration, deletion paths or
garbage-collection paths are changed by this slice.
