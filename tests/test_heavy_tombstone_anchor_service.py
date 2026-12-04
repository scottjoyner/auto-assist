import hashlib
import json
import os
import socket
import threading
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID
from fastapi import FastAPI, Request

from assistx import heavy_tombstone_anchor_service as service


def service_config_mapping():
    witness_private = Ed25519PrivateKey.generate()
    witness_public = witness_private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return {
        "schema_version": 1,
        "anchor_id": "assistx-tombstone-prod",
        "anchor_key_id": "anchor-key-01",
        "database_path": "/var/lib/assistx-anchor/anchor.sqlite3",
        "private_key_path": "/var/lib/assistx-anchor/private/anchor-signing-key.pem",
        "witness_key_id": "witness-key-01",
        "witness_public_key_hex": witness_public.hex(),
        "witness_fingerprint_sha256": hashlib.sha256(witness_public).hexdigest(),
        "owner_auth_file": "/var/lib/assistx-anchor/private/tpm-owner.auth",
        "counter_nv_index": "0x01500042",
        "extend_nv_index": "0x01500043",
        "genesis_extend_sha256": hashlib.sha256(b"pinned-nonzero-genesis").hexdigest(),
        "tpm_tcti": "device:/dev/tpmrm0",
        "tpm_ek_algorithm": "rsa",
        "tpm_ek_public_sha256": "b" * 64,
        "authorized_client_cert_sha256": "a" * 64,
        "tpm_advancement_authorized": False,
    }


def write_config(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o750)
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    path.chmod(0o640)
    return path


def client_certificate():
    key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "assistx-witness-client")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, algorithm=None)
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    return pem, cert.fingerprint(hashes.SHA256()).hex()


def fake_request(*, client=None, verify="SUCCESS", cert_header=None):
    headers = {"x-assistx-client-verify": verify}
    if cert_header is not None:
        headers["x-assistx-client-cert"] = cert_header
    return SimpleNamespace(scope={"client": client}, headers=headers)


def test_service_config_parses_exact_pins_and_defaults_advancement_off():
    config = service.parse_service_config(service_config_mapping())
    assert config.anchor_id == "assistx-tombstone-prod"
    assert config.counter_nv_index == 0x01500042
    assert config.extend_nv_index == 0x01500043
    assert config.tpm_tcti == "device:/dev/tpmrm0"
    assert config.tpm_advancement_authorized is False
    assert len(config.genesis_extend_value) == 32


@pytest.mark.parametrize(
    "mutate,match",
    [
        (lambda value: value.update(extra="unexpected"), "schema mismatch"),
        (lambda value: value.update(counter_nv_index=value["extend_nv_index"]), "distinct"),
        (lambda value: value.update(tpm_tcti="device:/dev/tpm0"), "pinned to device:/dev/tpmrm0"),
        (lambda value: value.update(tpm_ek_algorithm="ed25519"), "TPM EK algorithm"),
        (lambda value: value.update(tpm_ek_public_sha256="bad"), "pinned TPM EK"),
        (lambda value: value.update(genesis_extend_sha256="0" * 64), "nonzero TPM genesis"),
        (lambda value: value.update(tpm_advancement_authorized=1), "explicit boolean"),
        (lambda value: value.update(witness_fingerprint_sha256="f" * 64), "fingerprint mismatch"),
    ],
)
def test_service_config_rejects_invalid_or_ambiguous_values(mutate, match):
    value = service_config_mapping()
    mutate(value)
    with pytest.raises(ValueError, match=match):
        service.parse_service_config(value)


def test_root_managed_config_requires_exact_owner_group_and_modes(tmp_path):
    config_path = write_config(tmp_path / "etc" / "assistx-anchor" / "anchor.json", service_config_mapping())
    config = service.load_service_config(
        config_path,
        expected_uid=os.geteuid(),
        expected_gid=os.getegid(),
    )
    assert config.tpm_advancement_authorized is False

    config_path.chmod(0o660)
    with pytest.raises(Exception, match="configuration custody invalid"):
        service.load_service_config(
            config_path,
            expected_uid=os.geteuid(),
            expected_gid=os.getegid(),
        )


def test_root_managed_config_rejects_world_writable_parent(tmp_path):
    config_path = write_config(tmp_path / "etc" / "assistx-anchor" / "anchor.json", service_config_mapping())
    config_path.parent.chmod(0o777)
    with pytest.raises(Exception, match="configuration custody invalid"):
        service.load_service_config(
            config_path,
            expected_uid=os.geteuid(),
            expected_gid=os.getegid(),
        )


def test_root_managed_config_rejects_symlink(tmp_path):
    real = write_config(tmp_path / "etc" / "assistx-anchor" / "anchor.json", service_config_mapping())
    link = real.with_name("anchor-link.json")
    link.symlink_to(real)
    with pytest.raises(Exception, match="configuration custody invalid"):
        service.load_service_config(
            link,
            expected_uid=os.geteuid(),
            expected_gid=os.getegid(),
        )


