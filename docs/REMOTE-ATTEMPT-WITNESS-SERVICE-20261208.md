# Remote monotonic witness service for AssistX inference attempts

## Scope

This change supplies two pieces for the existing `WitnessedAttemptLedger` / `RecoverableWitnessedAttemptLedger` protocol:

- `HttpAttemptWitness`: a synchronous HTTPS client implementing the existing `AttemptWitness` interface.
- `attempt_witness_service.py`: a standalone witness process with Ed25519-signed statements, HMAC-authenticated clients, a local SQLite high-water state, and a signed hash-chained append journal on a required external filesystem.

It does not create another attempt counter and does not enable inference dispatch. The client can be injected into the existing recoverable ledger; the broker API and Auto-Router dispatch integration remain separate work.

## Security properties

- The service is a separate process from AssistX API and Auto-Router.
- The witness signing key and client HMAC secret are owner-only files; the router does not receive the witness HMAC secret.
- The service requires the database and journal to reside on different filesystem devices unless the explicit test-only `--allow-same-filesystem` option is used.
- Each witness advance uses SQLite `BEGIN IMMEDIATE`, a compare-and-advance check, an HMAC-authenticated request nonce, an `O_APPEND` journal write, `fsync`, and a durable database commit.
- Journal records form a generation-ordered hash chain and each record is Ed25519-signed. Startup verifies every record and requires the journal head to equal the local witness database state.
- A database-only rollback or journal-only rollback is detected and places the service in fail-closed startup hold.
- The HTTP client requires HTTPS, a pinned CA bundle, an owner-only HMAC secret file, disables ambient proxy configuration, disables redirects, and bounds the timeout.

## Provisioning and operation

The operator first creates a private local database directory and a separate journal directory on another filesystem. The initial root must be the exact `state_root` of the empty attempt ledger being witnessed. Provisioning is create-only and refuses to overwrite either file.

```sh
python -m assistx.attempt_witness_service provision \
  --db /var/lib/assistx-witness/state.db \
  --journal /mnt/independent-witness/attempts.jsonl \
  --authority-id assistx-inference-attempts-v1 \
  --initial-root <64-character-ledger-state-root> \
  --signing-key /etc/assistx-witness/ed25519-private.pem
```

The service then runs separately with TLS certificate/key and a client-secret file. The default bind address is loopback; expose it only through an authenticated private network or trusted TLS proxy.

```sh
python -m assistx.attempt_witness_service serve \
  --db /var/lib/assistx-witness/state.db \
  --journal /mnt/independent-witness/attempts.jsonl \
  --authority-id assistx-inference-attempts-v1 \
  --signing-key /etc/assistx-witness/ed25519-private.pem \
  --client-id assistx-attempt-broker \
  --client-secret /etc/assistx-witness/assistx-client.secret \
  --certificate /etc/assistx-witness/tls.crt \
  --tls-key /etc/assistx-witness/tls.key
```

On the AssistX broker host, construct `HttpAttemptWitness` with the witness HTTPS URL, client ID, private client-secret file, and pinned CA bundle. Pass the returned object and the pinned Ed25519 public key into `RecoverableWitnessedAttemptLedger`.

## Physical qualification

A synthetic physical test used X1-370 for the real recoverable attempt ledger, X-Wing for the witness process, and the NAS CIFS mount for the signed journal on a different filesystem device. It provisioned a grant, reserved and consumed a dispatch, rejected duplicate consumption, detected rollback of the X1 ledger database, exported and verified a generation-3 recovery capsule without activation, and refused witness-service startup after the X-Wing database was restored behind the NAS journal. All four journal records passed offline Ed25519/hash-chain verification.

Evidence is preserved at:

`/nas/kipnerter-ios-native-evidence/attempt-witness-physical-20261208/`

The cross-host run exercised the same wire protocol and ledger integration before the final tightening of exact request/response schemas and storage-owner checks. The final source passed 26 focused unit tests plus full-repository Python compilation and secret detection. Repeat the cross-host qualification against the final release candidate before any production deployment.

## Explicit production limitations

The NAS journal is a separate physical filesystem, but it is not WORM storage, a TPM/HSM monotonic counter, or independently administered custody. Restoring both the witness database and its journal together can still roll back this reference service. Production strict-owner inference must remain disabled until independent administrative custody or a stronger monotonic anchor is established, the authenticated AssistX reserve/consume broker API is integrated, and the selected provider's effect boundary is fenced. The existing Auto-Router strict-owner gate must continue to return 503 until those gates pass.
