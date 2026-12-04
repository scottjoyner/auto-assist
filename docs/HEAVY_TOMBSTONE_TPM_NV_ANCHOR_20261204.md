# TPM NV monotonic and digest anchor — 2026-12-04

## Purpose

PR #682 adds a separately administered signed anchor history. This slice binds
that history to two TPM 2.0 NV indices so an older SQLite backup or a valid
same-sequence fork cannot silently replace the anchor head.

The TPM stores two complementary values:

1. An 8-byte NV counter containing the accepted anchor sequence.
2. A 32-byte SHA-256 NV extend accumulator binding the exact signed anchor
   receipt digests in order.

For every signed anchor receipt after genesis, the extend accumulator evolves as
`SHA256(previous_accumulator || anchor_receipt_digest_bytes)`. Before anchor
genesis, the NV extend index is seeded exactly once with a fresh 32-byte random
enrollment nonce. The TPM computes `SHA256(32_zero_bytes || nonce)`; that
nonzero result is pinned in protected service configuration outside the
rollbackable SQLite database. The nonce is discarded and must not enter ordinary
backups. The TPM counter remains zero at anchor genesis. Both indices must be on
the same TPM and use the same owner authorization domain.

This nonzero genesis pin is essential: a replacement TPM with newly defined,
empty NV indices starts with a zero extend value and cannot silently replay the
local signed history. It will fail closed until an operator performs an
explicit, independently authorized trust re-enrollment.

The numeric counter alone is not enough: two different signed histories can
have the same sequence. The extend accumulator closes that same-sequence fork
and digest-substitution gap.

## State interpretation

- Counter `n` and extend state equal to the recomputed signed-history prefix
  `n`, starting from the separately pinned nonzero genesis digest: normal.
- Extend state is at prefix `n`, counter is `n-1`: recover the counter. This is
  the crash window after TPM extend but before TPM increment.
- Both TPM values are behind the verified signed database head: replay the
  missing signed anchor receipts into TPM, one by one.
- Counter is ahead of the extend prefix, extend state matches no prefix, or the
  TPM digest differs from the signed history: hard HOLD.
- The TPM digest matches an older prefix but the database head is newer: safe
  forward recovery, subject to the configured bounded gap.
- The database is rolled back to an older head or replaced by a different
  same-sequence branch: hard HOLD. Never redefine or reset either NV index.

## Commit ordering and crash recovery

`TPMGuardedMonotonicAnchor` wraps `SQLiteMonotonicAnchorStore` and serializes
service operations with a process-shared `flock` plus an in-process lock.

1. Verify the complete signed anchor history and calculate every expected TPM
   extend prefix.
2. Read both TPM indices and re-read the signed database head to reject a
   changing snapshot.
3. Commit the next signed anchor receipt to SQLite using FULL synchronous mode
   and fsync the database and parent directory.
4. Extend the TPM digest index with the new signed anchor receipt digest.
5. Read the extend value back and verify the exact expected SHA-256 state.
6. Increment the TPM counter and read it back.
7. Acknowledge the CAS only after both TPM values match the signed history.

The digest extend is intentionally performed before the numeric increment.
If the service crashes after step 4 but before step 6, the next request sees
`extend_sequence = counter_sequence + 1` and completes the counter increment.
If it crashes after the SQLite commit but before step 4, both TPM values remain
at the prior prefix and the next request replays the missing receipt.

If either TPM command returns an ambiguous transport error, the guard reads the
index before deciding whether the operation landed. It never blindly retries
an increment or extend. Unexpected jumps or a nonmatching digest fail closed.

## TPM adapters

`TPMNVMonotonicCounter` uses:

- `tpm2_nvreadpublic` to verify an 8-byte owner-readable/owner-writable counter.
- `tpm2_nvread` to read the unsigned 8-byte counter.
- `tpm2_nvincrement` to advance it by exactly one.

`TPMNVExtendAccumulator` uses:

- `tpm2_nvreadpublic` to verify a 32-byte owner-readable/owner-writable NV
  extend index with SHA-256 name algorithm.
- `tpm2_nvread` to read the current 32-byte extend value.
- `tpm2_nvextend` to extend the index with one 32-byte anchor receipt digest.

Both adapters use tpm2-tools' `file:` owner-authorization syntax, so the secret
itself is never placed in process arguments. The example auth file lives in a
service-owned `0700` directory with an owner-only `0600` file; run the preflight
as the eventual anchor service identity so the custody check evaluates the same
UID that will execute the service. The command runner has an explicit
allowlist, resolves installed tools only from a fixed system PATH (not the
calling process PATH), never invokes a shell, and pins both adapters to the
same device TCTI.
The code never defines, undefines, writes, or clears an NV index.

