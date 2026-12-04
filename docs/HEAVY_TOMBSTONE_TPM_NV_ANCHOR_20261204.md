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
`SHA256(previous_accumulator || anchor_receipt_digest_bytes)`. The initial NV
extend value is the all-zero SHA-256 digest. The TPM counter and extend index
must be on the same TPM and use the same owner authorization domain.

The numeric counter alone is not enough: two different signed histories can
have the same sequence. The extend accumulator closes that same-sequence fork
and digest-substitution gap.

## State interpretation

- Counter `n` and extend state equal to the recomputed signed-history prefix `n`:
  normal.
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
allowlist, never invokes a shell, and pins both adapters to the same device TCTI.
The code never defines, undefines, writes, or clears an NV index.

The service wiring is:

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
)
app = create_anchor_app(guarded_store, authorize_request=authorize_mtls_client)
```

The example handles are illustrative and must not be used without checking the
TPM's complete NV inventory and reserving two collision-free handles.

## Explicit provisioning procedure — not executed

The adapter intentionally does not provision the TPM. Run the read-only
`scripts/heavy-tombstone-tpm-enrollment-preflight.py` first, supplying both
candidate handles and the private owner-authorization file. `--mode reserve`
requires both handles to be absent; `--mode verify` checks public metadata but
still requires authenticated NV value readback. The preflight never writes to
the TPM and never grants production authorization. After an administrator has
approved two free owner NV handles and established the private owner auth file
under `/var/lib/assistx-anchor/private` (owned by the dedicated anchor service
identity, directory mode `0700`, file mode `0600`), the operator procedure is:

1. Verify the TPM identity and the complete `tpm2_nvreadpublic` inventory.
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

5. Read both public definitions and values back. The counter must be zero and
   the extend value must be 32 zero bytes.
6. Pin both handles in service configuration and restrict device access to the
   dedicated anchor service identity.
7. Re-run preflight with `--mode verify` and confirm both public definitions.
8. Separately perform authenticated reads to prove the counter is zero and the
   extend value is 32 zero bytes. Public metadata alone is not enough.
9. Enroll the anchor at witness/anchor genesis sequence zero. Do not attach new
   zero-valued TPM indices to an already advanced anchor history.

Do not use `tpm2_clear`, `tpm2_nvundefine`, or an NV redefine as a recovery
mechanism. Replacing the TPM or either NV index is a new trust enrollment and
requires independently verified anchor-history migration and explicit
authorization.

## X1-370 hardware qualification status

Read-only host inspection found a TPM 2.0 device (`/dev/tpm0`, `/dev/tpmrm0`,
`tpm_crb`) and SHA-256 PCR sysfs entries. The system package is not installed. I downloaded the Ubuntu `tpm2-tools`
5.7 package into a temporary user-owned directory, extracted it without system
installation, and verified its dynamic dependencies. A real read-only
`tpm2_nvreadpublic` attempt using `TPM2TOOLS_TCTI=device:/dev/tpmrm0` reached
the device TCTI but failed opening `/dev/tpmrm0` with `Permission denied`.
Noninteractive sudo is unavailable. No NV inventory was read, no NV handle was
selected, and no NV index was defined or modified.

The focused tests use deterministic fake TPM command runners. They qualify
public-index validation, read-only inventory parsing, handle collision checks,
auth-file custody, exact widths and algorithms, increment/extend ordering,
ambiguous command-response recovery, interrupted anchor/TPM commit, stale
backup detection, and same-sequence fork detection. They do not constitute live
TPM qualification.

For live qualification, install the distro-supported `tpm2-tools`, grant the
anchor service least-privilege access to `/dev/tpmrm0` through the host's device
policy, provision two approved indices, and run a read-only inventory/readback
before enabling the guard. Do not use world-writable device permissions.

## Security boundary

The TPM indices protect against rollback of the anchor database after an
acknowledged commit and bind the exact signed history. They do not by themselves
protect against a compromised service that can both authorize arbitrary new
anchor signatures and advance both TPM indices. Keep the anchor signing key,
service authorization, TPM owner authorization, and database backup custody in
separate controls. A coordinated replacement of the physical TPM and all
external anchor backups still requires independent recovery evidence and
operator authorization.

Production retention remains HOLD. This module changes no production database,
NAS data, retention setting, or garbage-collection path.


## Enrollment preflight execution — 2026-12-04

The new CLI was executed against the actual X1-370 `/dev/tpmrm0` device using
the user-extracted tpm2-tools 5.7 binary. It returned a machine-readable HOLD
with `tpm_inventory_or_configuration_unavailable`, exit code 2,
`nv_indices_modified=false`, and `production_enablement_authorized=false`. The
underlying device remains inaccessible to the current Fleet Commander identity.
The temporary auth-custody marker was non-secret and was removed after the
probe. No TPM write command was invoked.
