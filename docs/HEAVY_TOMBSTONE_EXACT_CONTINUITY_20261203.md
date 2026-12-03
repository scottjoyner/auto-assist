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