The service wiring is (the genesis digest is loaded from root-managed service
configuration, not from the SQLite database):

```python
runner = TPM2ToolsCommandRunner(tcti="device:/dev/tpmrm0")
counter = TPMNVMonotonicCounter(
    nv_index=0x01500042,  # example only; reserve after full inventory
    owner_auth_file="/var/lib/assistx-anchor/private/tpm-owner.auth",
    runner=runner,
)
accumulator = TPMNVExtendAccumulator(
    nv_index=0x01500043,  # example only; reserve after full inventory
    owner_auth_file="/var/lib/assistx-anchor/private/tpm-owner.auth",
    runner=runner,
)
guarded_store = TPMGuardedMonotonicAnchor(
    anchor_store,
    counter=counter,
    digest_accumulator=accumulator,
    genesis_extend_value=bytes.fromhex(ANCHOR_TPM_GENESIS_EXTEND_SHA256),
)
app = create_anchor_app(guarded_store, authorize_request=authorize_mtls_client)
```

The example handles are illustrative and must not be used without checking the
TPM's complete NV inventory and reserving two collision-free handles.

## Explicit provisioning procedure — not executed

The adapter intentionally does not provision the TPM. Run the read-only
`scripts/heavy-tombstone-tpm-enrollment-preflight.py` first, supplying both
candidate handles and the private owner-authorization file. `--mode reserve`
requires both handles to be absent; `--mode verify` checks public metadata,
owner-auth custody, authenticated counter/extend reads, a zero counter, and an
extend value matching `--expected-extend-genesis-sha256`. Example verification:

```sh
python3 scripts/heavy-tombstone-tpm-enrollment-preflight.py \
  --counter-index 0x01500042 \
  --extend-index 0x01500043 \
  --owner-auth-file /var/lib/assistx-anchor/private/tpm-owner.auth \
  --mode verify \
  --expected-extend-genesis-sha256 "$GENESIS_SHA256"
```

The preflight never writes to the TPM and never grants production authorization. After an administrator has
approved two free owner NV handles and established the private owner auth file
under `/var/lib/assistx-anchor/private` (owned by the dedicated anchor service
identity, directory mode `0700`, file mode `0600`), the operator procedure is:

```sh
export TPM2TOOLS_TCTI=device:/dev/tpmrm0
```

1. Verify the intended host and TPM device against independent hardware
   inventory, then inspect the complete `tpm2_nvreadpublic` inventory. This
   software pins the one-time NV genesis state; it does not derive a unique EK
   public-key fingerprint.
2. Confirm both handles are absent and not reserved by firmware, the OS,
   another service, or a previous enrollment.
3. Define one 8-byte owner-readable/owner-writable counter:

   ```sh
   tpm2_nvdefine --hierarchy o \
     --hierarchy-auth file:/var/lib/assistx-anchor/private/tpm-owner.auth \
     --size 8 --hash-algorithm sha256 \
     --attributes 'ownerread|ownerwrite|nt=counter' \
     0x01XXXXXX
   ```

4. Define one 32-byte SHA-256 owner-readable/owner-writable extend index:

   ```sh
   tpm2_nvdefine --hierarchy o \
     --hierarchy-auth file:/var/lib/assistx-anchor/private/tpm-owner.auth \
     --size 32 --hash-algorithm sha256 \
     --attributes 'ownerread|ownerwrite|nt=extend' \
     0x01YYYYYY
   ```

5. Create a one-time nonce on volatile storage and extend the NV extend index
   exactly once. The nonce must be 32 cryptographically random bytes and must
   not be copied into ordinary backups:

   ```sh
   set -euo pipefail
   umask 077
   dd if=/dev/urandom of=/run/assistx-tpm-genesis.nonce bs=32 count=1 status=none
   tpm2_nvextend --hierarchy o \
     --auth file:/var/lib/assistx-anchor/private/tpm-owner.auth \
     --input /run/assistx-tpm-genesis.nonce 0x01YYYYYY
   GENESIS_SHA256=$(python3 -c 'import hashlib,pathlib; n=pathlib.Path("/run/assistx-tpm-genesis.nonce").read_bytes(); print(hashlib.sha256(bytes(32)+n).hexdigest())')
   rm -f /run/assistx-tpm-genesis.nonce
   ```

