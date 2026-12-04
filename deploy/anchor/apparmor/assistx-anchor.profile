#include <tunables/global>

profile assistx-anchor flags=(attach_disconnected,mediate_deleted) {
  #include <abstractions/base>

  # Python runtime and the immutable application installation.
  /opt/assistx/auto-assist/venv/bin/python rix,
  /{usr/,}bin/python3* rix,
  /opt/assistx/auto-assist/venv/** r,
  /opt/assistx/auto-assist/src/** r,

  # Only the TPM2 tools used by the adapter; children inherit this profile.
  /{usr/,}bin/tpm2_createek rix,
  /{usr/,}bin/tpm2_nvreadpublic rix,
  /{usr/,}bin/tpm2_nvread rix,
  /{usr/,}bin/tpm2_nvincrement rix,
  /{usr/,}bin/tpm2_nvextend rix,
  /{usr/,}sbin/tpm2_createek rix,
  /{usr/,}sbin/tpm2_nvreadpublic rix,
  /{usr/,}sbin/tpm2_nvread rix,
  /{usr/,}sbin/tpm2_nvincrement rix,
  /{usr/,}sbin/tpm2_nvextend rix,

  # Root-managed, read-only trust configuration.
  /etc/assistx-anchor/ r,
  /etc/assistx-anchor/anchor.json r,
  /etc/ssl/** r,
  /etc/tpm2-tss/** r,
  deny /etc/assistx-anchor/** w,

  # Service-owned anchor state. Directory mutation is needed for SQLite WAL,
  # atomic staging and the TPM lock; only the DB/lock names are writable.
  /var/lib/assistx-anchor/ rw,
  owner /var/lib/assistx-anchor/anchor.sqlite3* rwk,
  owner /var/lib/assistx-anchor/.anchor.sqlite3.* rwk,
  /var/lib/assistx-anchor/private/ r,
  /var/lib/assistx-anchor/private/** r,
  deny /var/lib/assistx-anchor/private/** w,

  # Temporary public-key/NV-read output only, in process-owned private dirs.
  owner /tmp/assistx-tpm-*/ rw,
  owner /tmp/assistx-tpm-*/** rwk,

  # The resource manager is the only TPM node this service may open.
  /dev/tpmrm0 rw,
  deny /dev/tpm0 rw,

  # systemd passes the listening Unix socket as fd 3. No IP networking is
  # permitted; systemd also applies RestrictAddressFamilies=AF_UNIX.
  unix (accept, send, receive) type=stream,
}
