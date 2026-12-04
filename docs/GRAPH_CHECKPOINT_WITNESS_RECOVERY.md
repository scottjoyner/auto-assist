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
interface address; wildcard and public binds are rejected. TLS path custody
permits sticky world-writable ancestors such as `/tmp` even when they are owned
by a dedicated system account; non-sticky writable ancestors remain rejected.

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
Its durable counter state is bounded by SQLite's signed 64-bit INTEGER domain
(0 through 2^63-1), even if the underlying TPM NV counter exposes a wider
unsigned range. The guard permits the final representable increment, then
refuses to create another pending intent; it never wraps or attempts a hardware
increment that SQLite cannot durably record. After an increment command, the
authority independently rereads the hardware counter rather than trusting the
adapter's return value before materializing the pending witness head. Guard
table column types, primary-key shape, and singleton row cardinality are
rechecked during recovery; extra or unrecognized state/pending rows cause HOLD
instead of being silently ignored. Pending witness-head sequences are likewise
restricted to the signed SQLite INTEGER range.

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

### Read-only physical preflight service

A separate one-shot unit, `assistx-graph-checkpoint-tpm-preflight.service`,
executes only `preflight_graph_checkpoint_tpm_extend.py`. It runs as
`graph-witness` with supplementary group `tss`, exposes only `/dev/tpmrm0`,
uses no network address families, and has no Linux capabilities. It does not
start the witness listener and contains no NV define, extend, increment, clear,
or provisioning command. The script only opens the resource-manager device
and issues TPM GetCapability queries.

After the repository and trusted `tpm2-tools` package are installed on a
candidate host, an operator can install and run this one-shot preflight with:

```sh
sudo install -o root -g root -m 0644 \
  deploy/systemd/assistx-graph-checkpoint-tpm-preflight.service \
  /etc/systemd/system/assistx-graph-checkpoint-tpm-preflight.service
sudo systemctl daemon-reload
sudo systemctl start assistx-graph-checkpoint-tpm-preflight.service
sudo journalctl -u assistx-graph-checkpoint-tpm-preflight.service -n 60 --no-pager
```

A successful unit exit is necessary but not sufficient for provisioning; the
JSON report must be reviewed, the reserved range must be clear, and TPM
authorization custody must be established separately.

## Current hardware evidence and remaining qualification

### X1-370 execution host

The host exposes `/sys/class/tpm/tpm0` as a TPM 2.0 device using the `tpm_crb`
ACPI driver, and `/dev/tpm0` plus `/dev/tpmrm0` are present. A normal host SSH
session reports `/dev/tpmrm0` as `tss:tss` mode `0660`; the `graph-witness`
account is a member of `tss`. This is a correct static device-permission
mapping, not proof that the witness service can execute a TPM command.

The Fleet Commander process itself runs under the enforced
`unprivileged_userns` security profile with `NoNewPrivs=1` and no effective
capabilities. Within that process context the TPM nodes appear as
`nobody:nogroup`, and opening either device returns `EACCES`. The normal
interactive `scott` login is not a member of `tss`, so its direct read-only
`tpm2_getcap` attempt also stopped at device open. `tpm2-tools` is not installed on X1-370; version
5.7-1build1 was downloaded and extracted under `/tmp` for isolated testing
only. No system package was installed.

### Deathstar witness-host candidate

Deathstar exposes `/dev/tpm0` and `/dev/tpmrm0`; the latter is `tss:tss`
mode `0660`. The dedicated `graph-witness` account exists and is a member of
`tss`, and `tpm2-tools` 5.6 is installed. The physical read-only preflight was
run as `graph-witness` (uid 995, supplementary group `tss`) and returned
**PASS**. The complete machine-readable report, including source/tool hashes,
is preserved at
`artifacts/tpm/physical-preflight-deathstar-20261203.json`.