6. Pin `GENESIS_SHA256` in protected, root-managed service configuration
   outside the SQLite anchor database. The service may read the digest but must
   not be able to rewrite its trust pin. Keep the digest; do not retain or back
   up the nonce.
7. Pin both handles in service configuration and restrict device access to the
   dedicated anchor service identity.
8. Run preflight with `--mode verify` and
   `--expected-extend-genesis-sha256 "$GENESIS_SHA256"`. It must authenticate
   both NV reads, observe counter zero, and match the seeded extend digest.
9. Enroll the anchor at witness/anchor genesis sequence zero. Never attach an
   empty or newly defined TPM to an already advanced anchor history.

Do not use `tpm2_clear`, `tpm2_nvundefine`, or an NV redefine as a recovery
mechanism. Replacing the TPM or either NV index is a new trust enrollment and
requires independently verified anchor-history migration and explicit
authorization.

## X1-370 hardware qualification status

Read-only host inspection found a TPM 2.0 device (`/dev/tpm0`, `/dev/tpmrm0`,
`tpm_crb`) and SHA-256 PCR sysfs entries. Sysfs reports ACPI `MSFT0101`, which
is not a unique physical TPM identity. The device nodes are `0660
nobody:nogroup` with group read/write ACL, and the Fleet Commander process is
already in `nogroup`, but `O_RDWR` open still fails with `EACCES`. The process
runs under AppArmor `unprivileged_userns (enforce)` and the
`openai-mcp-desktop-commander.service` user cgroup; kernel audit showed AppArmor
capability denials but no TPM-node-specific denial, so the exact cause remains
unresolved. A udev group change alone is not yet proven sufficient. The system package is not installed. I downloaded the Ubuntu `tpm2-tools`
5.7 package into a temporary user-owned directory, extracted it without system
installation, and verified its dynamic dependencies. A real read-only
`tpm2_nvreadpublic` attempt using `TPM2TOOLS_TCTI=device:/dev/tpmrm0` reached
the device TCTI but failed opening `/dev/tpmrm0` with `Permission denied`.
Noninteractive sudo is unavailable. No NV inventory was read, no NV handle was
selected, and no NV index was defined or modified.

The focused tests use deterministic fake TPM command runners. They qualify
public-index validation, read-only inventory parsing, handle collision checks,
auth-file custody, nonzero genesis pin enforcement, authenticated initial-value
readback, replacement-TPM refusal, exact widths and algorithms, increment/extend ordering,
ambiguous command-response recovery, interrupted anchor/TPM commit, stale
backup detection, and same-sequence fork detection. They do not constitute live
TPM qualification.

For live qualification, install the distro-supported `tpm2-tools`, grant the
anchor service least-privilege access to `/dev/tpmrm0` through the host's device
policy, provision two approved indices, and run a read-only inventory/readback
before enabling the guard. Do not use world-writable device permissions.

## Security boundary

The TPM indices protect against rollback of the anchor database after an
acknowledged commit and bind the exact signed history. The one-time nonzero
extend genesis prevents an empty replacement TPM from silently replaying the
local database. It is a rollback-continuity pin, separate from the TPM's unique
Endorsement Key (EK) public-key identity. The TPM indices do not by themselves protect against a
compromised service that can authorize arbitrary new anchor signatures and
advance both TPM indices. Keep the anchor signing key,
service authorization, TPM owner authorization, and database backup custody in
separate controls. A coordinated replacement of the physical TPM and all
external anchor backups still requires independent recovery evidence and
operator authorization.

Production retention remains HOLD. This module changes no production database,
NAS data, retention setting, or garbage-collection path.


## Enrollment preflight execution — 2026-12-04

The new CLI was executed against the actual X1-370 `/dev/tpmrm0` device using
the user-extracted tpm2-tools 5.7 binary in `reserve` mode. It returned a machine-readable HOLD
with `tpm_inventory_or_configuration_unavailable`, exit code 2,
`nv_indices_modified=false`, and `production_enablement_authorized=false`. The
underlying device remains inaccessible to the current Fleet Commander identity.
The temporary auth-custody marker was non-secret and was removed after the
probe. No TPM write command was invoked. This hardware probe predates the EK
identity mode added below; the updated `tpm2_createek` identity derivation has
not been executed against the physical TPM because the device still returns
`EACCES` to Fleet Commander.


## Explicit advancement authorization and service boundary — 2026-12-04

