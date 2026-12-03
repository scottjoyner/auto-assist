# Exact tombstone checkpoint witness protocol — 2026-12-03

## Status and scope

This is an isolated client-side protocol prototype, stacked on AssistX heavy
retention review PR #665. It is not wired into the authoritative inbox or
staging retention transactions. It does not change the current exact replay
indexes, archive format, restore behavior, retention grants, or production
schema. No production database was opened and no production deletion was run.

The purpose is narrow: bind an exact partitioned tombstone-index audit to a
signed, monotonically advancing checkpoint held by a separately administered
witness. The client verifies signatures and freshness; it does not provision,
operate, or impersonate the witness.

## Threat boundary

A SHA-256 content root is a deterministic fingerprint, not an authenticity or
freshness mechanism. A valid old receipt remains cryptographically valid after
a local database is restored to an older snapshot. Freshness exists only when
the local receipt is compared with the latest head returned by the trusted
external witness.

The following are explicitly insufficient as independent monotonic custody:

- a second SQLite table or database on the same host;
- a signing key stored beside the database it authenticates;
- a TPM or signing key on another fleet node when the same fleet operator can
  administer, reset, replace, or recover that node and its trust root;
- a local file containing the expected latest sequence or receipt digest.

This matches the independent-administrator boundary documented in AssistX
P0 #426. No independent external custodian is claimed as provisioned by this
PR. No fleet TPM has been promoted to a production authority.

## Receipt format

The receipt envelope remains v1; its checkpoint payload is versioned as v2. A witness-signed canonical JSON envelope contains:

- receipt schema and externally pinned witness key ID;
- exact checkpoint payload;
- Ed25519 signature over canonical schema, key ID, and payload.

The payload binds:

- namespace, database binding, and fixed key epoch;
- monotonically increasing witness sequence and predecessor receipt digest;
- all 256 partition counts and partition SHA-256 roots;
- total tombstone count and the aggregate content root;
- archive cursor and archive-chain head digest;
- verified encrypted-replica receipt digest;
- optional cold-manifest generation and content-addressed manifest digest.

The aggregate content-root calculation intentionally matches
`PartitionedExactTombstoneIndex.audit()`. The index audit now includes its
namespace and database binding so the builder rejects an audit from a different
index binding. The checkpoint builder also requires an exact audit and refuses
an audit that claims to already be authenticated or externally anchored. When
a cold snapshot is present, its manifest generation and SHA-256 content address
are included in the witness payload. Local admission can compare the cold audit
(counts, roots, content root, manifest generation, and manifest digest) with
the signed receipt, not merely compare the local receipt file with the witness
head.

## Monotonic rules

A successor must:

1. Advance the witness sequence by exactly one.
2. Name the full digest of the current signed receipt as its predecessor.
3. Preserve namespace, database binding, and key epoch.
4. Never decrease total or per-partition tombstone cardinality.
5. Preserve a partition root when that partition's count is unchanged; a count
   increase must change that partition root.
6. Preserve the aggregate root when total cardinality is unchanged; increased
   cardinality must change the aggregate root.
7. Never move the archive cursor backwards. An unchanged cursor must retain its
   archive head; an advancing cursor must have a new archive head and replica
   receipt digest.
8. A cold manifest starts at generation zero. Thereafter its generation may
   remain unchanged only with the same digest, or advance by exactly one with
   a different digest. It may never disappear, skip a generation, or roll back.

Key rotation and index rebinding are not supported by this v1 protocol. They
require a separate migration and witness enrollment procedure, not a silent
change to the current chain.

## External witness contract

The client depends on an implementation of `MonotonicCheckpointWitness`:

- `read_latest()` returns the current witness-signed canonical receipt or an
  explicit uninitialized result;
- `compare_and_swap()` atomically checks the expected sequence and full receipt
  digest, durably advances the independently held high-water, and returns the
  newly signed receipt.

The witness service must enforce the CAS itself. It must not trust a client
claim that it has already checked the predecessor. Genesis enrollment is an
out-of-band custodian action; the client refuses to bootstrap a new trust root.
The Ed25519 private key never enters the client. The client accepts only a
public key whose fingerprint matches a value pinned through a separate trusted
channel; this code does not implement trust-on-first-use or key rotation.

A crucial limitation remains: the witness signature authenticates what the
witness accepted, not the truth of arbitrary data supplied by a client. Before
production use, the witness-side policy must independently validate the
source-owner evidence for the archive head and encrypted replica receipt, and
must bind that evidence to the exact tombstone audit. Merely signing the
client-supplied digest would provide monotonicity for claims, not independent
proof that the underlying index is complete or correct. This prototype carries
the archive and replica receipt digests but does not implement that remote
validation service or a source-owner attestation protocol.

## Failure behavior

- Missing or unavailable witness: HOLD.
- Missing genesis: HOLD; no client-side initialization.
- Stale or restored local receipt: reject when it differs from witness high-water.
- Invalid signer, fingerprint, signature, schema, canonical encoding, or root:
  reject.
- Sequence, predecessor, archive, key epoch, binding, or tombstone regression:
  reject.
- CAS timeout or transport loss: outcome is ambiguous. Do not retry the write.
  Re-read the external latest head and reconcile before attempting a new
  successor.
- A witness response that signs a different payload: reject.
- A cold manifest generation rollback, skipped generation, or changed digest
  without generation advancement: reject.
- A local cold audit whose counts, roots, content root, or manifest identity
  differs from the signed receipt: reject.
- A checkpoint that names a cold manifest but is verified without a local cold
  audit: HOLD.

The client does not fall back to a local sequence file, a fleet-host TPM, or a
second SQLite database if the witness is unavailable.

## Tests and evidence

The focused offline suite covers Ed25519 signature verification, external key
fingerprint pinning, canonical JSON and duplicate-key rejection, root
recomputation, exact audit binding, stale local receipt rejection, append-only
partition/count invariants, archive cursor/head invariants, CAS races, and an
ambiguous commit timeout with no automatic retry. It also checks the actual
partitioned-index audit shape and the cold-manifest digest/generation binding in
the hosted test suite.

These are software-contract tests with an in-memory fake witness and ephemeral
test-only signing key. They do not establish an independently administered
custodian, hardware-backed nonrollback storage, a deployed witness service,
physical NAS interruption behavior, or production admission.

## Next gates

1. Approve and provision a custodian outside the fleet operator's privileged
   SSH, Docker, sudo, Tailscale-admin, and key-recovery domains.
2. Pin the witness public-key fingerprint out of band and document signer
   rotation, revocation, recovery, and administrator separation.
3. Implement a witness service whose durable CAS high-water is outside the
   fleet failure and administrative domains.
4. Define and independently validate source-owner archive, replica, and cold
   manifest evidence before the witness signs a tombstone checkpoint.
5. Test old-database and old-cold-manifest restoration while the witness retains a newer head,
   competing writers, lost CAS acknowledgements, custodian outage, and recovery
   after NAS disconnection.
6. Only then design a separate review for shadow migration and cold-tier
   publication. Production deletion and retention authorization remain
   disabled until that review and physical evidence are complete.
