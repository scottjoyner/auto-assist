# TPM-backed monotonic anchor service deployment slice

These are deployment templates, not an installation. Nothing in this directory
has been copied into `/etc`, `/usr/lib`, `/run`, or `/var/lib` on the live host.

## Security layout

- Static `assistx-anchor` service account owns the anchor DB, signing key and
  TPM owner-auth file. The signing key and auth file stay in a `0700` private
  directory and are `0600` single-link regular files.
- `assistx-tpm` is a separate supplementary group. The udev rule grants it
  `0660` access to **only** `/dev/tpmrm0`; it does not grant access to `/dev/tpm0`
  and never makes a TPM node world-writable.
- systemd applies `DevicePolicy=closed`, `DeviceAllow=/dev/tpmrm0 rw`,
  `PrivateDevices=no`, `NoNewPrivileges=yes`, `ProtectSystem=strict`,
  `ProtectHome=yes`, and an AF_UNIX-only network namespace policy.
- systemd socket activation creates a `0660` Unix socket owned by
  `assistx-anchor:assistx-anchor-proxy`. Add the reverse-proxy account (for
  example `www-data`) to `assistx-anchor-proxy`; do not expose the Python server
  on a TCP listener.
- The dedicated AppArmor profile allows the service Python runtime and only the
  five TPM tools used by the adapter, restricts writes to anchor state/temp
  paths, keeps the private key/auth directory read-only, allows `/dev/tpmrm0`,
  and explicitly denies `/dev/tpm0`. It permits AF_UNIX stream acceptance only;
  systemd independently denies IP address families.
- Nginx terminates mTLS, requires a client certificate, and overwrites both
  identity headers. The app independently parses the forwarded certificate
  and compares its SHA-256 fingerprint with the root-managed pin. The app also
  rejects any ASGI request that has an IP peer instead of a Unix-socket peer.
- `/etc/assistx-anchor/anchor.json` is root-owned, group-readable by the service,
  mode `0640`, and read-only to the unit. It contains public pins and file paths,
  not private key or TPM owner-auth material.
- The service refuses to create an anchor DB, define NV indices, clear TPM
  state, or auto-enroll a replacement TPM. The anchor DB and all key material
  must already be independently provisioned.
- The service derives the standard transient TPM Endorsement Key (EK) public
  key at startup and compares its SubjectPublicKeyInfo SHA-256 with a
  root-managed pin. It requires tpm2-tools 5.7+ and uses both `-R` and
  `TPM2TOOLS_AUTOFLUSH=yes`; it does not create a persistent handle or touch NV.
  The initial fingerprint still must be independently verified against the
  platform's EK certificate/hardware inventory before it is pinned. The
  nonzero NV genesis digest remains a separate rollback-continuity pin.

## Advancement authorization

`tpm_advancement_authorized` in the root-owned JSON config is deliberately
`false` in the example. With this value false, ordinary reads may succeed only
when the TPM already matches the signed anchor history. Interrupted recovery
that would increment or extend an NV index fails closed, and compare-and-swap is
rejected **before** the SQLite anchor is advanced. Set it to `true` only after
explicit operator approval of the exact TPM enrollment and advancement policy.
The service account cannot edit this file.

## Install outline — requires administrator action; not executed

1. Review this directory and the TPM enrollment runbook. Confirm the physical
   anchor host is independent of the witness database's administrator/storage
   failure domain.
2. Install the application and its pinned virtual environment under
   `/opt/assistx/auto-assist`; ensure the module and dependencies are present.
3. Install the sysusers, tmpfiles, udev, socket and service templates into their
   corresponding system directories. Run `systemd-sysusers`, then
   `systemd-tmpfiles --create`, reload udev rules, and trigger only the `tpmrm`
   subsystem. Inspect the resulting `/dev/tpmrm0` owner/group/mode before any
   service start.
4. Install the AppArmor profile as `/etc/apparmor.d/assistx-anchor` and load it
   with `apparmor_parser -r /etc/apparmor.d/assistx-anchor` before starting the
   service. The unit explicitly selects this profile and fails closed if it is
   unavailable. It permits `/dev/tpmrm0` but denies `/dev/tpm0`.
5. Add the reverse-proxy account to `assistx-anchor-proxy`, then restart the
   proxy. Install and review the Nginx server block, TLS server certificate and
   a dedicated client CA that issues only the intended witness client identity.
6. Create `/etc/assistx-anchor/anchor.json` as `root:assistx-anchor` mode `0640`.
   Run the preflight in `identify` mode, verify its EK SPKI SHA-256 against the
   manufacturer EK certificate or independent hardware inventory, then pin
   that value in config. Replace every other placeholder with independently
   verified values. Keep `tpm_advancement_authorized` false.
7. Provision the service-owned private key and owner-auth files in
   `/var/lib/assistx-anchor/private` with mode `0600`; verify the parent is
   `assistx-anchor:assistx-anchor` mode `0700`. Do not put the TPM owner auth in
   environment variables, command-line arguments, backups, or logs.
8. Complete the read-only TPM inventory and authenticated initial-value
   preflight. Confirm the pinned nonzero genesis digest and the approved
   counter/extend handles. Do not enable service advancement merely because the
   preflight passes.
9. Enable `assistx-anchor.socket` only after the config, database, keys, TLS
   boundary, AppArmor profile and udev result have been independently reviewed.
   Confirm the backend socket is absent from all TCP listeners and is
   accessible only to the proxy group.
10. Keep advancement disabled. `tpm_advancement_authorized=true` is an ongoing
    policy grant: it allows future CAS and crash-recovery paths to increment or
    extend TPM NV without a separate prompt for each operation. Do not set it
    true until the operator explicitly approves that ongoing policy. This slice
    does not implement per-operation signed approval receipts. Production
    retention remains HOLD.

The current X1-370 device reports `/dev/tpmrm0` as `0660 nobody:nogroup`, and
its ACL grants read/write to that group; the Fleet Commander process is already
a member of `nogroup`, yet an actual `O_RDWR` open of both `/dev/tpm0` and
`/dev/tpmrm0` still fails with `EACCES`. The process runs under AppArmor
`unprivileged_userns (enforce)` and the `openai-mcp-desktop-commander.service`
user cgroup. Kernel audit output showed AppArmor capability denials but no
TPM-device-specific denial, so the exact cause is not yet isolated. A udev
ownership change alone must not be assumed to fix this; the eventual host
service must pass its own device-open and TPM identity checks. Sysfs reports
TPM 2.0, `tpm_crb`, and ACPI `MSFT0101`; this is not a unique EK identity. No
host group membership, udev rule, device permission, systemd unit, proxy
config, file ownership, TPM NV state, or production retention setting was
changed by this slice.