The TPM guard now requires an explicit `authorize_tpm_advance` callback before
any persistent counter increment or digest extend. It checks this gate before
each irreversible TPM operation. A compare-and-swap also checks authorization
before committing the new SQLite anchor receipt, so a denied operation cannot
leave the anchor DB ahead of the TPM. Read/recovery paths that would need to
complete an interrupted TPM operation fail closed while authorization is off.

The dedicated service template in `deploy/anchor/` keeps
`tpm_advancement_authorized=false` by default in root-managed configuration.
The service can serve reads only while the TPM already matches the signed
history; it will refuse a recovery requiring TPM advancement and reject new
CAS writes until an administrator explicitly authorizes advancement. The
boolean is an ongoing policy grant, not a one-shot token: setting it true
allows future CAS and crash-recovery paths to advance TPM NV without a separate
prompt for each operation. It must remain false until that ongoing policy is
explicitly approved. This slice does not implement per-operation signed
approval receipts. The service performs a startup `read_latest()` check before
opening its socket, using the same gate. The service account cannot modify the
root-managed config.

The service is socket-activated over a permissioned Unix-domain socket. Nginx
terminates mTLS, overwrites the client-certificate headers, and the app verifies
the exact pinned leaf-certificate SHA-256 fingerprint. The app rejects TCP/IP
ASGI peers, so the proxy must be the only account allowed to connect to the
Unix socket. The systemd unit uses a dedicated service account, supplementary
`assistx-tpm` group, `DevicePolicy=closed`, and an allow rule for only
`/dev/tpmrm0`; the udev rule does not grant access to `/dev/tpm0`.

These deployment files are templates only. No host group, udev rule, systemd
unit, proxy config, file ownership, device permission, TPM NV state, or
production retention setting was changed. The live device currently reports
`0660 nobody:nogroup`, and its existing permissions were left untouched.


## Independent TPM EK identity pin

The anchor service now derives the standard transient EK public key at startup
and compares the DER SubjectPublicKeyInfo SHA-256 with a root-managed
`tpm_ek_public_sha256` pin. The supported TCG-profile algorithms are RSA-2048
and ECC P-256. The runner invokes only `tpm2_createek -G <rsa|ecc> -R -u <private-temp-path>
-f pem`; it does not pass `-c` or any persistent handle. The command uses the
explicit `-R` autoflush flag (introduced in tpm2-tools 5.7) and the runner also
sets `TPM2TOOLS_AUTOFLUSH=yes`, so the transient primary object is flushed when
the utility exits. Older tpm2-tools fail closed because the exact `-R` argument
is required by the runner's command allowlist. No NV index or persistent handle is changed by identity
derivation.

First derive a candidate fingerprint for independent review:

```sh
python3 scripts/heavy-tombstone-tpm-enrollment-preflight.py \
  --mode identify --ek-algorithm rsa
```

The result is explicitly `EK_PUBLIC_KEY_DERIVED_REQUIRES_INDEPENDENT_PIN_REVIEW`;
it is not an enrollment approval. Verify the public key/fingerprint against
the platform's manufacturer EK certificate or another independent hardware
inventory record before placing the value in root-managed service config.
Then pass the reviewed pin to both reservation and verification preflights:

```sh
python3 scripts/heavy-tombstone-tpm-enrollment-preflight.py \
  --mode reserve \
  --counter-index 0x01500042 --extend-index 0x01500043 \
  --owner-auth-file /var/lib/assistx-anchor/private/tpm-owner.auth \
  --ek-algorithm rsa --expected-ek-public-sha256 "$EK_PUBLIC_SHA256"

python3 scripts/heavy-tombstone-tpm-enrollment-preflight.py \
  --mode verify \
  --counter-index 0x01500042 --extend-index 0x01500043 \
  --owner-auth-file /var/lib/assistx-anchor/private/tpm-owner.auth \
  --ek-algorithm rsa --expected-ek-public-sha256 "$EK_PUBLIC_SHA256" \
  --expected-extend-genesis-sha256 "$GENESIS_SHA256"
```

The service config stores `tpm_ek_algorithm` and `tpm_ek_public_sha256`; startup
checks the EK fingerprint before opening the anchor database or reading NV.
The EK fingerprint is not a substitute for validating the manufacturer
certificate chain during initial enrollment. The TPM endorsement primary seed
is unique to each TPM, and a standard EK public key is reproducibly derived
from it; see the [TCG EK Credential Profile](https://trustedcomputinggroup.org/resource/tcg-credential-profile-ek/)
and [`tpm2_createek` manual](https://tpm2-tools.readthedocs.io/en/stable/man/tpm2_createek.1/).
