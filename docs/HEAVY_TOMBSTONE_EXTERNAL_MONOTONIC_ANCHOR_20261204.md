# External monotonic anti-rollback anchor — 2026-12-04

## What this closes

PR #681 made the local witness SQLite log append-only and signed, but a complete
replacement with an older, internally valid backup could still restore an old
head. This slice adds a second, separately administered monotonic-anchor service
that retains the complete sequence of witness receipts.

The anchor signs each record with its own Ed25519 key. Each record binds:

- The stable anchor identity.
- The witness checkpoint sequence.
- The previous anchor receipt digest.
- The SHA-256 digest of the full signed witness receipt.
- The full signed witness receipt, so a stale local SQLite database can be
  replayed forward without inference, re-signing, or inventing a successor.

The anchor independently verifies the witness signature and monotonic successor
before it accepts a compare-and-swap. It stores its receipt history in its own
append-only SQLite log. Its signing key is separately provisioned.

## Write ordering and crash recovery

The client-side `ExternallyAnchoredMonotonicWitness` uses anchor-first writes:

1. Read and verify the local witness head and external anchor head.
2. If local state is behind, fetch the anchor history from the exact matching
   witness ancestor and append the already signed witness receipts locally.
3. Build and sign the candidate witness receipt without persisting it locally.
4. Atomically CAS the new receipt into the external anchor.
5. Verify the signed anchor response and only then append the same witness
   receipt bytes to the local SQLite log.

If the process stops after step 4, the next `read_latest()` recovers the exact
signed receipt(s) from the anchor. If the local database is restored from a
backup several checkpoints old, the anchor history replays every missing
receipt in order. A local database ahead of the anchor, a fork, a mismatched
ancestor, a missing history record, a signature failure, or a sequence gap is
HOLD/fail-closed.

A lost response after the anchor CAS remains an ambiguous write result. The
caller must read the latest anchor head and reconcile before retrying. It must
never blindly issue the old CAS again.

## Service interface

`create_anchor_app(store, authorize_request=...)` creates the standalone FastAPI
service with these routes:

- `GET /v1/anchors/{anchor_id}/head`
- `GET /v1/anchors/{anchor_id}/history?after_sequence=N&after_witness_digest=...`
- `POST /v1/anchors/{anchor_id}/compare-and-swap`

The history endpoint returns a bounded page containing the exact base anchor
receipt and at most one successor. The HTTPS client verifies each page and
follows the signed chain until it reaches the high-water head. The server checks
that the supplied local witness head is a real ancestor before returning each
page; a recovery of thousands of checkpoints does not require one oversized
HTTP response.

`HTTPSMonotonicAnchorClient` requires HTTPS, normal CA/hostname validation, a
client certificate and private client key (mTLS), disables environment proxies
and redirects, bounds requests/responses, rejects noncanonical or duplicate-key
JSON, and verifies both the anchor signature and nested witness signatures.
The app requires an explicit request-authorization callback. In deployment,
that callback must be bound to the authenticated mTLS client identity provided
by the TLS terminator; an arbitrary caller-controlled header is not identity.

The anchor service must run on a different host and under a different
administrator/security domain from the local witness database. The anchor
signing key and database must not be writable by the AssistX witness operator.

## Tests

The focused tests cover:

- Signed genesis and chained anchor receipts.
- External CAS concurrency and stale-CAS rejection.
- Recovery of a local witness database restored from a genesis backup after
  multiple later anchored checkpoints.
- Recovery after external anchor commit but before local append.
- Detection of an anchor database restored behind a newer local witness head.
- Detection of anchor receipt tampering.
- Ancestor mismatch rejection and bounded history reads.
- mTLS HTTP API contract, authorization denial, HTTPS-only configuration and
  private client-key custody.
- Loading the anchor signing key from a private PEM file.

## Remaining root-of-trust limitation

The anchor service's own SQLite database can itself be replaced by an older,
valid backup if its administrator and storage are compromised together. This
slice detects that rollback when the local witness is newer than the restored
anchor, but it cannot detect a coordinated rollback of both stores to the same
older state.

Production deployment therefore still needs an anchor root stronger than the
anchor's own database: for example a TPM 2.0 NV monotonic counter, a managed
append-only/WORM service, or an independently administered quorum that retains
the high-water digest outside both SQLite failure domains. The current slice
provides the protocol, durable service store, mTLS client, fail-closed recovery
and qualification tests; it does not claim that a remote host, TPM or WORM
service has already been provisioned.

No production data, NAS configuration, retention setting, or garbage-collection
path is changed. Production retention remains HOLD.