A follow-up audit found that TPM NV handle strings may be seven or eight
hexadecimal digits; the original parser only accepted exactly eight and had
omitted the five existing handles from its inventory. The parser now accepts
exactly seven or eight hex digits, rejects malformed shorter/overlong tokens
rather than silently ignoring them, and normalizes every handle to eight
digits. The corrected physical preflight lists
`0x01410001`, `0x01410002`, `0x01410004`, `0x01820002`, and `0x01c00002`.
All five are outside `0x01500000–0x015FFFFF`. I then queried only their
public metadata with `TPM2_NV_ReadPublic`; no NV contents were read. Four
existing indexes have 8-byte public sizes, and one platform-created index has
a 1,216-byte public size. Their exact attributes and sizes are preserved in
the machine-readable evidence. These are pre-existing TPM indexes owned by
other functions; none is touched by the graph witness. The updated preflight
was rerun as `graph-witness` directly and in a transient systemd sandbox; both
reports match, both hardware checks return `PASS`, and provisioning remains
`HOLD` solely because `ownerAuthSet=0`. Temporary files and the transient unit
were removed. The final parser also rejects malformed short and overlong handle
tokens rather than silently ignoring them. No NV state was modified.

Verified physical results:

| Capability | Result |
| --- | --- |
| TPM family / manufacturer | 2.0 / Intel (`INTC`) |
| SHA-256 | Supported |
| NV DefineSpace / Read / ReadPublic / Extend | All supported |
| NV index maximum / NV buffer maximum | 2,048 / 2,048 bytes |
| 32-byte SHA-256 NV Extend digest | Supported |
| Existing NV handles | 5, all outside the reserved application range |
| Reserved range `0x01500000–0x015FFFFF` | Clear |
| `/dev/tpmrm0` open as `graph-witness` | PASS (`tss:tss`, mode `0660`) |

The preflight used a root-owned temporary copy of the read-only script and its
TPM tool-custody module; that temporary copy was removed after the report was
captured. It was also repeated in a transient systemd service using the same
security properties as the committed one-shot preflight unit. Systemd reported
success and the main process exited 0 with another hardware `PASS`; the
transient unit and its temporary files were removed. No system package or
persistent service was installed, and no NV index was defined, written,
extended, cleared, or provisioned. The committed one-shot preflight unit is not
installed. The production `assistx-graph-checkpoint-witness.service` remains
absent. The interactive `scott` account still cannot access the TPM directly,
which is intentional.

The additional `properties-variable` GetCapability query reports
`ownerAuthSet=0`, `endorsementAuthSet=0`, `lockoutAuthSet=1`, and `inLockout=0`.
Therefore the hardware capability result is `PASS`, but the separate
`provisioning_status` is **HOLD** with blocker
`owner_hierarchy_auth_not_set`. The complete report preserves this distinction.

Owner/index authorization custody is not established yet: the designated
`/etc/assistx-witness` configuration and secret directory is absent, and
`/var/lib/graph-witness` contains only default account files, not a witness
authority database. No authorization secret was read or created.

The X1-370 physical GetCapability inventory remains unverified because its
Fleet Commander execution context is device-confined and the normal interactive
account is not in `tss`; its static udev permissions and `graph-witness` group
membership are correct, but no physical TPM command has completed there.

### Software TPM integration correction

The first attempt to unskip the software TPM integration tests exposed a real
TPM utility custody bug: `resolve_tpm_tool` validated a `tpm2-tools` command
symlink and returned its resolved `tpm2` target. The shared binary dispatches
commands by the original executable basename, so this silently converted
`tpm2_nvread` into a bare `tpm2` invocation. The resolver now validates
both the alias and its target but preserves the selected symlink path for
execution. Regression tests cover alias dispatch and regular executables.

The TPM utility and `swtpm` packages were downloaded and extracted under
private `/tmp` directories, not installed system-wide. With those tools on a
private test-only `PATH`, the NV Extend journal/replay and NV counter tests
both passed against an isolated software TPM. The complete focused graph,
checkpoint, broker, supervisor, TPM preflight, systemd and tool-custody suite
now reports **275 passed, 0 skipped**. These are simulator/software results;
they do not prove physical TPM capabilities or simulate physical power loss.

## Owner and index authorization custody

The physical preflight is a capability check, not permission to provision. On
Deathstar, `/etc/assistx-witness` is currently absent; neither the TPM owner
authorization file nor the NV-index authorization file has been staged. The
existing `/var/lib/graph-witness` directory contains only default account
files and no witness-authority database. No secret contents were inspected.

