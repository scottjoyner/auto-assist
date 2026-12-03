"""Read-only TPM preflight tests: no NV write commands are ever dispatched."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import preflight_graph_checkpoint_tpm_extend as preflight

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

ALGORITHMS = """sha1:
  value: 0x4
sha256:
  value: 0xB
sha384:
  value: 0xC
"""

COMMANDS = """TPM2_CC_NV_DefineSpace:
TPM2_CC_NV_Read:
TPM2_CC_NV_ReadPublic:
TPM2_CC_NV_Extend:
TPM2_CC_GetCapability:
"""

NV_HANDLES = """0x01000001
0x01500010
0x01800001
"""


def test_parse_capabilities_reports_only_reserved_range_collisions():
    report = preflight.parse_capabilities(
        PROPERTIES, ALGORITHMS, COMMANDS, NV_HANDLES
    )
    assert report["family"] == "2.0"
    assert report["manufacturer"] == "SWTP"
    assert report["firmware_version_1"] == "0x20240125"
    assert report["firmware_version_2"] == "0x120000"
    assert report["nv_index_max"] == "0x800"
    assert report["nv_index_max_bytes"] == 2048
    assert report["nv_buffer_max"] == "0x400"
    assert report["nv_buffer_max_bytes"] == 1024
    assert report["nv_extend_digest_size_supported"] is True
    assert report["sha256_supported"] is True
    assert report["nv_extend_supported"] is True
    assert report["required_commands_supported"] is True
    assert report["command_support"] == {
        "nv_define_space": True,
        "nv_read": True,
        "nv_read_public": True,
        "nv_extend": True,
    }
    assert report["nv_handles"] == [
        "0x01000001", "0x01500010", "0x01800001"
    ]
    assert report["application_range_occupied"] == ["0x01500010"]
    assert report["application_range_clear"] is False


def test_parse_capabilities_holds_if_nv_extend_or_sha256_missing():
    report = preflight.parse_capabilities(
        PROPERTIES, "sha1:\n", "TPM2_CC_NV_Read:\n", ""
    )
    assert report["sha256_supported"] is False
    assert report["nv_extend_supported"] is False
    assert report["nv_extend_digest_size_supported"] is True
    assert report["application_range_clear"] is True


@pytest.mark.parametrize(
    "missing_command",
    [
        "TPM2_CC_NV_DefineSpace:",
        "TPM2_CC_NV_Read:",
        "TPM2_CC_NV_ReadPublic:",
        "TPM2_CC_NV_Extend:",
    ],
)
def test_parse_capabilities_holds_if_any_required_nv_command_is_missing(
    missing_command,
):
    commands = "\n".join(
        line for line in COMMANDS.splitlines() if line != missing_command
    )
    report = preflight.parse_capabilities(
        PROPERTIES, ALGORITHMS, commands, ""
    )
    assert report["required_commands_supported"] is False
    command_key = {
        "TPM2_CC_NV_DefineSpace:": "nv_define_space",
        "TPM2_CC_NV_Read:": "nv_read",
        "TPM2_CC_NV_ReadPublic:": "nv_read_public",
        "TPM2_CC_NV_Extend:": "nv_extend",
    }[missing_command]
    assert report["command_support"][command_key] is False


def test_preflight_getcap_runs_only_read_only_capability_queries(tmp_path):
    log = tmp_path / "calls.jsonl"
    fake = tmp_path / "tpm2_getcap"
    fake.write_text(
        "#!/usr/bin/python3\n"
        "import json,sys\n"
        f"log={str(log)!r}\n"
        "with open(log,'a',encoding='utf-8') as f: "
        "f.write(json.dumps(sys.argv[1:])+'\\n')\n"
        "cap=sys.argv[-1]\n"
        f"outputs={{'properties-fixed':{PROPERTIES!r},"
        f"'algorithms':{ALGORITHMS!r},"
        f"'commands':{COMMANDS!r},"
        f"'handles-nv-index':{NV_HANDLES!r}}}\n"
        "sys.stdout.write(outputs[cap])\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    for capability in preflight.CAPABILITY_QUERIES:
        preflight.run_getcap("/dev/tpmrm0", capability, tool=str(fake))
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert [call[-1] for call in calls] == list(preflight.CAPABILITY_QUERIES)
    assert all(call[:2] == ["-T", "device:/dev/tpmrm0"] for call in calls)


def test_preflight_rejects_user_owned_tool_when_running_as_root(monkeypatch, tmp_path):
    fake = tmp_path / "tpm2_getcap"
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o700)
    monkeypatch.setattr(preflight.os, "geteuid", lambda: 0)
    with pytest.raises(preflight.PreflightError, match="root-owned"):
        preflight.trusted_tool_path(str(fake))


def test_preflight_rejects_group_or_world_writable_tool(tmp_path):
    fake = tmp_path / "tpm2_getcap"
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o777)
    with pytest.raises(preflight.PreflightError, match="not group/other writable"):
        preflight.trusted_tool_path(str(fake))


def test_preflight_rejects_group_writable_tool_parent(tmp_path):
    parent = tmp_path / "shared"
    parent.mkdir()
    parent.chmod(0o775)
    fake = parent / "tpm2_getcap"
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o700)
    with pytest.raises(preflight.PreflightError, match="parent directories"):
        preflight.trusted_tool_path(str(fake))


def test_preflight_accepts_symlink_when_link_and_target_are_trusted(tmp_path):
    real = tmp_path / "real-tpm2_getcap"
    real.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    real.chmod(0o700)
    alias = tmp_path / "tpm2_getcap"
    alias.symlink_to(real)
    assert preflight.trusted_tool_path(str(alias)) == alias
    assert preflight.trusted_tool_path(str(alias)).is_symlink()


def test_preflight_rejects_caller_owned_symlink_when_running_as_root(
    monkeypatch, tmp_path,
):
    real = tmp_path / "real-tpm2_getcap"
    real.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    real.chmod(0o700)
    alias = tmp_path / "tpm2_getcap"
    alias.symlink_to(real)
    monkeypatch.setattr(preflight.os, "geteuid", lambda: 0)
    with pytest.raises(preflight.PreflightError, match="symlink must be root-owned"):
        preflight.trusted_tool_path(str(alias))


@pytest.mark.parametrize(
    ("missing_command", "missing_key"),
    [
        ("TPM2_CC_NV_DefineSpace:", "nv_define_space"),
        ("TPM2_CC_NV_Read:", "nv_read"),
        ("TPM2_CC_NV_ReadPublic:", "nv_read_public"),
        ("TPM2_CC_NV_Extend:", "nv_extend"),
    ],
)
def test_preflight_main_holds_when_a_required_nv_command_is_missing(
    monkeypatch, capsys, missing_command, missing_key,
):
    monkeypatch.setattr(
        preflight, "check_device_access",
        lambda device: {"path": device, "open_rw": "PASS"},
    )
    outputs = {
        "properties-fixed": PROPERTIES,
        "algorithms": ALGORITHMS,
        "commands": "\n".join(
            line for line in COMMANDS.splitlines()
            if line != missing_command
        ),
        "handles-nv-index": "",
    }
    monkeypatch.setattr(
        preflight, "run_getcap",
        lambda device, capability: outputs[capability],
    )
    assert preflight.main([]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "HOLD"
    assert report["persistent_state_modified"] is False
    assert missing_key in report["reason"]


def test_preflight_command_parser_does_not_accept_nv_command_prefixes():
    lookalikes = "\n".join(
        (
            "TPM2_CC_NV_ReadLock:",
            "TPM2_CC_NV_UndefineSpace:",
            "TPM2_CC_NV_Extend:",
        )
    )
    report = preflight.parse_capabilities(
        PROPERTIES, ALGORITHMS, lookalikes, ""
    )
    assert report["command_support"] == {
        "nv_define_space": False,
        "nv_read": False,
        "nv_read_public": False,
        "nv_extend": True,
    }
    assert report["required_commands_supported"] is False


def test_preflight_refuses_any_non_capability_query():
    with pytest.raises(preflight.PreflightError, match="unsupported"):
        preflight.run_getcap("/dev/tpmrm0", "nvextend", tool="/usr/bin/true")


def test_preflight_device_path_is_fixed_to_kernel_tpm_devices():
    with pytest.raises(preflight.PreflightError, match="must be"):
        preflight.check_device_access("/dev/null")


def test_preflight_rejects_nv_limits_below_sha256_digest_size():
    small = PROPERTIES.replace("raw: 0x800", "raw: 0x10").replace(
        "raw: 0x400", "raw: 0x10"
    )
    report = preflight.parse_capabilities(small, ALGORITHMS, COMMANDS, "")
    assert report["nv_extend_digest_size_supported"] is False


def test_deathstar_physical_preflight_evidence_is_read_only_and_complete():
    evidence_path = (
        Path(__file__).resolve().parents[1]
        / "artifacts/tpm/physical-preflight-deathstar-20261203.json"
    )
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    report = evidence["preflight"]
    tpm = report["tpm"]
    sandbox = evidence["systemd_sandbox_validation"]
    custody = evidence["host_custody_audit"]

    assert evidence["host"] == "deathstar-XPS-8920"
    assert evidence["execution_identity"]["user"] == "graph-witness"
    assert evidence["system_package_installed"] is False
    assert evidence["system_service_installed"] is False
    assert evidence["physical_tpm_nv_state_modified"] is False
    assert report["status"] == "PASS"
    assert report["read_only"] is True
    assert report["persistent_state_modified"] is False
    assert report["device_access"]["open_rw"] == "PASS"
    assert tpm["family"] == "2.0"
    assert tpm["manufacturer"] == "INTC"
    assert tpm["sha256_supported"] is True
    assert tpm["required_commands_supported"] is True
    assert all(tpm["command_support"].values())
    assert tpm["nv_extend_digest_size_supported"] is True
    assert tpm["application_range_clear"] is True
    assert tpm["application_range_occupied"] == []
    assert sandbox["result"] == "success"
    assert sandbox["main_process_exit_status"] == 0
    assert sandbox["preflight_status"] == "PASS"
    assert sandbox["same_security_properties_as_committed_preflight_unit"] is True
    assert sandbox["persistent_unit_installed"] is False
    assert sandbox["temporary_files_removed"] is True
    assert custody["assistx_witness_config_directory_present"] is False
    assert custody["owner_authorization_file_staged"] is False
    assert custody["index_authorization_file_staged"] is False
    assert custody["production_witness_service_unit_installed"] is False
    assert custody["witness_authority_database_present"] is False
    assert custody["secret_contents_inspected"] is False
    assert custody["authorization_material_created"] is False
