#!/usr/bin/env python3
"""Read-only TPM 2.0 preflight for the graph checkpoint NV Extend witness.

This command only opens the TPM resource-manager device and issues TPM
GetCapability queries. It never defines, writes, extends, clears, or undefines
an NV index.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

APP_RANGE_START = 0x01500000
APP_RANGE_END = 0x015FFFFF
TPM_DEVICES = ("/dev/tpmrm0", "/dev/tpm0")
CAPABILITY_QUERIES = (
    "properties-fixed", "properties-variable", "algorithms", "commands",
    "handles-nv-index",
)


class PreflightError(RuntimeError):
    pass


def check_device_access(device: str) -> dict:
    if device not in TPM_DEVICES:
        raise PreflightError("device must be /dev/tpmrm0 or /dev/tpm0")
    try:
        st = os.lstat(device)
    except OSError as exc:
        raise PreflightError(f"TPM device unavailable: {exc.strerror}") from exc
    if not stat.S_ISCHR(st.st_mode):
        raise PreflightError("TPM device path is not a character device")
    fd = None
    try:
        fd = os.open(device, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise PreflightError(f"TPM device open denied: {exc.strerror}") from exc
    finally:
        if fd is not None:
            os.close(fd)
    return {
        "path": device,
        "mode": oct(stat.S_IMODE(st.st_mode)),
        "owner_uid": st.st_uid,
        "group_gid": st.st_gid,
        "major": os.major(st.st_rdev),
        "minor": os.minor(st.st_rdev),
        "open_rw": "PASS",
    }


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assistx.tpm_tool_custody import (  # noqa: E402
    TPMToolCustodyError,
    resolve_tpm_tool,
)


def trusted_tool_path(executable: str) -> Path:
    try:
        return Path(resolve_tpm_tool(executable, label="tpm2_getcap"))
    except TPMToolCustodyError as exc:
        raise PreflightError(str(exc)) from exc


def run_getcap(device: str, capability: str, *, tool: str | None = None) -> str:
    if capability not in CAPABILITY_QUERIES:
        raise PreflightError("unsupported read-only TPM capability query")
    executable = shutil.which("tpm2_getcap") if tool is None else tool
    if not executable:
        raise PreflightError("tpm2_getcap is not installed")
    path = trusted_tool_path(executable)
    env = {"PATH": os.defpath, "LANG": "C", "LC_ALL": "C"}
    try:
        result = subprocess.run(
            [str(path), "-T", f"device:{device}", capability],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
            close_fds=True,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PreflightError(f"TPM capability query failed: {capability}") from exc
    if result.returncode != 0:
        raise PreflightError(f"TPM capability query failed: {capability}")
    try:
        return result.stdout.decode("utf-8", "strict")
    except UnicodeDecodeError as exc:
        raise PreflightError(f"TPM capability output is not UTF-8: {capability}") from exc


def _property_block(text: str, name: str) -> str:
    match = re.search(
        rf"(?ms)^{re.escape(name)}:\s*\n(.*?)(?=^\S|\Z)",
        text,
    )
    if match is None:
        raise PreflightError(f"TPM property missing: {name}")
    return match.group(1)


def _property_raw(text: str, name: str) -> str:
    block = _property_block(text, name)
    match = re.search(r"(?m)^\s+raw:\s*(0x[0-9a-fA-F]+|[0-9]+)\s*$", block)
    if match is None:
        raise PreflightError(f"TPM raw property missing: {name}")
    return match.group(1)


def _property_string(text: str, name: str) -> str:
    block = _property_block(text, name)
    match = re.search(r'(?m)^\s+value:\s*"([^"]*)"\s*$', block)
    if match is None:
        raise PreflightError(f"TPM string property missing: {name}")
    return match.group(1)


def parse_hierarchy_auth_state(properties_variable: str) -> dict:
    block = _property_block(properties_variable, "TPM2_PT_PERMANENT")
    fields = (
        "ownerAuthSet", "endorsementAuthSet", "lockoutAuthSet", "inLockout"
    )
    state = {}
    for field in fields:
        match = re.search(rf"(?m)^\s+{field}:\s+([01])\s*$", block)
        if match is None:
            raise PreflightError(f"TPM hierarchy property missing: {field}")
        state[field] = match.group(1) == "1"
    return {
        "owner_auth_set": state["ownerAuthSet"],
        "endorsement_auth_set": state["endorsementAuthSet"],
        "lockout_auth_set": state["lockoutAuthSet"],
        "in_lockout": state["inLockout"],
    }


def parse_nv_handles(text: str) -> list[int]:
    tokens = re.findall(r"(?i)0x[0-9a-f]+", text)
    if any(len(token) - 2 not in (7, 8) for token in tokens):
        raise PreflightError("TPM NV handle output contains a malformed handle")
    return sorted({int(token, 16) for token in tokens})


def parse_capabilities(properties: str, algorithms: str, commands: str,
                       nv_handles: str, properties_variable: str | None = None) -> dict:
    family = _property_string(properties, "TPM2_PT_FAMILY_INDICATOR")
    manufacturer = _property_string(properties, "TPM2_PT_MANUFACTURER")
    firmware_1 = _property_raw(properties, "TPM2_PT_FIRMWARE_VERSION_1")
    firmware_2 = _property_raw(properties, "TPM2_PT_FIRMWARE_VERSION_2")
    nv_index_max = _property_raw(properties, "TPM2_PT_NV_INDEX_MAX")
    nv_buffer_max = _property_raw(properties, "TPM2_PT_NV_BUFFER_MAX")
    handles = parse_nv_handles(nv_handles)
    app_handles = [
        f"0x{value:08x}" for value in handles
        if APP_RANGE_START <= value <= APP_RANGE_END
    ]
    sha256 = re.search(r"(?im)^sha256:\s*$", algorithms) is not None
    hierarchy_auth = (
        parse_hierarchy_auth_state(properties_variable)
        if properties_variable is not None else None
    )
    provisioning_blockers = []
    if family != "2.0":
        provisioning_blockers.append("not_tpm_2_0")
    if not sha256:
        provisioning_blockers.append("sha256_not_supported")
    if int(nv_index_max, 0) < 32 or int(nv_buffer_max, 0) < 32:
        provisioning_blockers.append("nv_extend_digest_size_unsupported")
    if hierarchy_auth is None:
        provisioning_blockers.append("hierarchy_auth_state_not_queried")
    else:
        if not hierarchy_auth["owner_auth_set"]:
            provisioning_blockers.append("owner_hierarchy_auth_not_set")
        if not hierarchy_auth["lockout_auth_set"]:
            provisioning_blockers.append("lockout_hierarchy_auth_not_set")
        if hierarchy_auth["in_lockout"]:
            provisioning_blockers.append("tpm_in_lockout")
    if app_handles:
        provisioning_blockers.append("reserved_application_nv_range_occupied")
    required_commands = {
        "nv_define_space": "TPM2_CC_NV_DefineSpace",
        "nv_read": "TPM2_CC_NV_Read",
        "nv_read_public": "TPM2_CC_NV_ReadPublic",
        "nv_extend": "TPM2_CC_NV_Extend",
    }
    command_support = {
        key: re.search(rf"(?im)^{re.escape(command)}:\s*$", commands) is not None
        for key, command in required_commands.items()
    }
    if not all(command_support.values()):
        provisioning_blockers.append("required_nv_commands_missing")
    return {
        "family": family,
        "manufacturer": manufacturer,
        "firmware_version_1": firmware_1,
        "firmware_version_2": firmware_2,
        "nv_index_max": nv_index_max,
        "nv_index_max_bytes": int(nv_index_max, 0),
        "nv_buffer_max": nv_buffer_max,
        "nv_buffer_max_bytes": int(nv_buffer_max, 0),
        "sha256_supported": sha256,
        "command_support": command_support,
        "required_commands_supported": all(command_support.values()),
        "nv_extend_supported": command_support["nv_extend"],
        "nv_extend_digest_size_supported": (
            int(nv_index_max, 0) >= 32 and int(nv_buffer_max, 0) >= 32
        ),
        "nv_handles": [f"0x{value:08x}" for value in handles],
        "application_range_occupied": app_handles,
        "application_range_clear": not app_handles,
        "hierarchy_auth": hierarchy_auth,
        "provisioning_blockers": provisioning_blockers,
        "provisioning_ready": not provisioning_blockers,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", choices=TPM_DEVICES, default="/dev/tpmrm0")
    args = parser.parse_args(argv)
    report = {
        "status": "HOLD",
        "read_only": True,
        "persistent_state_modified": False,
        "provisioning_status": "HOLD",
        "device": args.device,
    }
    try:
        report["device_access"] = check_device_access(args.device)
        outputs = {
            capability: run_getcap(args.device, capability)
            for capability in CAPABILITY_QUERIES
        }
        report["tpm"] = parse_capabilities(
            outputs["properties-fixed"], outputs["algorithms"],
            outputs["commands"], outputs["handles-nv-index"],
            outputs["properties-variable"],
        )
        if report["tpm"]["family"] != "2.0":
            raise PreflightError("device does not report TPM 2.0")
        if not report["tpm"]["sha256_supported"]:
            raise PreflightError("TPM does not advertise SHA-256")
        if not report["tpm"]["required_commands_supported"]:
            missing = [name for name, supported in report["tpm"]["command_support"].items()
                       if not supported]
            raise PreflightError(
                "TPM is missing required NV commands: " + ", ".join(missing)
            )
        if not report["tpm"]["nv_extend_digest_size_supported"]:
            raise PreflightError("TPM NV index/buffer limits are below the 32-byte SHA-256 digest size")
        report["status"] = (
            "PASS" if report["tpm"]["application_range_clear"]
            else "HOLD_INDEX_COLLISION"
        )
        if report["status"] == "HOLD_INDEX_COLLISION":
            report["reason"] = "reserved application NV-index range is already occupied"
        report["provisioning_status"] = (
            "PASS" if report["status"] == "PASS"
            and report["tpm"]["provisioning_ready"] else "HOLD"
        )
    except PreflightError as exc:
        report["reason"] = str(exc)
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0 if report["status"] == "PASS" else 2


if __name__ == "__main__":
    sys.exit(main())
