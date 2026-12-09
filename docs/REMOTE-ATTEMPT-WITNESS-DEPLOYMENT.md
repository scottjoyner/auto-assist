# Trusted remote attempt-witness bootstrap

The `core_remote_witness_bootstrap` module provides an explicit constructor for
the existing witnessed core broker. It removes the need for deployment code to
manually assemble `HttpAttemptWitness`, `RecoverableWitnessedAttemptLedger`,
and `CoreWitnessedTerminalStore`, while keeping all authority material
owner-provisioned.

## Provisioning contract

Construct a `RemoteWitnessConfig` with paths and identifiers only. Do not place
secret bytes or private signing keys in the configuration object.

| Field | Required material |
|---|---|
| `base_url` | HTTPS URL for the independently hosted witness service. The production endpoint must be on a different host and under separate administrative custody. Loopback and localhost are rejected by default. |
| `client_id` | Exact client identity provisioned at the witness service. |
| `secret_file` | Existing client HMAC secret, owner-owned, mode `0600`, single-link regular file, at least 32 bytes; parent directory owner-private. |
| `ca_file` | Pinned CA bundle for the witness TLS certificate; owner-owned, non-writable by group/world, single-link regular file; parent directory owner-private. |
| `witness_public_key_file` | Pinned Ed25519 public key, PEM SubjectPublicKeyInfo or raw 32-byte form; owner-owned mode `0600`; parent directory owner-private. |
| `ledger_path` | Existing local attempt ledger, owner-owned mode `0600`, in an owner-private directory. It must already contain the expected authority/grant state and provisioned `core_terminals` schema. |
| `authority_id` | Exact authority identifier shared by the local ledger and remote service. |
| `capsule_directory` | Existing owner-private directory for non-overwriting recovery capsules. |
| `terminal_key_file` | Existing 32-byte AES-256 key, owner-owned mode `0600`; parent directory owner-private. |
| `timeout_seconds` | HTTPS client timeout, 0.2–5 seconds; default 2 seconds. |
| `test_only_allow_loopback` | Test-only boolean, default `False`. Never set to `True` in a deployment. |

The deployment owner must provision the witness service, its signing key,
client secret, TLS certificate, durable database, and external journal before
starting AssistX. The local database and remote witness must already agree on
the signed state root. This constructor never provisions grants, creates
schemas, seeds a witness, rotates credentials, or falls back to an in-process
witness. The test_only_allow_loopback=True escape hatch exists solely for
loopback integration tests and must never be enabled in a deployment.

## Trusted bootstrap

Use `bootstrap_core_application_with_remote_witness(...)` before ASGI startup.
Pass the public-only `ExecutorTokenCodec` and the remaining already-provisioned
core dependencies (native transport, resource ledger, owner checks, claim
reader, tokenizer, and cancellation handler). Do not pass `authority` or
`terminal_store`; the remote-witness constructor owns their construction.

The helper:

1. Validates the selected native aliases before opening the witness connection.
2. Validates absolute paths, owner/mode/link constraints, private directories,
   the public-only claim verifier, and the pinned Ed25519 key.
3. Constructs the HTTPS client with the pinned CA and owner-provisioned secret.
4. Constructs the recoverable ledger against the existing local database.
5. Constructs `CoreWitnessedTerminalStore`, which performs an authenticated
   remote witness read and verifies the existing local state root and terminal
   schema before composition.
6. Calls the existing strict `bootstrap_core_application` path. Existing
   composition checks continue to require distinct claim, witness, and physical
   owner keys and per-target preflight.
7. Registers the HTTPS client close operation on the application's shutdown
   lifecycle. Any bootstrap failure closes the client and leaves no partial
   startup binding.

Example shape (paths are illustrative; the deployment owner supplies the
actual values):

```python
config = RemoteWitnessConfig(
    base_url="https://witness-host.example.internal",
    client_id="assistx-core-broker",
    secret_file=Path("/run/assistx-witness/client.secret"),
    ca_file=Path("/run/assistx-witness/witness-ca.pem"),
    witness_public_key_file=Path("/run/assistx-witness/witness-ed25519.pub"),
    ledger_path=Path("/var/lib/assistx/attempts.sqlite"),
    authority_id="assistx-core-production",
    capsule_directory=Path("/var/lib/assistx/attempt-capsules"),
    terminal_key_file=Path("/run/assistx-witness/terminal-aes.key"),
)

bootstrap_core_application_with_remote_witness(
    app,
    required_aliases=required_aliases,
    witness_config=config,
    verifier=public_only_claim_verifier,
    **other_preprovisioned_core_dependencies,
)
```

## Qualification boundary

The new tests exercise file custody, pinned-key loading, live signed HTTPS read,
shared authority/terminal-store composition, startup preflight, shutdown client
closure, and fail-closed cleanup. They use a loopback HTTPS service with a test
journal and do **not** prove physical cross-host custody or independent
administration.

Production activation remains blocked until the witness runs on a separately
administered host with an independently durable external journal, the exact
X1-370/X-Wing network path is qualified, and rollback, power-loss, lost-ack,
network-partition, and restore drills prove monotonic continuity. The code's
ability to connect to an HTTPS URL is not evidence that the remote service is
physically independent or that its storage cannot be rolled back.