Before provisioning, maintain distinct custody boundaries:

| Material | Required owner / permissions | Consumer |
| --- | --- | --- |
| TPM owner-hierarchy authorization | `root:root`, file `0600`, parent `0700` | Root-only provisioning command; never the runtime service |
| TPM NV-index authorization | `graph-witness:graph-witness`, file `0600`, parent `0700` | Witness service for NV Read/Extend |
| Witness Ed25519 private key and state DB | Private `graph-witness` state directory | Witness authority only |
| TLS server private key | Root-managed, readable only by witness service | mTLS listener |
| Broker refusal signing key | Separate executor-side private directory | Owner-mediated inference broker only |

Do not reuse values between these credentials, place them in source control,
put them on command lines, or print them into logs. The owner authorization
must never be mounted into the long-running witness service.

### Deathstar owner-authorization ceremony

`scripts/set_graph_checkpoint_tpm_owner_auth.py` implements a separate,
operator-invoked ceremony. It is not called by systemd, the witness service,
or the NV provisioner.

The `generate` subcommand creates exactly 32 cryptographically random bytes
at `/etc/assistx-witness/owner.auth` using exclusive creation. The parent must
be `root:root` mode `0700`; the credential must be `root:root` mode `0600`, a
regular single-link file. Existing credentials are never overwritten. The
script reports only the path and metadata, never the secret or a secret hash.
The credential must be encrypted and restore-tested from an independent
offline backup before changing the TPM. The dedicated
`scripts/backup_graph_checkpoint_tpm_owner_auth.py` tool implements that
custody step without writing the credential in plaintext to removable media
or a temporary file. It uses GnuPG symmetric AES-256 with SHA-512 S2K, the
maximum supported S2K work factor, and MDC integrity protection. The passphrase
is entered twice through `/dev/tty`; it must be at least 20 characters, no more
than 1024 UTF-8 bytes, and contain no NUL or line breaks. It is sent to GnuPG
over a private file descriptor, never argv or the environment. The byte limit
prevents an oversized passphrase from filling the pipe before GnuPG starts.
GnuPG runs with no user config,
no agent autostart, no symmetric-key cache, and a private temporary home.

The backup command requires the exact USB device serial and filesystem UUID,
a writable ext4 mount, and an explicit confirmation token. It refuses network
mounts, non-USB devices, mismatched media, symlinks, non-root-owned backup
directories, and overwrites. It creates a dedicated `root:root` mode-0700 directory and publishes the
single-link `root:root` mode-0600 encrypted artifact atomically. The ciphertext
is written only to a unique same-directory staging file named with the
`.owner.auth.backup-artifact.` prefix. Under a nonblocking exclusive `flock`
on the already-pinned directory descriptor, the writer completes short writes,
fsyncs the staging inode, validates its ownership/mode/link count/size, and
reads back the exact ciphertext before publishing it with a no-replace hard
link. It fsyncs the directory before removing the staging link and fsyncs the
directory again afterward. There is no direct write to the final pathname, no
overwrite path, and no plaintext temporary file.

On restart, staging reconciliation is conservative. A private single-link
staging file is treated as an uncommitted pre-publication remnant and discarded;
it is never promoted automatically because there is no durable commit record
for that candidate. A two-link staging entry is accepted only when the other
link is the exact final backup pathname and both names resolve to the same
root-owned, mode-0600 regular-file inode with a plausible OpenPGP container
header. Recovery removes only the extra staging link and fsyncs the directory.
Unexpected names, symlinks, special files, unsafe metadata, unknown hard links,
or a mismatched final inode cause HOLD. If the process dies after the final
hard link but before staging cleanup, the final artifact is already complete;
recovery reconciles the extra link. If the first directory fsync after linking
fails, or staging-link removal fails, the operation reports HOLD and preserves
the staging link for that reconciliation path. If the final directory fsync
after staging-link removal fails, the operation still reports HOLD with the
complete final inode in place; after a power loss, recovery accepts either the
single final link or the exact same-inode two-link state. After recovery, a
subsequent backup attempt still refuses to overwrite the existing final
artifact; the operator must verify it rather than silently replace it.

