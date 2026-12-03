import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import graph_checkpoint_witness_service as witness_service

UNIT = ROOT / "deploy/systemd/assistx-graph-checkpoint-witness.service"
PREFLIGHT_UNIT = ROOT / "deploy/systemd/assistx-graph-checkpoint-tpm-preflight.service"


def test_witness_systemd_unit_is_tpm_scoped_and_fail_closed():
    text = UNIT.read_text(encoding="utf-8")
    assert "User=graph-witness" in text
    assert "Group=graph-witness" in text
    assert "SupplementaryGroups=tss" in text
    assert "DevicePolicy=closed" in text
    assert "DeviceAllow=/dev/tpmrm0 rw" in text
    assert "PrivateDevices=no" in text
    assert "ProtectSystem=strict" in text
    assert "ProtectHome=true" in text
    assert "NoNewPrivileges=true" in text
    assert "--tpm-extend-index ${TPM_EXTEND_INDEX}" in text
    assert "--tpm-extend-device /dev/tpmrm0" in text
    assert "--tpm-index " not in text
    assert "Documentation=file:/opt/assistx/docs/GRAPH_CHECKPOINT_WITNESS_RECOVERY.md" in text
    assert (ROOT / "docs/GRAPH_CHECKPOINT_WITNESS_RECOVERY.md").is_file()


def test_witness_environment_example_contains_no_secrets():
    text = (ROOT / "deploy/systemd/assistx-graph-checkpoint-witness.env.example").read_text(
        encoding="utf-8"
    )
    assert "WITNESS_BIND_IP=REPLACE_WITH_WITNESS_TAILSCALE_IP" in text
    assert "IPAddressDeny=any" in UNIT.read_text(encoding="utf-8")
    assert "IPAddressAllow=127.0.0.1/32" in UNIT.read_text(encoding="utf-8")
    assert "TPM_EXTEND_INDEX=REPLACE_AFTER_PREFLIGHT" in text
    assert "REPLACE_WITH_64_HEX_CHARACTERS" in text
    assert "OWNER_AUTH" not in text
    assert "INDEX_AUTH" not in text


@pytest.mark.parametrize("host", [
    "100.78.106.121", "100.64.0.1", "127.0.0.1", "10.20.30.40",
    "172.16.1.2", "192.168.1.2", "fd00::1234",
])
def test_witness_bind_accepts_explicit_private_and_tailscale_interfaces(host):
    assert str(witness_service.validate_bind_address(host)) == host


@pytest.mark.parametrize("host", [
    "0.0.0.0", "::", "203.0.113.10", "8.8.8.8", "100.128.0.1",
    "not-an-ip",
])
def test_witness_bind_rejects_wildcard_public_and_out_of_range_addresses(host):
    with pytest.raises(ValueError):
        witness_service.validate_bind_address(host)


def test_tpm_preflight_unit_is_read_only_and_service_account_scoped():
    text = PREFLIGHT_UNIT.read_text(encoding="utf-8")
    assert "Type=oneshot" in text
    assert "User=graph-witness" in text
    assert "Group=graph-witness" in text
    assert "SupplementaryGroups=tss" in text
    assert (
        "ExecStart=/usr/bin/python3 /opt/assistx/scripts/"
        "preflight_graph_checkpoint_tpm_extend.py --device /dev/tpmrm0"
    ) in text
    assert "DevicePolicy=closed" in text
    assert "DeviceAllow=/dev/tpmrm0 rw" in text
    assert "PrivateDevices=no" in text
    assert "NoNewPrivileges=true" in text
    assert "CapabilityBoundingSet=" in text
    assert "RestrictAddressFamilies=AF_UNIX" in text
    assert "IPAddressDeny=any" in text
    assert "tpm2_nvdefine" not in text
    assert "tpm2_nvextend" not in text
    assert "provision_graph_checkpoint" not in text
