# Monotonic tombstone witness SQLite backend — 2026-12-04

## Purpose

The source-completeness gate now has a concrete durable CAS backend to call.
`SQLiteMonotonicCheckpointWitness` implements the `MonotonicCheckpointWitness`
protocol using an append-only receipt log, a separately held Ed25519 private
key, and atomic compare-and-swap transactions.

This backend is intended to run inside the separately administered witness
process. The client-facing service must expose only
`SourceCompletenessEnforcingWitness`; the SQLite backend and signing key must
not be reachable directly by clients.

## Storage and CAS guarantees

- One-time genesis enrollment is an explicit administrative operation.
- The database and parent directory must be owned by the witness process user
  and have private permissions; symlinks, hard links and unsafe custody fail
  closed.
- The Ed25519 private key is loaded from a separate owner-only PEM file and is
  never stored in the SQLite database.
- The receipt log is append-only. Update/delete triggers protect both receipts
  and metadata; schema, trigger, table, index and view inventories are checked
  before reads and writes.
- Each CAS obtains `BEGIN IMMEDIATE`, enables `synchronous=FULL`, verifies the
  complete signed predecessor chain, checks the expected sequence and digest,
  validates the monotonic successor, signs it, and inserts exactly one row.
- The database file and parent directory are fsynced after commit. A failure
  after commit is intentionally surfaced as an ambiguous result; callers must
  recover by reading the latest signed receipt rather than retrying blindly.
- Startup and every `read_latest` verify signatures, stored digests, contiguous
  sequence numbers, predecessor links, genesis metadata and successor rules.

## Failure qualification

The focused tests cover genesis and restart recovery, concurrent competing CAS
requests, stale predecessor rejection, append-only trigger enforcement,
trigger-inventory tampering, private-key file loading, lost-response recovery,
and an end-to-end source-completeness gate committing through the durable store.

## Important limitation

A local append-only database cannot detect replacement of the entire database
with an older, internally valid backup. The receipt chain detects edits, gaps,
forks and inconsistent metadata inside the presented database, but whole-store
rollback requires an external monotonic anchor (for example, a separately
administered witness, hardware-backed counter, or independent quorum). That
anchor is not provisioned by this slice.

No network service, TLS/mTLS endpoint, administrator separation, production
signing key, hardware anti-rollback store, or production retention integration
is deployed here. This is a tested durable backend component for the next
independent witness service integration. Production retention remains HOLD.
