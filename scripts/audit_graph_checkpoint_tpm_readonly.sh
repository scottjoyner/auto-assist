#!/usr/bin/env bash
# Read-only TPM 2.0 discovery. Never defines, writes, extends, clears, or undefines NV.
set -u

# Never resolve privileged TPM tools from a caller-controlled PATH.
PATH=/usr/sbin:/usr/bin:/sbin:/bin
export PATH
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_src="$script_dir/../src"

status=PASS
selected_device=none
sys_tpm=/sys/class/tpm/tpm0
driver=unknown
acpi_id=unknown

printf '%s\n' '=== GRAPH CHECKPOINT TPM 2.0 READ-ONLY AUDIT ==='
printf 'host: '; hostname
printf 'kernel: '; uname -r
printf 'identity: '; id

if [[ -r "$sys_tpm/tpm_version_major" ]]; then
    version=$(cat "$sys_tpm/tpm_version_major")
    driver=$(basename "$(readlink -f "$sys_tpm/device/driver" 2>/dev/null || true)")
    acpi_id=$(basename "$(readlink -f "$sys_tpm/device" 2>/dev/null || true)")
    printf 'tpm_version_major: %s\n' "$version"
    printf 'kernel_driver: %s\n' "$driver"
    printf 'acpi_device: %s\n' "$acpi_id"
    if [[ "$version" != "2" ]]; then
        echo 'HOLD: kernel TPM device is not TPM 2.0'
        status=HOLD
    fi
else
    echo 'HOLD: /sys/class/tpm/tpm0 does not expose a TPM version'
    status=HOLD
fi

printf '\n%s\n' '=== DEVICE NODES ==='
for dev in /dev/tpmrm0 /dev/tpm0; do
    if [[ -e "$dev" ]]; then
        stat -c '%n type=%F major=%t minor=%T mode=%a owner=%U group=%G' "$dev" 2>&1 || true
        if python3 - "$dev" <<'PY'
import os
import sys
try:
    fd = os.open(sys.argv[1], os.O_RDWR | os.O_CLOEXEC | os.O_NONBLOCK)
except OSError as exc:
    print(f"open=DENIED errno={exc.errno} reason={exc.strerror}")
    raise SystemExit(1)
else:
    os.close(fd)
    print("open=PASS (no TPM command issued)")
PY
        then
            if [[ "$selected_device" == none ]]; then selected_device="$dev"; fi
        fi
    else
        printf '%s: absent\n' "$dev"
    fi
done

printf '\n%s\n' '=== READ-ONLY SHA-256 PCR BANK ==='
if [[ -d "$sys_tpm/pcr-sha256" ]]; then
    if python3 - "$sys_tpm/pcr-sha256" <<'PY'
from pathlib import Path
import sys
root = Path(sys.argv[1])
values = []
for path in sorted(root.iterdir(), key=lambda p: int(p.name) if p.name.isdigit() else 1 << 30):
    if not path.name.isdigit():
        continue
    try:
        raw = path.read_text().strip()
    except OSError as exc:
        print(f"{path.name}: unreadable ({exc})")
        raise SystemExit(1)
    if len(raw) != 64 or any(c not in "0123456789abcdefABCDEF" for c in raw):
        print(f"{path.name}: malformed PCR digest")
        raise SystemExit(1)
    values.append(bytes.fromhex(raw))
print(f"sha256_pcr_entries={len(values)}")
print(f"sha256_pcr_nonzero={sum(v != bytes(32) for v in values)}")
print("pcr_reads=read-only sysfs; no PCR extend performed")
if len(values) != 24:
    raise SystemExit(1)
PY
    then
        :
    else
        status=HOLD
    fi
else
    echo 'SHA-256 PCR bank is not exposed through sysfs'
    status=HOLD
fi

printf '\n%s\n' '=== TPM TOOLING ==='
tool_path=$(command -v tpm2_getcap 2>/dev/null || true)
if [[ -n "$tool_path" ]]; then
    if trusted_tool_path=$(/usr/bin/python3 - "$repo_src" "$tool_path" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from assistx.tpm_tool_custody import resolve_tpm_tool
print(resolve_tpm_tool(sys.argv[2], label="tpm2_getcap"))
PY
    ); then
        tool_path=$trusted_tool_path
        printf 'tpm2_getcap: %s (trusted resolved path)\n' "$tool_path"
    else
        echo 'HOLD: tpm2_getcap executable custody rejected'
        tool_path=
        status=HOLD
    fi
else
    echo 'tpm2_getcap: missing'
    status=HOLD
fi
if [[ "$selected_device" != none && -n "$tool_path" ]]; then
    for capability in properties-fixed properties-variable pcrs handles-nv-index; do
        printf '\n--- tpm2_getcap %s (read-only) ---\n' "$capability"
        if ! timeout 10s env TPM2TOOLS_TCTI="device:$selected_device" \
            "$tool_path" "$capability"; then
            echo "HOLD: read-only capability query failed: $capability"
            status=HOLD
            break
        fi
    done
else
    echo 'TPM GetCapability commands not issued: trusted tool or device access unavailable'
fi

printf '\n%s\n' '=== PROVISIONING SAFETY ==='
echo 'NV index define/write/extend/clear/undefine commands issued: NO'
printf 'selected_device: %s\n' "$selected_device"
printf 'AUDIT_STATUS: %s\n' "$status"
[[ "$status" == PASS ]]