def test_config_loader_rejects_duplicate_json_keys(tmp_path):
    path = tmp_path / "etc" / "assistx-anchor" / "anchor.json"
    path.parent.mkdir(parents=True)
    path.parent.chmod(0o750)
    path.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
    path.chmod(0o640)
    with pytest.raises(Exception, match="JSON invalid"):
        service.load_service_config(path, expected_uid=os.geteuid(), expected_gid=os.getegid())


def test_mtls_authorizer_requires_unix_socket_verified_exact_leaf_certificate():
    pem, fingerprint = client_certificate()
    escaped = urllib.parse.quote_from_bytes(pem, safe="")
    authorize = service.make_mtls_authorizer(fingerprint)
    assert authorize(fake_request(client=None, cert_header=escaped)) is True
    assert authorize(fake_request(client=("127.0.0.1", 54321), cert_header=escaped)) is False
    assert authorize(fake_request(client=None, verify="FAILED", cert_header=escaped)) is False
    assert authorize(fake_request(client=None, cert_header=escaped[:-5] + "xxxxx")) is False
    assert authorize(fake_request(client=None, cert_header="not-a-certificate")) is False
    assert authorize(fake_request(client=None, cert_header="x" * (service.MAX_CLIENT_CERT_HEADER_BYTES + 1))) is False


def test_build_app_wires_same_tpm_runner_and_configured_advancement_gate(monkeypatch):
    config = service.parse_service_config(service_config_mapping())
    fake_store = SimpleNamespace(key_id=config.anchor_key_id)
    captured = {}

    def fake_from_private_key_file(cls, *args, **kwargs):
        captured["store_args"] = (args, kwargs)
        return fake_store

    class FakeEKReader:
        def __init__(self, **kwargs):
            captured["ek_reader"] = kwargs

        def read_public_key_sha256(self):
            return config.tpm_ek_public_sha256

    class FakeCounter:
        def __init__(self, **kwargs):
            captured["counter"] = kwargs

    class FakeAccumulator:
        def __init__(self, **kwargs):
            captured["accumulator"] = kwargs

    class FakeGuard:
        def __init__(self, backend, **kwargs):
            captured["guard"] = (backend, kwargs)

        def read_latest(self):
            captured["startup_read"] = True
            return b"verified-head"

    sentinel = object()
    monkeypatch.setattr(
        service.SQLiteMonotonicAnchorStore,
        "from_private_key_file",
        classmethod(fake_from_private_key_file),
    )
    monkeypatch.setattr(service, "TPM2ToolsEKIdentityReader", FakeEKReader)
    monkeypatch.setattr(service, "TPMNVMonotonicCounter", FakeCounter)
    monkeypatch.setattr(service, "TPMNVExtendAccumulator", FakeAccumulator)
    monkeypatch.setattr(service, "TPMGuardedMonotonicAnchor", FakeGuard)
    monkeypatch.setattr(service, "create_anchor_app", lambda guarded, **kwargs: (sentinel, guarded, kwargs))
    runner = object()
    result = service.build_anchor_app(config, runner=runner)
    assert result[0] is sentinel
    assert captured["ek_reader"]["runner"] is runner
    assert captured["ek_reader"]["algorithm"] == "rsa"
    assert captured["counter"]["runner"] is runner
    assert captured["accumulator"]["runner"] is runner
    guarded_kwargs = captured["guard"][1]
    assert guarded_kwargs["authorize_tpm_advance"]() is False
    assert guarded_kwargs["genesis_extend_value"] == config.genesis_extend_value
    assert captured["startup_read"] is True


def test_systemd_socket_activation_requires_exactly_one_fd_and_current_pid():
    service.validate_systemd_socket_activation({"LISTEN_PID": "123", "LISTEN_FDS": "1"}, pid=123)
    with pytest.raises(RuntimeError, match="systemd socket-activation"):
        service.validate_systemd_socket_activation({"LISTEN_PID": "123", "LISTEN_FDS": "2"}, pid=123)
    with pytest.raises(RuntimeError, match="systemd socket-activation"):
        service.validate_systemd_socket_activation({"LISTEN_PID": "999", "LISTEN_FDS": "1"}, pid=123)