After atomic publication, the command decrypts the bytes read back from the
removable filesystem in memory and compares them to the source credential.
The `verify` command performs the same in-memory restore test from a read-only
mount after the drive has been unmounted and reconnected. The `restore` command
is reserved for post-ceremony recovery: it requires the qualified Deathstar TPM
to report `ownerAuthSet=1`, validates TPM identity and lockout state without
requiring an empty NV application range, and proves the decrypted credential
against the TPM before publishing it. The proof uses an anonymous memory-backed
file descriptor passed only to `tpm2_createprimary`; no plaintext credential
temporary path is created during TPM proof. Initial credential generation and encrypted-backup restoration use the
same publication primitive. Publication is serialized with the persistent
root-only `.owner.auth.lock` exclusive `flock` (the kernel releases it if the
process exits). The credential is written to a unique 0600 temporary file in
the protected credential directory, read back, and `fsync`ed before an atomic
no-replace hard link exposes the final path. The directory is `fsync`ed
before and after temporary-link cleanup. A restart removes only recognized,
root-owned publication remnants (including the prior restore-temp naming
scheme); it can distinguish a pre-publication orphan from the second hard
link left by a crash after publication. The final path is
never visible while partial bytes are being written. A matching existing
credential is a no-op after durable re-verification, while a different or
malformed existing credential is never overwritten. If TPM proof fails, no
credential file is created.

Each successfully restore-tested encrypted backup also receives a monotonically
increasing generation record in the root-only owner-auth directory. Records are
immutable no-replace publications linked by SHA-256 predecessor digests and
bind the exact encrypted backup digest, host identity, USB serial, and
filesystem UUID. Verification and restoration accept only the latest committed
generation and the exact ciphertext/media identity; older, uncommitted, or
untracked backup files are rejected. Restore checks the generation before TPM
proof and rechecks it under the same exclusive publication lock immediately
before the credential pathname can appear. After the staged credential
has been fsynced and read back, the publisher repeats the local-generation and
remote-witness checks, then performs the final removable-media and ciphertext
check immediately before the atomic no-replace link. The pinned backup
directory descriptor remains open through that link. Linux mount IDs are
compared in addition to device/inode identity, so an unmount/remount of the same
filesystem at the same path is rejected. A crash before the local record is
durably published leaves an uncommitted backup that cannot be restored. The
backup directory itself must remain on the same block-device filesystem as its
qualified parent; nested mounts are rejected. Backup reads use nonblocking
opens so a raced FIFO or special file cannot hang the operator workflow. The
USB serial, filesystem UUID, mount ID, and exact ciphertext are revalidated
after backup publication, after TPM proof, and immediately before credential
publication or witness advancement.

This journal detects stale removable-media copies while the local generation
history remains intact. By itself it is not a hardware anti-rollback anchor: a
privileged attacker or whole-disk rollback could replace the local journal too.

#### TPM-anchored generation witness

The backup tool now supports an independent TPM-anchored witness scope through
`src/assistx/owner_auth_backup_witness.py`. The remote witness head stores the
latest generation sequence and exact local record digest. The binding requires
`tpm_anchor=true`; an ordinary SQLite witness service rejects this scope.
The authority must be deployed separately and use its existing TPM NV counter
or TPM NV Extend guard. The TPM index must be dedicated to that witness
authority and provisioned through the existing guarded ceremony.

The root-only client configuration has this exact shape (all paths must be
absolute, canonical, root-owned, and non-writable by group/other; the config
and client private key must be mode 0600):

```json
{
  "schema": "assistx.owner-auth-backup-witness-config.v1",
  "base_url": "https://witness.example.tailnet:9443",
  "ca_file": "/etc/assistx-witness/client-ca.pem",
  "client_cert": "/etc/assistx-witness/owner-auth-backup-client.crt",
  "client_key": "/etc/assistx-witness/owner-auth-backup-client.key",
  "public_key_file": "/etc/assistx-witness/witness-public.ed25519",
  "scope_id": "owner-auth-backup-deathstar",
  "epoch": 1,
  "tpm_anchor": true
}
```

