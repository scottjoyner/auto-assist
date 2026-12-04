#!/usr/bin/env python3
"""Create one SHA-256 TPM NV Extend index with split owner/index custody."""
import argparse
import hashlib
import os
import pwd
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from preflight_graph_checkpoint_tpm_extend import (  # noqa: E402
    CAPABILITY_QUERIES,
    PreflightError,
    check_device_access,
    parse_capabilities,
    run_getcap,
)

from assistx.tpm_tool_custody import (  # noqa: E402
    TPMToolCustodyError,
    resolve_tpm_tool,
)

GENESIS_SEED = hashlib.sha256(
    b"assistx.graph-checkpoint-tpm-extend.genesis.v1"
).digest()


def run(tool, args, env, *, input_data=None, timeout=15):
    try:
        executable = resolve_tpm_tool(tool, label=tool)
    except TPMToolCustodyError as exc:
        raise SystemExit(str(exc)) from exc
    kwargs = {
        "env": env,
        "capture_output": True,
        "timeout": timeout,
        "check": False,
    }
    if input_data is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input_data
    try:
        result = subprocess.run([executable, *args], **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(f"TPM tool unavailable or timed out: {tool}") from exc
    if result.returncode != 0:
        raise SystemExit(f"TPM operation failed: {tool} exit={result.returncode}")
    return result.stdout


def private_auth_file(value, expected_uid, label, parser):
    path = Path(value)
    try:
        if (not path.is_absolute() or path.is_symlink()
                or path.parent.resolve(strict=True) != path.parent):
            parser.error(f"{label} path must be absolute and symlink-free")
        parent = path.parent.lstat()
        st = path.lstat()
    except OSError:
        parser.error(f"{label} file or parent directory is unavailable")
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != expected_uid
            or parent.st_mode & 0o077 or not stat.S_ISREG(st.st_mode)
            or st.st_uid != expected_uid or st.st_mode & 0o077
            or st.st_nlink != 1 or not 1 <= st.st_size <= 4096):
        parser.error(f"{label} and its directory must be private and owned by the designated account")
    return path


def read_digest(index, auth_file, env):
    with tempfile.TemporaryDirectory(prefix="assistx-tpm-extend-read-") as directory:
        output = Path(directory) / "nv-extend.bin"
        run("tpm2_nvread", [
            "-P", "file:" + str(auth_file), "-s", "32", "-o", str(output), index,
        ], env)
        return output.read_bytes()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", required=True, type=lambda value: int(value, 0))
    parser.add_argument("--confirm-index", required=True)
    parser.add_argument("--device", default="/dev/tpmrm0")
    parser.add_argument("--owner-auth-file", required=True)
    parser.add_argument("--index-auth-file", required=True)
    parser.add_argument("--service-user", default="graph-witness")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("run as root so owner authorization remains outside the service account")
    try:
        service_uid = pwd.getpwnam(args.service_user).pw_uid
    except KeyError:
        parser.error("service account does not exist")
    if service_uid == 0:
        parser.error("service account must be unprivileged and distinct from the TPM owner")
    if not 0x01500000 <= args.index <= 0x015FFFFF:
        parser.error("index must be in the dedicated 0x01500000-0x015FFFFF application range")
    try:
        confirmed_index = int(args.confirm_index, 0)
    except ValueError:
        parser.error("--confirm-index must be a valid integer")
    if confirmed_index != args.index:
        parser.error("--confirm-index must exactly match --index")
    if args.device not in ("/dev/tpm0", "/dev/tpmrm0"):
        parser.error("device must be /dev/tpm0 or /dev/tpmrm0")
    owner_auth = private_auth_file(args.owner_auth_file, 0, "owner authorization", parser)
    index_auth = private_auth_file(
        args.index_auth_file, service_uid, "NV-index authorization", parser
    )
    env = {
        "PATH": os.defpath,
        "LANG": "C",
        "LC_ALL": "C",
        "TPM2TOOLS_TCTI": f"device:{args.device}",
    }
    index = hex(args.index)

    # Re-run every read-only capability and hierarchy-auth check immediately
    # before the irreversible create-only NV_DefineSpace operation.
    try:
        check_device_access(args.device)
        outputs = {
            capability: run_getcap(args.device, capability)
            for capability in CAPABILITY_QUERIES
        }
        preflight = parse_capabilities(
            outputs["properties-fixed"], outputs["algorithms"],
            outputs["commands"], outputs["handles-nv-index"],
            outputs["properties-variable"],
        )
    except PreflightError as exc:
        raise SystemExit(f"read-only TPM preflight failed; refusing NV provisioning: {exc}") from exc
    if (preflight["family"] != "2.0"
            or not preflight["sha256_supported"]
            or not preflight["required_commands_supported"]
            or not preflight["nv_extend_digest_size_supported"]
            or not preflight["application_range_clear"]
            or not preflight["provisioning_ready"]):
        blockers = ",".join(preflight["provisioning_blockers"])
        raise SystemExit(
            "TPM provisioning preflight is HOLD; refusing NV provisioning: "
            + (blockers or "hardware capability requirement failed")
        )

    # NV_DefineSpace is create-only. Never clear or undefine an existing index.
    run("tpm2_nvdefine", [
        "-C", "o", "-P", "file:" + str(owner_auth),
        "-p", "file:" + str(index_auth),
        "-g", "sha256", "-s", "32",
        "-a", "authread|authwrite|nt=extend", index,
    ], env)

    # A newly defined NV Extend index is NV_UNINITIALIZED until its first
    # TPM2_NV_Extend. The TPM initializes the prior digest to 32 zero bytes.
    run("tpm2_nvextend", [
        "-P", "file:" + str(index_auth), "-i-", index,
    ], env, input_data=GENESIS_SEED)
    expected = hashlib.sha256(bytes(32) + GENESIS_SEED).digest()
    observed = read_digest(index, index_auth, env)
    if observed != expected:
        raise SystemExit("TPM NV Extend genesis readback mismatch")

    print(f"NV Extend index provisioned: index={index} algorithm=sha256 width=32")
    print(f"Genesis digest SHA-256: {observed.hex()}")
    print("The runtime service receives only the NV-index authorization, never the owner hierarchy authorization.")
    print("Do not clear, undefine, or reuse this index; journal rollback must cause HOLD.")


if __name__ == "__main__":
    main()
