# Graph checkpoint external witness and TPM recovery

Status: code and software-emulator qualification only. The service is not
installed on a fleet node, no physical TPM NV index has been provisioned, and
production admission remains HOLD.

## Trust model

The per-fragment SQLite checkpoint remains the local write-ahead journal. Its
identity binds the contract, grant, principal, complete fragment plan, model
identifier digest, owner-attested model artifact fingerprint, tokenizer,
external witness scope, and broker refusal verifier. The event history is
append-only and SHA-256 hash chained. Schema v4 is intentionally incompatible
with earlier local checkpoint schemas: there is no automatic migration or
reinitialization. A prior-schema database is preserved and held for explicit
owner review; it must never be silently recreated if dispatch history is
uncertain.

When a `WitnessBinding` is configured, every checkpoint read obtains a fresh
signed witness response. Every write is serialized under a private
cross-process lock, committed locally with SQLite `synchronous=FULL`, then
advanced through an external compare-and-advance (CAS) operation. The witness
head is `(sequence, checksum)` and is scoped to a create-only checkpoint ID,
epoch, and complete checkpoint identity digest.

The ordering is deliberately fail-closed:

- Local database older than the witness: HOLD (rollback or truncation).
- Local database newer than the witness: HOLD (interrupted witness commit).
- Witness unavailable, stale challenge, bad signature, wrong scope, or CAS
  conflict: HOLD before further dispatch.
- Local commit and witness CAS both complete: resume only from the witnessed
  head.
- Witness CAS committed but its response was lost: a fresh signed read can
  establish whether the exact proposed head was committed.

The witness is not a trace database. It stores only checkpoint identity and
head digests; raw prompts, inference responses, sensor traces, and graph data
remain outside the TPM event journal.

## Signed broker refusal

A witnessed `in_flight -> not_dispatched` transition requires an Ed25519
broker refusal certificate. It binds the broker ID and epoch, certificate ID,
attempt ID, request digest, plan digest, task ID, profile ID, `forwarded=false`,
reason, and validity interval. The checkpoint identity pins the verifier key.
The request digest includes the exact model identifier, model artifact
fingerprint, runtime instance/generation when available, prompt digest,
token-sequence digest, and token budgets.

The broker creates a certificate only before the exclusive upstream handoff.
Once the broker marks the request as dispatched, transport failures remain
ambiguous and cannot be converted into a safe refusal. Missing signing keys,
invalid signatures, expired certificates, mismatched attempts, duplicate
certificate IDs, or unavailable witness state all fail closed.

The broker signing key must be owner-provisioned in a private directory and
must remain separate from the checkpoint. Do not reuse the witness signing
key as the broker refusal key.

## Witness service

`scripts/graph_checkpoint_witness_service.py` exposes only two mTLS endpoints:

- `POST /v1/read`
- `POST /v1/advance`

The client verifies a signed response containing the exact scope, identity
digest, fresh challenge, and witness head. Redirects are disabled. The service
requires a client certificate whose SHA-256 fingerprint is explicitly
allowlisted. It binds to one literal loopback, RFC1918, ULA, or Tailscale
interface address; wildcard and public binds are rejected.

The scope is registered locally on the witness host before the execution host
can use it. Registration pins the checkpoint ID, epoch, complete identity
digest, and witness public-key fingerprint. The witness private key and
witness state must not be placed on the execution host, the same NAS, or the
same administrator-controlled storage as the local checkpoint.

## TPM anchoring

The preferred hardware mode is `TPMEventJournalWitnessAuthority`: signed
witness events are durably appended to a private event journal and each event
digest is committed with TPM 2.0 NV Extend. The journal can replay a committed
event after an interrupted SQLite materialization. If the journal is restored
behind the TPM digest, recovery holds. A numeric NV counter guard is also
implemented, but do not configure both TPM guard modes for one authority.

This is a low-volume freshness witness, not an inference telemetry stream.
Each event currently requires a TPM NV Extend. TPM endurance under sustained
write volume, compaction, and batched/Merkle roots have not been qualified.

The read-only preflight is `scripts/preflight_graph_checkpoint_tpm_extend.py`.
It checks TPM properties, required NV commands, SHA-256, buffer/index limits,
and the reserved application range. It must run with trusted system-owned
TPM utilities and a service identity that has access to `/dev/tpmrm0`. The
preflight does not define, write, extend, clear, or undefine an NV index.

Provisioning scripts are intentionally separate and create-only:

- `scripts/provision_graph_checkpoint_tpm_extend.py`
- `scripts/provision_graph_checkpoint_witness.py`
- `scripts/register_graph_checkpoint_witness_scope.py`
- `scripts/provision_broker_refusal_key.py`

Do not run a provisioning script until the read-only preflight passes, owner
authorization custody is established, the free NV index is confirmed, and the
operator explicitly approves provisioning. Never reset or clear the TPM to
resolve an unknown owner authorization.

## Admission gates

The execution host supports two explicit gates:

- `ASSISTX_GRAPH_REQUIRE_WITNESS=1`: require an external signed CAS witness and
  a pinned broker refusal verifier.
- `ASSISTX_GRAPH_REQUIRE_TPM_WITNESS=1`: additionally require a witness binding
  whose `require_tpm_anchor` property is true.

A checkpoint configured with a witness automatically requires witnessed
execution even when the environment flags are unset. Keep the example executor
environment at `0` until a separately administered witness host is deployed
and qualified. Never enable the TPM gate for a software-only SQLite witness.

The sample systemd unit defaults its network allowlist to loopback. Before a
real deployment, replace that single rule with the independently verified
executor Tailscale address; do not widen it to the whole tailnet. The witness
service is not deployed by this change.

## Current hardware evidence and remaining qualification

The execution host exposes a TPM 2.0 kernel device and a readable SHA-256 PCR
bank. At the last recorded audit, `tpm2-tools` was unavailable because the
package-manager lock was held, so the physical TPM GetCapability inventory,
NV Extend support, and free-index range were not verified. No NV index was
modified.

A separate fleet node is the selected physical witness-host candidate. Its
kernel exposes a TPM 2.0 resource-manager device, but the interactive account
could not open it; a dedicated `graph-witness` service account and trusted
TPM tools were not yet installed. No TPM command was sent and no NV index was
provisioned. Do not infer physical readiness from the software-emulator tests.

Software qualification includes signed mTLS witness requests, CAS concurrency,
rollback/truncation detection, broker refusal authentication, TPM NV counter
and NV Extend adapters, and SIGKILL recovery at durable journal boundaries
using an isolated software TPM. Those tests do not simulate physical power
loss or prove the fleet TPM's NV behavior.

Outstanding gates:

1. Complete read-only physical TPM GetCapability preflight on the execution
   host and dedicated witness host.
2. Establish separate witness-host administration and service-account access.
3. Review TPM owner-authorization custody and approve a free NV index before
   provisioning.
4. Deploy the mTLS witness service on the separate host and register the
   exact checkpoint identity out of band.
5. Verify the broker refusal signing key custody and witness public-key pin.
6. Run actual power-loss and NAS interruption qualification.
7. Verify model artifact provenance against the live runtime projection.

Until those gates pass, the code remains review-only. No production inference,
Neo4j, retention, or service deployment is authorized by this implementation.