The pinned public-key file contains the raw 32-byte Ed25519 public key obtained
and checked out of band. The witness service's existing local scope-registration
command is used on the authority host; the identity digest is printed without
secrets by:

```sh
python3 scripts/backup_graph_checkpoint_tpm_owner_auth.py witness-identity
```

Register the returned `scope_id`, `epoch`, and `identity_sha256` using
`scripts/register_graph_checkpoint_witness_scope.py` on the witness host,
with its already-provisioned TPM counter or NV Extend guard. The service must
also run in that same guarded mode. No remote scope-registration endpoint is
added; registration remains an explicit authority-host operation.

The `backup`, `verify`, and `restore` CLI commands require a witness config
by default. `--allow-local-only` is an explicit qualification escape hatch;
reports then say `rollback_protection=LOCAL_CHAIN_ONLY` and
`witness_anchor_status=NOT_CONFIGURED`. They must not be represented as
rollback-protected backups. With a witness config, backup checks that the
remote head equals the local predecessor before appending, then advances the
remote CAS to the new record digest. Verification and restoration require an
exact sequence-and-digest match; restore repeats that check under the
credential publication lock immediately before the final pathname can appear.
An unavailable witness, stale remote head, local journal rollback, or scope/key
mismatch is a hard HOLD.

If local generation publication succeeds but the remote CAS is interrupted,
the local record remains intact and the backup command returns HOLD. The
explicit `anchor` subcommand can reconcile exactly one unanchored generation:
it requires the selected backup, the passphrase, a matching current local
owner credential, a successful non-provisioning TPM owner-auth proof, exact
removable-media identity, and an exact confirmation token. The anchor
operation advances the independent witness's TPM NV counter or NV Extend
journal. This is a persistent, monotonic hardware-state change and requires
explicit authorization. It does not change the Deathstar owner, endorsement,
or lockout hierarchy authorizations; define or clear an NV index; or write to
removable backup media. A lost CAS response is resolved only by a fresh signed
witness read; uncertain outcomes remain HOLD. A multi-generation gap or any
non-matching predecessor requires manual review rather than automatic catch-up.

The client-side crash boundary is also explicit. If the process exits after the
local generation record is durable but before the remote CAS, the signed remote
head remains at the exact predecessor; the operator's explicit anchor
reconciliation can advance that one generation after repeating media, current
credential, and TPM proof checks. If the remote CAS commits and the client exits
before receiving or recording the acknowledgement, a fresh signed read returns
the proposed generation and the retry reports already_anchored without a
second CAS. If the read is unavailable, the operation remains HOLD until a
fresh signed read can resolve it.

The authority-side TPM guard has its own durable intent protocol: the signed
pending intent is committed before the NV increment. On restart, an unchanged
counter means the exact pending increment can be performed once; a counter
already advanced by one means the exact pending SQLite head update can be
completed without another increment. The only accepted hardware values are
the pending intent's exact old counter or its exact old-plus-one value; a
rollback, multi-step advance, missing/invalid intent, or mismatched witness
predecessor remains a hard HOLD without modifying the pending evidence.
Regression tests
terminate real subprocesses immediately before and immediately after the
simulated NV increment to exercise both recovery branches.

No physical TPM NV write was performed while developing or validating this
software. The witness service was not provisioned or installed, and no TPM
hierarchy authorization was changed. The TPM-backed anti-rollback property is
not active until the independent authority, TPM guard, public-key pin, mTLS
credentials, and immutable scope are separately provisioned and qualified.
Running the explicit anchor command after those gates pass will perform the
documented TPM NV advancement.

Keep the backup passphrase in a separate password manager or other
independent custody system. Losing both the original credential and this
passphrase would make the backup unusable.

