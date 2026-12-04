import hashlib
import inspect
import io
import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import graph_checkpoint_witness_service as witness_service

UNIT = ROOT / "deploy/systemd/assistx-graph-checkpoint-witness.service"
PREFLIGHT_UNIT = ROOT / "deploy/systemd/assistx-graph-checkpoint-tpm-preflight.service"



def _patch_tls_path_custody(
    monkeypatch, service_user_uid, service_user_gid, *, unsafe_directory=None
):
    original_lstat = Path.lstat

    def fake_lstat(path):
        info = original_lstat(path)
        if stat.S_ISDIR(info.st_mode):
            if path == Path("/tmp"):
                mode = info.st_mode
                uid, gid = 65534, 65534
            elif path == unsafe_directory:
                mode = info.st_mode | 0o010
                uid, gid = 0, service_user_gid
            else:
                mode = (info.st_mode & ~0o022) | 0o010
                uid, gid = 0, service_user_gid
            return SimpleNamespace(
                st_mode=mode,
                st_uid=uid,
                st_gid=gid,
                st_nlink=info.st_nlink,
                st_size=info.st_size,
            )
        if path.name == "server.key":
            uid, gid = service_user_uid, service_user_gid
        else:
            uid, gid = 0, service_user_gid
        return SimpleNamespace(
            st_mode=info.st_mode, st_uid=uid, st_gid=gid,
            st_nlink=info.st_nlink, st_size=info.st_size,
        )

    monkeypatch.setattr(Path, "lstat", fake_lstat)


def test_tls_material_requires_root_controlled_ancestors_and_private_server_key(
    tmp_path, monkeypatch,
):
    parent = tmp_path / "etc" / "assistx-witness" / "tls"
    parent.mkdir(parents=True, mode=0o750)
    parent.chmod(0o750)
    cert = parent / "server.crt"
    key = parent / "server.key"
    ca = parent / "client-ca.crt"
    cert.write_bytes(b"certificate")
    key.write_bytes(b"private-key")
    ca.write_bytes(b"ca")
    cert.chmod(0o640)
    key.chmod(0o600)
    ca.chmod(0o640)
    service_user_uid = os.geteuid()
    service_user_gid = os.getegid()
    _patch_tls_path_custody(monkeypatch, service_user_uid, service_user_gid)

    assert witness_service.validate_tls_material(
        str(cert), label="server cert", owner_uid=0,
        owner_gids={0, service_user_gid},
    ) == cert
    assert witness_service.validate_tls_material(
        str(key), label="server key", owner_uid=service_user_uid,
        owner_gids={0, service_user_gid}, private=True,
    ) == key
    assert witness_service.validate_tls_material(
        str(ca), label="client CA", owner_uid=0,
        owner_gids={0, service_user_gid},
    ) == ca


def test_tls_material_rejects_group_writable_parent_and_non_private_key(
    tmp_path, monkeypatch,
):
    parent = tmp_path / "etc" / "assistx-witness" / "tls"
    parent.mkdir(parents=True, mode=0o770)
    parent.chmod(0o770)
    key = parent / "server.key"
    key.write_bytes(b"private-key")
    key.chmod(0o600)
    _patch_tls_path_custody(
        monkeypatch, os.geteuid(), os.getegid(), unsafe_directory=parent
    )

    with pytest.raises(ValueError, match="parent directory custody"):
        witness_service.validate_tls_material(
            str(key), label="server key", owner_uid=os.geteuid(),
            owner_gids={0, os.getegid()}, private=True,
        )

    parent.chmod(0o750)
    key.chmod(0o640)
    with pytest.raises(ValueError, match="file custody"):
        witness_service.validate_tls_material(
            str(key), label="server key", owner_uid=os.geteuid(),
            owner_gids={0, os.getegid()}, private=True,
        )



def test_witness_tls_custody_and_handshake_are_validated_before_tpm_authority_open():
    source = inspect.getsource(witness_service.main)
    tls_custody = source.index("tls_cert_path = validate_tls_material")
    tls_handshake = source.index("context.load_cert_chain")
    authority_open = source.index("authority = SQLiteWitnessAuthority")
    assert tls_custody < tls_handshake < authority_open



def test_witness_handler_returns_generic_conflict_on_tpm_counter_failure():
    from assistx.heavy_agent_graph_witness import WitnessCounterError

    certificate = b"authorized-executor-certificate"
    payload = json.dumps({
        "scope": {
            "checkpoint_id": "test", "epoch": 1,
            "key_sha256": "a" * 64, "tpm_anchor": True,
        },
        "identity_sha256": "b" * 64,
        "challenge": "c" * 64,
    }).encode("utf-8")

    class Connection:
        def getpeercert(self, binary_form=False):
            assert binary_form is True
            return certificate

    class FailingAuthority:
        def read(self, scope, identity_sha256, challenge):
            raise WitnessCounterError("private TPM failure detail must not be returned")

    handler = object.__new__(witness_service.Handler)
    handler.connection = Connection()
    handler.path = "/v1/read"
    handler.headers = {
        "Content-Length": str(len(payload)),
        "Content-Type": "application/json",
    }
    handler.rfile = io.BytesIO(payload)
    handler.server = SimpleNamespace(
        allowed_clients={hashlib.sha256(certificate).hexdigest()},
        authority=FailingAuthority(),
    )
    replies = []
    handler._reply = lambda status, body: replies.append((status, body))

    handler.do_POST()

    assert replies == [(409, {"error": "witness operation rejected"})]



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
