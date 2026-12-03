"""The TPM NV provisioner must fail closed before any persistent write."""
import hashlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import provision_graph_checkpoint_tpm_extend as provisioner

PROPERTIES = """TPM2_PT_FAMILY_INDICATOR:
  raw: 0x322E3000
  value: "2.0"
TPM2_PT_MANUFACTURER:
  raw: 0x53575450
  value: "SWTP"
TPM2_PT_FIRMWARE_VERSION_1:
  raw: 0x20240125
TPM2_PT_FIRMWARE_VERSION_2:
  raw: 0x120000
TPM2_PT_NV_INDEX_MAX:
  raw: 0x800
TPM2_PT_NV_BUFFER_MAX:
  raw: 0x400
"""
ALGORITHMS = "sha256:\n  value: 0xB\n"
COMMANDS = """TPM2_CC_NV_DefineSpace:
TPM2_CC_NV_Read:
TPM2_CC_NV_ReadPublic:
TPM2_CC_NV_Extend:
"""
VARIABLES_SET = """TPM2_PT_PERMANENT:
  ownerAuthSet:              1
  endorsementAuthSet:        0
  lockoutAuthSet:            1
  inLockout:                 0
"""
VARIABLES_OWNER_UNSET = VARIABLES_SET.replace("ownerAuthSet:              1", "ownerAuthSet:              0")
VARIABLES_LOCKOUT_UNSET = VARIABLES_SET.replace("lockoutAuthSet:            1", "lockoutAuthSet:            0")
VARIABLES_IN_LOCKOUT = VARIABLES_SET.replace("inLockout:                 0", "inLockout:                 1")


def _configure(monkeypatch, *, variables=VARIABLES_SET, handles=""):
    events = []
    outputs = {
        "properties-fixed": PROPERTIES,
        "properties-variable": variables,
        "algorithms": ALGORITHMS,
        "commands": COMMANDS,
        "handles-nv-index": handles,
    }
    monkeypatch.setattr(provisioner.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        provisioner.pwd, "getpwnam",
        lambda _: SimpleNamespace(pw_uid=991),
    )
    monkeypatch.setattr(
        provisioner, "private_auth_file",
        lambda value, expected_uid, label, parser: Path(value),
    )
    monkeypatch.setattr(provisioner, "check_device_access", lambda _: {})
    monkeypatch.setattr(
        provisioner, "run_getcap",
        lambda device, capability: (events.append(("getcap", capability)) or outputs[capability]),
    )
    monkeypatch.setattr(
        sys, "argv",
        [
            "provision_graph_checkpoint_tpm_extend.py",
            "--index", "0x01500010",
            "--confirm-index", "0x01500010",
            "--owner-auth-file", "/secure/owner.auth",
            "--index-auth-file", "/secure/index.auth",
        ],
    )
    return events


def test_provisioner_refuses_empty_owner_hierarchy_auth_before_nvdefine(monkeypatch):
    events = _configure(monkeypatch, variables=VARIABLES_OWNER_UNSET)
    writes = []
    monkeypatch.setattr(provisioner, "run", lambda tool, *args, **kwargs: writes.append(tool))

    with pytest.raises(SystemExit, match="owner_hierarchy_auth_not_set"):
        provisioner.main()

    assert writes == []
    assert events == [("getcap", name) for name in provisioner.CAPABILITY_QUERIES]


@pytest.mark.parametrize("variables,reason", [
    (VARIABLES_LOCKOUT_UNSET, "lockout_hierarchy_auth_not_set"),
    (VARIABLES_IN_LOCKOUT, "tpm_in_lockout"),
])
def test_provisioner_refuses_unsafe_hierarchy_state(monkeypatch, variables, reason):
    events = _configure(monkeypatch, variables=variables)
    writes = []
    monkeypatch.setattr(provisioner, "run", lambda tool, *args, **kwargs: writes.append(tool))

    with pytest.raises(SystemExit, match=reason):
        provisioner.main()

    assert writes == []
    assert all(kind == "getcap" for kind, _ in events)


def test_provisioner_refuses_any_existing_reserved_range_handle(monkeypatch):
    events = _configure(monkeypatch, handles="0x01500022\n")
    writes = []
    monkeypatch.setattr(provisioner, "run", lambda tool, *args, **kwargs: writes.append(tool))

    with pytest.raises(SystemExit, match="reserved_application_nv_range_occupied"):
        provisioner.main()

    assert writes == []
    assert all(kind == "getcap" for kind, _ in events)


def test_provisioner_rechecks_read_only_preflight_before_create_only_nv_writes(monkeypatch):
    events = _configure(monkeypatch)

    def fake_run(tool, args, env, *, input_data=None, timeout=15):
        events.append(("write", tool))
        return b""

    expected = hashlib.sha256(bytes(32) + provisioner.GENESIS_SEED).digest()
    monkeypatch.setattr(provisioner, "run", fake_run)
    monkeypatch.setattr(provisioner, "read_digest", lambda *args: expected)

    provisioner.main()

    assert [kind for kind, _ in events[:len(provisioner.CAPABILITY_QUERIES)]] == [
        "getcap"
    ] * len(provisioner.CAPABILITY_QUERIES)
    assert events[-2:] == [("write", "tpm2_nvdefine"), ("write", "tpm2_nvextend")]