The Deathstar Seagate Ultra Slim (`ID_SERIAL=Seagate_Ultra_Slim_MT_NA95EK0P-0:0`,
filesystem UUID `7d918e0b-d116-4349-9961-2250df6657b5`) was initially considered
as an offline medium: it is ext4, USB-attached, unmounted after inspection,
and had about 650 GB free. It already contains NAS recovery evidence, so any
future backup must use only a new isolated encrypted directory and must not
modify existing recovery files. The separate `BKP` volume is not suitable: it is
95% full, contains dashcam and Neo4j backup material, and already has an
existing credentials file. A read-only `e2fsck -fn` on the Seagate reported
`Free blocks count wrong (194755461, counted=194755193)` (268 blocks, about
1 MiB); it skipped journal recovery as required for a read-only check. No
repair was attempted. `smartctl` could not retrieve device identity/health
through the USB bridge, so there is no SMART health qualification. The
Seagate is therefore **HOLD** pending an operator-approved filesystem repair
and a clean second read-only consistency check. Other local candidates are
also unsuitable: the 4.5 TB `Casa` USB volume is 99% full (58 GB free), the
8 TB NTFS volume is 98% full (210 GB free), and the 8 TB ext4 recovery volume
is 90% full (761 GB free) and actively mounted. A separate 57.8 GiB USB 3.0
stick (`ID_SERIAL_SHORT=07215AB0E3154772`, label `PVE`, ISO9660) is attached
to X1-370. It currently carries Proxmox installer media and is reserved for
the planned Destroyer installation; do not repartition, reformat, or repurpose
it until that installation is complete. Three other USB card-reader LUNs on
X1-370 enumerate at 0 bytes and contain no inserted media. Therefore no
separate dedicated backup medium is currently available. No medium has been
selected or written to. The Seagate remains unmounted.

A final read-only physical recheck on 2026-12-03 18:56 EST confirmed
`ownerAuthSet=0`, `endorsementAuthSet=0`, `lockoutAuthSet=1`, `inLockout=0`,
zero transient handles, and the same five pre-existing NV handles. The owner
credential directory and witness systemd unit remain absent. The PVE installer
USB remains unmounted and unmodified. No TPM authorization or backup-media
writes have occurred; provisioning remains **HOLD**.

A second read-only check at 2026-12-03 19:25 EST, after the restore-hardening
changes, reconfirmed `ownerAuthSet=0`, `endorsementAuthSet=0`,
`lockoutAuthSet=1`, `inLockout=0`, zero transient handles, no owner-auth file,
and no witness service unit. The Seagate remained unmounted. X1-370's 57.8 GiB
`PVE` installer USB (`07215AB0E3154772`) remained unmounted and unmodified.
No TPM or backup-media writes occurred. The updated snapshot is preserved in
`artifacts/tpm/physical-preflight-deathstar-20261203.json`.

The `set` subcommand requires both an exact owner-change confirmation and an
explicit offline-backup confirmation. It refuses to run unless the hostname
is exactly `deathstar-XPS-8920`, the TPM manufacturer/firmware match the
physically qualified Intel TPM, `ownerAuthSet=0`, `lockoutAuthSet=1`,
`inLockout=0`, and the reserved NV range remains clear. It sets only the owner
authorization, explicitly supplies the old empty authorization through
`file:/dev/null`, and passes the new credential to `tpm2-tools` using its
`file:` password input. The credential bytes therefore do not appear in argv,
process listings, or shell history.

After the change, the script re-queries the TPM and requires `ownerAuthSet=1`.
It then proves the new credential by creating an ephemeral ECC primary under
the owner hierarchy through `/dev/tpmrm0`. The tool writes a short-lived
context file in a private `/run` directory and exits; the TPM resource manager
releases that client's transient object when the tool connection closes. The
script checks `handles-transient` before and after and requires no visible
transient handles. It deliberately does not pass an object context file to
`tpm2_flushcontext` (that command accepts a live handle or a session context,
not an object context file), and it never uses flush-all because that could
disturb another TPM client. The ceremony refuses `/dev/tpm0` and requires
`/dev/tpmrm0` for this cleanup contract. This was verified on the physical
Deathstar TPM while `ownerAuthSet=0`: an owner-hierarchy ECC primary was
created using the current empty authorization, its context file was written,
and a fresh `handles-transient` query plus `HR_LOADED` both returned empty/zero
after the tool disconnected. The temporary context directory was removed.
This validates resource-manager cleanup only; it does not set or verify a new
owner credential. The complete result is preserved in
`artifacts/tpm/physical-preflight-deathstar-20261203.json`.