def test_deployment_templates_enforce_dedicated_tpm_and_proxy_boundaries():
    root = Path(__file__).resolve().parents[1] / "deploy" / "anchor"
    unit = (root / "systemd" / "assistx-anchor.service").read_text()
    socket_unit = (root / "systemd" / "assistx-anchor.socket").read_text()
    udev = (root / "udev" / "70-assistx-anchor-tpm.rules").read_text()
    apparmor = (root / "apparmor" / "assistx-anchor.profile").read_text()
    sysusers = (root / "sysusers.d" / "assistx-anchor.conf").read_text()
    nginx = (root / "nginx" / "assistx-anchor.conf.example").read_text()
    config_example = json.loads((root / "config" / "anchor.json.example").read_text())

    for expected in (
        "User=assistx-anchor",
        "Group=assistx-anchor",
        "RefuseManualStart=yes",
        "SupplementaryGroups=assistx-tpm",
        "AppArmorProfile=assistx-anchor",
        "Environment=PYTHONDONTWRITEBYTECODE=1",
        "PrivateDevices=no",
        "DevicePolicy=closed",
        "DeviceAllow=/dev/tpmrm0 rw",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "RestrictAddressFamilies=AF_UNIX",
        "ReadOnlyPaths=/etc/assistx-anchor",
    ):
        assert expected in unit
    assert "ListenStream=/run/assistx-anchor/anchor.sock" in socket_unit
    assert "SocketGroup=assistx-anchor-proxy" in socket_unit
    assert "SocketMode=0660" in socket_unit
    assert 'SUBSYSTEM=="tpmrm", KERNEL=="tpmrm0", GROUP="assistx-tpm", MODE="0660"' in udev
    assert 'KERNEL=="tpm0"' not in udev
    assert "/dev/tpmrm0 rw" in apparmor
    assert "deny /dev/tpm0 rw" in apparmor
    assert "unix (accept, send, receive) type=stream" in apparmor
    assert "/{usr/,}bin/tpm2_createek rix" in apparmor
    assert "/{usr/,}sbin/tpm2_createek rix" in apparmor
    assert "deny /var/lib/assistx-anchor/private/** w" in apparmor
    assert "g assistx-tpm" in sysusers and "g assistx-anchor-proxy" in sysusers
    assert "ssl_verify_client on" in nginx
    assert "$ssl_client_escaped_cert" in nginx and "$ssl_client_verify" in nginx
    assert "/run/assistx-anchor/anchor.sock" in nginx
    assert config_example["tpm_advancement_authorized"] is False


def test_uvicorn_unix_socket_scope_is_compatible_with_pinned_proxy_authorizer(tmp_path):
    pem, fingerprint = client_certificate()
    escaped = urllib.parse.quote_from_bytes(pem, safe="")
    authorize = service.make_mtls_authorizer(fingerprint)
    app = FastAPI()

    @app.get("/authorization")
    def authorization(request: Request):
        return {"authorized": authorize(request), "peer": request.scope.get("client")}

    socket_path = tmp_path / "anchor.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(socket_path))
    listener.listen(128)
    source_fd = os.dup(listener.fileno())
    listener.close()
    try:
        saved_fd = os.dup(3)
    except OSError:
        saved_fd = None
    os.dup2(source_fd, 3)
    os.close(source_fd)
    os.set_inheritable(3, True)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            fd=3,
            log_level="critical",
            access_log=False,
            lifespan="off",
            proxy_headers=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.02)
        assert server.started
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=str(socket_path)),
            base_url="http://localhost",
        ) as client:
            response = client.get(
                "/authorization",
                headers={
                    "X-AssistX-Client-Verify": "SUCCESS",
                    "X-AssistX-Client-Cert": escaped,
                },
            )
        assert response.status_code == 200
        assert response.json() == {"authorized": True, "peer": None}
    finally:
        server.should_exit = True
        thread.join(timeout=3)
        assert not thread.is_alive()
        try:
            os.close(3)
        except OSError:
            pass
        if saved_fd is not None:
            os.dup2(saved_fd, 3)
            os.close(saved_fd)


def test_main_uses_only_systemd_fd3_and_disables_proxy_header_trust(monkeypatch):
    import uvicorn as uvicorn_module

    captured = {}
    sentinel_config = object()
    sentinel_app = object()
    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_FDS", "1")
    monkeypatch.setenv("ASSISTX_ANCHOR_CONFIG", "/etc/assistx-anchor/anchor.json")
    monkeypatch.setattr(service, "load_service_config", lambda path: sentinel_config)
    monkeypatch.setattr(service, "build_anchor_app", lambda config: sentinel_app)
    monkeypatch.setattr(uvicorn_module, "run", lambda app, **kwargs: captured.update(app=app, **kwargs))
    service.main()
    assert captured["app"] is sentinel_app
    assert captured["fd"] == 3
    assert captured["workers"] == 1
    assert captured["proxy_headers"] is False
    assert captured["access_log"] is False
    assert captured["server_header"] is False


def test_build_app_fails_before_opening_anchor_database_on_wrong_ek_identity(monkeypatch):
    config = service.parse_service_config(service_config_mapping())
    calls = []

    class WrongEKReader:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def read_public_key_sha256(self):
            return "f" * 64

    def forbidden_store_open(*_args, **_kwargs):
        raise AssertionError("anchor database must not open before EK identity is verified")

    monkeypatch.setattr(service, "TPM2ToolsEKIdentityReader", WrongEKReader)
    monkeypatch.setattr(
        service.SQLiteMonotonicAnchorStore,
        "from_private_key_file",
        forbidden_store_open,
    )
    with pytest.raises(Exception, match="TPM EK public-key fingerprint"):
        service.build_anchor_app(config)
    assert calls[0]["algorithm"] == "rsa"
