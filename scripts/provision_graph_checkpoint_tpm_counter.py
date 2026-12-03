#!/usr/bin/env python3
"""One-time, explicitly confirmed provisioning of an eight-byte TPM NV counter."""
import argparse
import os
import pwd
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assistx.tpm_tool_custody import (  # noqa: E402
    TPMToolCustodyError,
    resolve_tpm_tool,
)


def run(tool,args,env,timeout=15):
    try:
        executable=resolve_tpm_tool(tool, label=tool)
    except TPMToolCustodyError as exc:
        raise SystemExit(str(exc)) from exc
    try:
        result=subprocess.run(
            [executable, *args], env=env, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=timeout, check=False,
        )
    except (OSError,subprocess.TimeoutExpired) as exc:
        raise SystemExit(f"TPM tool unavailable or timed out: {tool}") from exc
    if result.returncode!=0:
        raise SystemExit(f"TPM operation failed: {tool} exit={result.returncode}")
    return result.stdout


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--index",required=True,type=lambda value:int(value,0))
    parser.add_argument("--confirm-index",required=True,
        help="Must exactly repeat the selected NV index in hexadecimal.")
    parser.add_argument("--tcti",default="device:/dev/tpmrm0")
    parser.add_argument("--owner-auth-file", required=True)
    parser.add_argument("--index-auth-file", required=True)
    parser.add_argument("--service-user", default="graph-witness")
    args=parser.parse_args()
    if os.geteuid() != 0:
        parser.error("run as root so owner authorization remains outside the service account")
    try:
        service_uid = pwd.getpwnam(args.service_user).pw_uid
    except KeyError:
        parser.error("service account does not exist")
    if service_uid == 0:
        parser.error("service account must be unprivileged and distinct from the TPM owner")
    if not 0x01500000<=args.index<=0x015FFFFF:
        parser.error("index must be in the dedicated 0x01500000-0x015FFFFF application range")
    if args.confirm_index.lower()!=hex(args.index):
        parser.error("--confirm-index must exactly match --index")
    if (not args.tcti or len(args.tcti)>512 or any(c in args.tcti for c in "\x00\r\n")):
        parser.error("invalid TCTI")
    def private_auth_file(value, expected_uid, label):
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

    owner_auth = private_auth_file(args.owner_auth_file, 0, "owner authorization")
    index_auth = private_auth_file(args.index_auth_file, service_uid, "NV-index authorization")
    env={
        "PATH": os.defpath,
        "LANG": "C",
        "LC_ALL": "C",
        "TPM2TOOLS_TCTI": args.tcti,
    }
    index=hex(args.index)
    # If the index exists or the TPM cannot be reached, NV_DefineSpace fails.
    # This script deliberately never clears or undefines an existing index.
    run("tpm2_nvdefine",[
        "-C", "o", "-P", "file:" + str(owner_auth),
        "-p", "file:" + str(index_auth),
        "-s", "8", "-a", "authread|authwrite|nt=counter", index,
    ],env)
    # NV counters are uninitialized until the first increment. This single
    # increment establishes the recorded baseline of 1.
    run("tpm2_nvincrement",[
        "-P", "file:" + str(index_auth), index,
    ],env)
    with tempfile.TemporaryDirectory(prefix="assistx-tpm-provision-") as directory:
        output=Path(directory)/"counter.bin"
        run("tpm2_nvread",[
            "-P", "file:" + str(index_auth),
            "-s", "8", "-o", str(output), index,
        ],env)
        raw=output.read_bytes()
    if len(raw)!=8 or int.from_bytes(raw,"big")!=1:
        raise SystemExit("TPM counter did not initialize to the expected baseline of 1")
    print(f"NV counter provisioned: index={index} baseline=1 width=8 attributes=authread,authwrite,nt=counter")
    print("The runtime service receives only the NV index authorization, never the owner hierarchy authorization.")
    print("Record the baseline and NV index in protected deployment configuration.")
    print("Do not clear, undefine, or reuse this index; database rollback must cause HOLD.")


if __name__=="__main__":
    main()