The ceremony does not create a persistent object, modify lockout or
endorsement authorization, or touch NV. If the change command or later
verification is ambiguous, it reports HOLD and explicitly instructs the
operator to preserve the credential; it never attempts TPM clear/reset or an
automatic rollback.

The exact file-backed owner-auth transition was also exercised end-to-end on
an isolated `swtpm` instance: the simulator's lockout authorization was set
first, the owner authorization was changed from empty to a separate 32-byte
file-backed value, the old empty authorization was rejected, and the new
value successfully created an ECC primary. The direct simulator TCTI retained
a transient handle across process exit, so the test enumerated and flushed
that exact handle (not the saved context filename); a wrong new authorization
was then rejected. Lockout remained set without dictionary lockout, and no NV
or persistent objects were created. This simulator test validates the
`tpm2-tools` authorization semantics; it does not replace the physical
`/dev/tpmrm0` resource-manager cleanup check above. Results are preserved in
the evidence JSON under `software_tpm_owner_auth_integration`.

The bootstrap order matters because the TPM-anchored witness requires a
non-empty owner authorization and a separately provisioned TPM NV guard. The
first encrypted backup must therefore be created and restore-tested with the
explicit local-only qualification flag; it is not yet protected against
whole-disk rollback. After the owner-auth ceremony and separate witness
provisioning, anchor that exact first generation before treating the backup
history as rollback-protected.

The two-stage operator invocation is deliberately not executed by this PR:

```sh
sudo python3 scripts/set_graph_checkpoint_tpm_owner_auth.py generate \
  --confirm-create-owner-auth CREATE-ROOT-ONLY-OWNER-AUTH
# Mount the explicitly identified Seagate ext4 filesystem read-write only
# after operator approval, then create and restore-test its encrypted backup.
sudo python3 scripts/backup_graph_checkpoint_tpm_owner_auth.py backup \
  --directory /mnt/assistx-backup-audit-ro/assistx-witness-backup \
  --expected-device-serial Seagate_Ultra_Slim_MT_NA95EK0P-0:0 \
  --expected-filesystem-uuid 7d918e0b-d116-4349-9961-2250df6657b5 \
  --confirm-removable-backup ENCRYPT-OWNER-AUTH-TO-REMOVABLE-USB \
  --allow-local-only
# Unmount and physically disconnect the drive. Reconnect and mount it
# read-only, then verify the encrypted backup before changing the TPM.
sudo python3 scripts/backup_graph_checkpoint_tpm_owner_auth.py verify \
  --backup-file /mnt/assistx-backup-audit-ro/assistx-witness-backup/deathstar-owner-auth.gpg \
  --expected-device-serial Seagate_Ultra_Slim_MT_NA95EK0P-0:0 \
  --expected-filesystem-uuid 7d918e0b-d116-4349-9961-2250df6657b5 \
  --allow-local-only
sudo python3 scripts/set_graph_checkpoint_tpm_owner_auth.py set \
  --confirm-owner-auth-change SET-EMPTY-OWNER-AUTH-ON-DEATHSTAR \
  --confirm-offline-backup OFFLINE-BACKUP-VERIFIED
# Only after the independent TPM-guarded witness is provisioned, register
# the immutable scope, install its mTLS client config, then anchor generation 1.
sudo python3 scripts/backup_graph_checkpoint_tpm_owner_auth.py anchor \
  --backup-file /mnt/assistx-backup-audit-ro/assistx-witness-backup/deathstar-owner-auth.gpg \
  --expected-device-serial Seagate_Ultra_Slim_MT_NA95EK0P-0:0 \
  --expected-filesystem-uuid 7d918e0b-d116-4349-9961-2250df6657b5 \
  --witness-config /etc/assistx-witness/owner-auth-backup-witness.json \
  --confirm-witness-anchor ANCHOR-OWNER-AUTH-BACKUP-GENERATION
# Future verification and restoration require the TPM-anchored witness config.
sudo python3 scripts/backup_graph_checkpoint_tpm_owner_auth.py verify \
  --backup-file /mnt/assistx-backup-audit-ro/assistx-witness-backup/deathstar-owner-auth.gpg \
  --expected-device-serial Seagate_Ultra_Slim_MT_NA95EK0P-0:0 \
  --expected-filesystem-uuid 7d918e0b-d116-4349-9961-2250df6657b5 \
  --witness-config /etc/assistx-witness/owner-auth-backup-witness.json
# If the local owner-auth file is later lost, restore it without overwriting.
sudo python3 scripts/backup_graph_checkpoint_tpm_owner_auth.py restore \
  --backup-file /mnt/assistx-backup-audit-ro/assistx-witness-backup/deathstar-owner-auth.gpg \
  --expected-device-serial Seagate_Ultra_Slim_MT_NA95EK0P-0:0 \
  --expected-filesystem-uuid 7d918e0b-d116-4349-9961-2250df6657b5 \
  --confirm-restore-owner-auth RESTORE-OWNER-AUTH-FROM-ENCRYPTED-BACKUP \
  --witness-config /etc/assistx-witness/owner-auth-backup-witness.json
```

No owner credential has been generated and no TPM hierarchy authorization has
been changed. The explicit confirmation tokens are safety interlocks, not a
substitute for reviewing the backup and accepting the consequences of losing
the owner credential.

`scripts/provision_graph_checkpoint_tpm_extend.py` requires root, a root-owned
private owner-auth file, a service-owned private index-auth file, an index in
the dedicated range, and an exact numeric `--confirm-index` match. Immediately
before any NV write, it repeats all five read-only GetCapability queries and
refuses unless TPM 2.0, SHA-256, required NV commands, digest capacity, a clear
reserved range, `ownerAuthSet=1`, `lockoutAuthSet=1`, and `inLockout=0` are all
verified. This prevents accidentally attempting NV definition with the
currently empty owner hierarchy authorization.

After those gates, it uses `NV_DefineSpace` followed by a single genesis
`NV_Extend` and verifies the readback. It has no clear/undefine/reuse path. If
definition succeeds but the genesis extension or readback is interrupted,
treat the index as occupied and HOLD; do not clear it or retry against an
assumed-empty index. Provisioning still requires explicit operator approval
after owner-auth custody review and deliberate setting of a non-empty owner
authorization.

Outstanding gates:

1. Complete the read-only physical GetCapability preflight on X1-370. The
   device nodes exist (`/dev/tpmrm0` and `/dev/tpm0`, mode `0660`, owner
   `nobody:nogroup`) and `scott` belongs to `nogroup`, but the Fleet Commander
   execution context is constrained (`NoNewPrivs=1`, `CapEff=0`, LSM
   `unprivileged_userns`). The read-only preflight returned
   `TPM device open denied: Permission denied`; `sudo -n` cannot elevate in
   this context. `tpm2_getcap`/`tpm2-tools` are unavailable in the Fleet
   Commander execution context; this does not establish the host's package
   state. No GetCapability command was issued. Do not weaken the no-new-
   privileges boundary to bypass this result. Run the preflight from an
   approved host/root context after checking tooling there and qualifying
   device access. Deathstar has
   passed, with its full report preserved in the repository.
2. Review and explicitly execute the two-stage Deathstar owner-auth ceremony
   only after the 32-byte credential has an independently restore-tested
   offline backup. The ceremony verifies the owner credential with a transient
   primary. Establish the separate service-owned index-auth secret. The owner
   hierarchy change and subsequent NV provisioning both require explicit
   operator approval. Never touch the already-set lockout authorization.
3. Install and qualify the production witness service on Deathstar, preserving
   its `graph-witness` plus `tss` access boundary. The production service
   remains uninstalled.
4. Register the exact checkpoint identity and verify the broker refusal key
   custody and witness public-key pin out of band.
5. Run actual power-loss and NAS interruption qualification.
6. Verify model artifact provenance against the live runtime projection.

Until those gates pass, the code remains review-only. No production inference,
Neo4j, retention, or service deployment is authorized by this implementation.