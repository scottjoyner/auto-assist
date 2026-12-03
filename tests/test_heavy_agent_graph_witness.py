"""Synthetic witness protocol qualification; never contacts a live broker."""
import base64
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
from threading import Lock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from test_heavy_agent_graph_partition_execution import run_partition_workflow, setup

from assistx.heavy_agent_graph_checkpoint import (
    PartitionCheckpoint,
    PartitionCheckpointHold,
    build_checkpoint_identity,
)
from assistx.heavy_agent_graph_partition_execution import PreDispatchRefusal
from assistx.heavy_agent_graph_witness import (
    BrokerRefusalVerifier,
    SQLiteWitnessAuthority,
    WitnessBinding,
    _canonical,
)


class SyntheticAuthority:
    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        self.head = None
        self.lock = Lock()
        self.fail = None
        self.previous = None

    def signed(self, scope, identity, challenge):
        body = dict(schema="graph-checkpoint-witness.v1", scope=scope,
                    identity_sha256=identity, challenge=challenge, head=self.head)
        response = (body, self.key.sign(_canonical(body)))
        if self.fail == "replay" and self.previous is not None:
            return self.previous
        self.previous = response
        if self.fail == "signature":
            return body, b"\x00"*64
        return response

    def read(self, scope, identity, challenge):
        with self.lock:
            if self.fail == "offline":
                raise OSError("synthetic outage")
            return self.signed(scope, identity, challenge)

    def compare_and_advance(self, scope, identity, expected, proposed, challenge):
        with self.lock:
            if self.head != expected:
                raise ValueError("CAS conflict")
            self.head = proposed
            if self.fail == "lost_ack":
                raise OSError("synthetic lost acknowledgement")
            return self.signed(scope, identity, challenge)


def make(tmp_path):
    args, _, metrics = setup(tmp_path)
    root = tmp_path / "witnessed"
    root.mkdir(mode=0o700)
    authority = SyntheticAuthority()
    binding = WitnessBinding("synthetic-checkpoint", 1,
        authority.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw), authority)
    broker_key = Ed25519PrivateKey.generate()
    broker_verifier = BrokerRefusalVerifier("synthetic-broker", 7,
        broker_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    def open_checkpoint(initialize=False, witness=binding):
        return PartitionCheckpoint(root, contract_sha256=args["contract"].fingerprint,
            grant_sha256=args["bound"].grant.fingerprint, principal=args["principal"],
            plan=args["plan"], model_identifier=args["profiles"][0].model,
            model_artifact_fingerprint=args["model_artifact_fingerprint"],
            initialize=initialize, clock_ms=lambda:1500, witness=witness,
            broker_refusal_verifier=broker_verifier)
    open_checkpoint.broker_key = broker_key
    open_checkpoint.broker_verifier = broker_verifier
    cp = open_checkpoint(True)
    return args, metrics, authority, cp, open_checkpoint


def test_witnessed_end_to_end(tmp_path):
    args, metrics, authority, cp, reopen = make(tmp_path)
    args["checkpoint"] = cp
    assert run_partition_workflow(**args)["status"] == "verified"
    dispatched = metrics["dispatch"]
    args["checkpoint"] = reopen()
    assert run_partition_workflow(**args)["status"] == "verified"
    assert metrics["dispatch"] == dispatched
    assert authority.head["sequence"] == max(s["sequence"] for s in cp.snapshot().values())


def test_older_internally_valid_database_holds(tmp_path):
    args, metrics, authority, cp, reopen = make(tmp_path)
    backup = tmp_path / "older.sqlite"
    shutil.copyfile(cp.path, backup)
    cp.mark_in_flight(args["plan"].fragments[0].work.task_id,attempt_id="a"*32,request_sha256="b"*64)
    shutil.copyfile(backup, cp.path)
    with pytest.raises(PartitionCheckpointHold, match="witness mismatch"):
        reopen()
    assert metrics["dispatch"] == 0


def test_valid_suffix_truncation_holds(tmp_path):
    args, _, _, cp, reopen = make(tmp_path)
    cp.mark_in_flight(args["plan"].fragments[0].work.task_id,attempt_id="a"*32,request_sha256="b"*64)
    with sqlite3.connect(cp.path) as db:
        db.execute("DROP TRIGGER events_no_delete")
        db.execute("DELETE FROM events WHERE sequence=(SELECT MAX(sequence) FROM events)")
    with pytest.raises(PartitionCheckpointHold, match="witness mismatch"):
        reopen()


@pytest.mark.parametrize("failure", ["offline", "signature", "replay"])
def test_witness_failure_holds_before_dispatch(tmp_path, failure):
    args, metrics, authority, cp, reopen = make(tmp_path)
    authority.fail = failure
    with pytest.raises(PartitionCheckpointHold, match="witness unavailable"):
        cp.mark_in_flight(args["plan"].fragments[0].work.task_id,attempt_id="a"*32,request_sha256="b"*64)
    assert metrics["dispatch"] == 0


def test_lost_witness_ack_reconciles_durable_fence_without_retry(tmp_path):
    from assistx.heavy_agent_supervisor import PlanRejected
    args, metrics, authority, cp, reopen = make(tmp_path)
    task=args["plan"].fragments[0].work.task_id
    authority.fail = "lost_ack"
    with pytest.raises(PartitionCheckpointHold, match="advance unavailable"):
        cp.mark_in_flight(task,attempt_id="a"*32,request_sha256="b"*64)
    authority.fail = None
    recovered=reopen()
    assert recovered.snapshot()[task]["state"]=="in_flight"
    args["checkpoint"]=recovered
    args["require_witness"]=True
    with pytest.raises(PlanRejected,match="unresolved"):
        run_partition_workflow(**args)
    assert metrics["dispatch"] == 0


def test_cannot_remove_witness_binding(tmp_path):
    _, _, _, _, reopen = make(tmp_path)
    with pytest.raises(PartitionCheckpointHold, match="identity mismatch"):
        reopen(witness=None)


def test_unattested_refusal_cannot_clear_witnessed_intent(tmp_path):
    args, _, _, cp, reopen = make(tmp_path)
    task = args["plan"].fragments[0].work.task_id
    cp.mark_in_flight(task,attempt_id="a"*32,request_sha256="b"*64)
    with pytest.raises(PartitionCheckpointHold, match="authenticated attempt-bound"):
        cp.mark_not_dispatched(task, "unproven", receipt_id="fake-receipt-1234567890")
    assert reopen().snapshot()[task]["state"] == "in_flight"


def test_witnessed_competing_claims_only_one_wins(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    args, _, authority, cp, reopen = make(tmp_path)
    other = reopen()
    task = args["plan"].fragments[0].work.task_id
    barrier = Barrier(2, timeout=5)
    before = authority.head["sequence"]
    def claim(instance):
        barrier.wait()
        try:
            instance.mark_in_flight(task,attempt_id="c"*32,request_sha256="d"*64)
            return "won"
        except PartitionCheckpointHold:
            return "hold"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(claim, instance) for instance in (cp, other)]
        assert sorted(f.result(timeout=15) for f in results) == ["hold", "won"]
    assert authority.head["sequence"] == before + 1
    assert reopen().snapshot()[task]["state"] == "in_flight"


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_unsafe_sidecar_holds(tmp_path, suffix):
    from pathlib import Path
    _, _, _, cp, reopen = make(tmp_path)
    target = tmp_path / "untrusted-sidecar"
    target.write_text("untrusted")
    sidecar = Path(str(cp.path) + suffix)
    sidecar.symlink_to(target)
    with pytest.raises(PartitionCheckpointHold, match="unsafe checkpoint sidecar"):
        reopen()
    assert target.read_text() == "untrusted"
    assert sidecar.is_symlink()



def refusal_certificate(signer, verifier, attempt, *, plan_sha256, profile_id,
                        task_id=None, request_sha256=None, now_ms=1500,
                        forwarded=False, broker_epoch=None):
    body = {"schema": "broker-refusal.v1", "broker_id": verifier.broker_id,
        "broker_epoch": verifier.epoch if broker_epoch is None else broker_epoch,
        "certificate_id": "certificate-" + attempt.attempt_id,
        "attempt_id": attempt.attempt_id,
        "request_sha256": attempt.request_sha256 if request_sha256 is None else request_sha256,
        "plan_sha256": plan_sha256,
        "task_id": task_id or attempt.work.task_id,
        "profile_id": profile_id,
        "forwarded": forwarded, "reason": "capacity_refusal",
        "issued_at_ms": now_ms, "expires_at_ms": now_ms + 30_000}
    return {"body": body, "signature": base64.b64encode(
        signer.sign(_canonical(body))).decode("ascii")}





def test_broker_refusal_signing_key_loader_requires_private_parent_and_nofollow(tmp_path):
    from assistx.heavy_agent_graph_witness import load_broker_refusal_signing_key

    secure = tmp_path/"secure-broker-key"
    secure.mkdir(mode=0o700)
    seed = b"k"*32
    key_path = secure/"refusal.key"
    key_path.write_bytes(seed)
    key_path.chmod(0o600)
    loaded = load_broker_refusal_signing_key(key_path)
    expected = Ed25519PrivateKey.from_private_bytes(seed)
    assert loaded.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw) == (
        expected.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))

    link = secure/"linked.key"
    link.symlink_to(key_path)
    with pytest.raises(ValueError, match="not a symlink"):
        load_broker_refusal_signing_key(link)

    alias = tmp_path/"secure-alias"
    alias.symlink_to(secure, target_is_directory=True)
    with pytest.raises(ValueError, match="directory"):
        load_broker_refusal_signing_key(alias/"refusal.key")

    insecure = tmp_path/"insecure-broker-key"
    insecure.mkdir(mode=0o755)
    insecure.chmod(0o755)
    insecure_key = insecure/"refusal.key"
    insecure_key.write_bytes(seed)
    insecure_key.chmod(0o600)
    with pytest.raises(ValueError, match="directory"):
        load_broker_refusal_signing_key(insecure_key)


def test_broker_refusal_key_provisioner_is_create_only_and_value_safe(tmp_path):
    import hashlib
    import json
    from pathlib import Path

    parent = tmp_path/"provisioned-broker"
    parent.mkdir(mode=0o700)
    key_path = parent/"refusal.key"
    script = Path(__file__).resolve().parents[1]/"scripts"/"provision_broker_refusal_key.py"
    first = subprocess.run([sys.executable, str(script), "--key-file", str(key_path)],
        text=True, capture_output=True, timeout=10)
    assert first.returncode == 0, first.stderr
    report = json.loads(first.stdout)
    raw = key_path.read_bytes()
    assert len(raw) == 32 and key_path.stat().st_mode & 0o777 == 0o600
    public = Ed25519PrivateKey.from_private_bytes(raw).public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw)
    assert report["public_key_hex"] == public.hex()
    assert report["public_key_sha256"] == hashlib.sha256(public).hexdigest()
    assert raw.hex() not in first.stdout

    second = subprocess.run([sys.executable, str(script), "--key-file", str(key_path)],
        text=True, capture_output=True, timeout=10)
    assert second.returncode != 0
    assert key_path.read_bytes() == raw


def test_witness_service_refuses_public_and_unspecified_bind_addresses(tmp_path):
    from pathlib import Path

    script = Path(__file__).resolve().parents[1]/"scripts"/"graph_checkpoint_witness_service.py"
    for host in ("0.0.0.0", "8.8.8.8", "::"):
        result = subprocess.run([
            sys.executable, str(script), "--directory", str(tmp_path/"unused"),
            "--host", host, "--port", "9443", "--tls-cert", "/unused/server.crt",
            "--tls-key", "/unused/server.key", "--client-ca", "/unused/ca.crt",
            "--allowed-client-sha256", "a"*64],
            text=True, capture_output=True, timeout=10)
        assert result.returncode != 0
        assert "refusing to bind" in result.stderr


def test_real_heavy_slot_broker_signed_refusal_round_trips_through_checkpoint(tmp_path):
    import json
    from dataclasses import replace

    from test_heavy_agent_slot_broker import _make_slot_setup

    from assistx.heavy_agent_slot_broker import HeavySlotBroker

    args, metrics, _, cp, reopen = make(tmp_path)
    args["checkpoint"] = cp
    args["require_witness"] = True
    profile = args["profiles"][0]
    slot_root = tmp_path/"physical-slot-broker"
    slot_root.mkdir(mode=0o700)
    ledger, directory, original_target = _make_slot_setup(slot_root)
    target = replace(original_target,
        pin=replace(original_target.pin,artifact_fingerprint=args["model_artifact_fingerprint"]),
        provider_model=profile.model)
    upstream_calls = []
    broker = HeavySlotBroker(
        ledger, directory, profile, target, lambda *_: True,
        lambda *call: upstream_calls.append(call),
        resource_guard=lambda *_: False,
        refusal_signer=reopen.broker_key,
        refusal_broker_id="synthetic-broker", refusal_epoch=7,
        clock_ms=lambda: 1500)
    args["broker"] = broker

    result = run_partition_workflow(**args)
    assert result["status"] == "hold"
    assert metrics["dispatch"] == 0
    assert upstream_calls == []
    assert all(cp.snapshot()[f.work.task_id]["state"] == "not_dispatched"
               for f in args["plan"].fragments)
    with sqlite3.connect(cp.path) as db:
        rows = db.execute(
            "SELECT payload FROM events WHERE state='not_dispatched'").fetchall()
    certificates = [json.loads(raw)["refusal_certificate"] for (raw,) in rows]
    assert len(certificates) == len(args["plan"].fragments)
    assert all(set(cert) == {"body", "signature"} for cert in certificates)
    assert not list(directory.glob("*.inflight"))

    resumed = reopen()
    assert all(resumed.snapshot()[f.work.task_id]["state"] == "not_dispatched"
               for f in args["plan"].fragments)


def test_signed_attempt_bound_refusal_can_clear_only_its_own_fence(tmp_path):
    args, metrics, _, cp, reopen = make(tmp_path)
    args["checkpoint"] = cp
    args["require_witness"] = True
    first = args["plan"].fragments[0].work.task_id
    original = args["broker"]
    verifier = reopen.broker_verifier
    signer = reopen.broker_key
    def broker(profile, planned, deadline):
        if planned.work.task_id == first:
            cert = refusal_certificate(signer, verifier, planned,
                plan_sha256=args["plan"].plan_sha256, profile_id=profile.profile_id)
            raise PreDispatchRefusal(task_id=planned.work.task_id,
                plan_sha256=args["plan"].plan_sha256, profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],
                receipt_id=cert["body"]["certificate_id"], reason="capacity_refusal",
                certificate=cert)
        return original(profile, planned, deadline)
    args["broker"] = broker
    result = run_partition_workflow(**args)
    assert result["status"] == "hold"
    assert cp.snapshot()[first]["state"] == "not_dispatched"
    assert cp.snapshot()[first]["payload"]["refusal_certificate"]["body"]["attempt_id"]
    assert metrics["dispatch"] == 2


@pytest.mark.parametrize("mutation", ["signature", "task", "request", "plan", "profile",
                                      "epoch", "forwarded", "expired", "outer"])
def test_invalid_signed_refusal_never_clears_dispatch_fence(tmp_path, mutation):
    args, metrics, _, cp, reopen = make(tmp_path)
    args["checkpoint"] = cp
    args["require_witness"] = True
    first = args["plan"].fragments[0].work.task_id
    original = args["broker"]
    verifier = reopen.broker_verifier
    signer = reopen.broker_key
    def broker(profile, planned, deadline):
        if planned.work.task_id == first:
            cert = refusal_certificate(signer, verifier, planned,
                plan_sha256=args["plan"].plan_sha256, profile_id=profile.profile_id)
            body = dict(cert["body"])
            if mutation == "signature":
                cert["signature"] = base64.b64encode(b"\x00"*64).decode()
            else:
                if mutation == "task":
                    body["task_id"] = "another-task"
                if mutation == "request":
                    body["request_sha256"] = "f"*64
                if mutation == "plan":
                    body["plan_sha256"] = "e"*64
                if mutation == "profile":
                    body["profile_id"] = "another-profile"
                if mutation == "epoch":
                    body["broker_epoch"] += 1
                if mutation == "forwarded":
                    body["forwarded"] = True
                if mutation == "expired":
                    body["expires_at_ms"] = 1499
                cert = {"body": body, "signature": base64.b64encode(
                    signer.sign(_canonical(body))).decode()}
            raise PreDispatchRefusal(task_id=(
                    "another-task" if mutation == "outer" else planned.work.task_id),
                plan_sha256=args["plan"].plan_sha256, profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],
                receipt_id=("outer-receipt-00000001" if mutation == "outer"
                            else cert["body"]["certificate_id"]),
                reason="capacity_refusal", certificate=cert)
        return original(profile, planned, deadline)
    args["broker"] = broker
    result = run_partition_workflow(**args)
    row = next(r for r in result["fragments"] if r["task_id"] == first)
    assert row["dispatch_state"] == "ambiguous"
    assert row["safe_to_retry_without_duplicate_inference"] is False
    assert cp.snapshot()[first]["state"] == "ambiguous"


def test_witness_required_rejects_unwitnessed_or_missing_checkpoint(tmp_path):
    args, _, _ = setup(tmp_path)
    args["require_witness"] = True
    with pytest.raises(Exception, match="requires external witness"):
        run_partition_workflow(**args)
    legacy = PartitionCheckpoint
    root = tmp_path / "legacy-required"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    cp = legacy(root, contract_sha256=args["contract"].fingerprint,
        grant_sha256=args["bound"].grant.fingerprint, principal=args["principal"],
        plan=args["plan"], model_identifier=args["profiles"][0].model,
        model_artifact_fingerprint=args["model_artifact_fingerprint"],
        initialize=True, clock_ms=lambda:1500)
    args["checkpoint"] = cp
    with pytest.raises(Exception, match="requires external witness"):
        run_partition_workflow(**args)


def test_durable_sqlite_authority_survives_reopen_and_enforces_cas(tmp_path):
    root = tmp_path / "authority"
    authority = SQLiteWitnessAuthority.provision(root)
    binding = WitnessBinding("durable-checkpoint", 3, authority.public_key, authority)
    identity = "a" * 64
    authority.register_scope("durable-checkpoint", 3, identity)
    assert binding.read(identity) is None
    first = {"sequence": 9, "checksum": "b" * 64}
    binding.advance(identity, None, first)
    reopened = SQLiteWitnessAuthority(root)
    rebound = WitnessBinding("durable-checkpoint", 3, reopened.public_key, reopened)
    assert rebound.read(identity) == first
    second = {"sequence": 10, "checksum": "c" * 64}
    rebound.advance(identity, first, second)
    with pytest.raises(ValueError, match="expected head"):
        rebound.advance(identity, first, {"sequence": 10, "checksum": "d" * 64})
    with pytest.raises(ValueError, match="non-contiguous"):
        rebound.advance(identity, second, {"sequence": 12, "checksum": "d" * 64})
    assert rebound.read(identity) == second


def test_durable_authority_commit_survives_process_sigkill(tmp_path):
    root = tmp_path / "authority"
    authority = SQLiteWitnessAuthority.provision(root)
    identity = "9" * 64
    authority.register_scope("process-restart-checkpoint", 1, identity)
    code = """import os,signal,sys
from assistx.heavy_agent_graph_witness import SQLiteWitnessAuthority,WitnessBinding
root,identity=sys.argv[1],sys.argv[2]
authority=SQLiteWitnessAuthority(root)
binding=WitnessBinding('process-restart-checkpoint',1,authority.public_key,authority)
binding.advance(identity,None,{'sequence':7,'checksum':'8'*64})
os.kill(os.getpid(),signal.SIGKILL)
"""
    env = dict(os.environ, PYTHONPATH=str(__import__("pathlib").Path(__file__).resolve().parents[1] / "src"))
    proc = subprocess.run([sys.executable, "-c", code, str(root), identity],
        env=env, timeout=15, capture_output=True)
    assert proc.returncode == -signal.SIGKILL
    restarted = SQLiteWitnessAuthority(root)
    recovered = WitnessBinding("process-restart-checkpoint", 1,
        restarted.public_key, restarted)
    assert recovered.read(identity) == {"sequence": 7, "checksum": "8" * 64}


def test_mtls_https_witness_service_round_trip_and_client_acl(tmp_path):
    import datetime
    import hashlib
    import ipaddress
    import ssl
    import threading
    from http.server import ThreadingHTTPServer
    from pathlib import Path

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    from assistx.heavy_agent_graph_witness import HTTPSWitnessAuthority

    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
    from graph_checkpoint_witness_service import Handler

    p = tmp_path / "pki"
    p.mkdir(mode=0o700)
    now = datetime.datetime.now(datetime.UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "GraphWitnessTestCA")])
    ca_cert = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
        .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now-datetime.timedelta(minutes=1))
        .not_valid_after(now+datetime.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
            key_encipherment=False, data_encipherment=False, key_agreement=False,
            key_cert_sign=True, crl_sign=True, encipher_only=None, decipher_only=None), critical=True)
        .sign(ca_key, hashes.SHA256()))
    ca_file = p/"ca.crt"
    ca_file.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))

    def issue(name, eku, san=None):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now-datetime.timedelta(minutes=1))
            .not_valid_after(now+datetime.timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([eku]), critical=False))
        if san is not None:
            builder = builder.add_extension(x509.SubjectAlternativeName(san), critical=False)
        cert = builder.sign(ca_key, hashes.SHA256())
        cert_file, key_file = p/f"{name}.crt", p/f"{name}.key"
        cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        key_file.chmod(0o600)
        return cert_file, key_file, cert

    server_cert, server_key, _ = issue("localhost", ExtendedKeyUsageOID.SERVER_AUTH,
        [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    client_cert, client_key, client_obj = issue("authorized-witness-client",
        ExtendedKeyUsageOID.CLIENT_AUTH)
    denied_cert, denied_key, _ = issue("unauthorized-witness-client",
        ExtendedKeyUsageOID.CLIENT_AUTH)
    authority = SQLiteWitnessAuthority.provision(tmp_path/"remote-authority")
    authority.register_scope("https-witness", 1, "f"*64)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.authority = authority
    der = client_obj.public_bytes(serialization.Encoding.DER)
    server.allowed_clients = {hashlib.sha256(der).hexdigest()}
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(server_cert, server_key)
    context.load_verify_locations(cafile=ca_file)
    context.verify_mode = ssl.CERT_REQUIRED
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = HTTPSWitnessAuthority(f"https://localhost:{server.server_port}",
            ca_file=ca_file, client_cert=client_cert, client_key=client_key)
        binding = WitnessBinding("https-witness", 1, authority.public_key, client)
        identity = "f"*64
        assert binding.read(identity) is None
        with pytest.raises(ValueError, match="rejected"):
            binding.read("0"*64)
        head = {"sequence": 1, "checksum": "e"*64}
        binding.advance(identity, None, head)
        assert binding.read(identity) == head
        denied = HTTPSWitnessAuthority(f"https://localhost:{server.server_port}",
            ca_file=ca_file, client_cert=denied_cert, client_key=denied_key)
        with pytest.raises(ValueError, match="rejected"):
            denied.read(binding.identity(), identity, "a"*64)

        # Exercise the complete checkpoint workflow over the remote mTLS
        # witness, not merely the standalone witness read/CAS interface.
        args, _, metrics = setup(tmp_path)
        checkpoint_root = tmp_path/"remote-checkpoint"
        checkpoint_root.mkdir(mode=0o700)
        broker_key = Ed25519PrivateKey.generate()
        verifier = BrokerRefusalVerifier("remote-test-broker", 4,
            broker_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
        checkpoint_binding = WitnessBinding(
            "https-checkpoint-workflow", 1, authority.public_key, client)
        checkpoint_identity = build_checkpoint_identity(
            contract_sha256=args["contract"].fingerprint,
            grant_sha256=args["bound"].grant.fingerprint,
            principal=args["principal"], plan=args["plan"],
            model_identifier=args["profiles"][0].model,
            model_artifact_fingerprint=args["model_artifact_fingerprint"],
            witness=checkpoint_binding, broker_refusal_verifier=verifier)
        checkpoint_identity_sha = __import__("hashlib").sha256(
            _canonical(checkpoint_identity)).hexdigest()
        authority.register_scope("https-checkpoint-workflow", 1, checkpoint_identity_sha)
        checkpoint = PartitionCheckpoint(checkpoint_root,
            contract_sha256=args["contract"].fingerprint,
            grant_sha256=args["bound"].grant.fingerprint,
            principal=args["principal"], plan=args["plan"],
            model_identifier=args["profiles"][0].model,
            model_artifact_fingerprint=args["model_artifact_fingerprint"],
            initialize=True, clock_ms=lambda:1500, witness=checkpoint_binding,
            broker_refusal_verifier=verifier)
        args["checkpoint"] = checkpoint
        args["require_witness"] = True
        assert run_partition_workflow(**args)["status"] == "verified"
        assert metrics["dispatch"] == len(args["plan"].fragments)
        assert checkpoint_binding.read(checkpoint._identity_sha256) == {
            "sequence": max(row["sequence"] for row in checkpoint.snapshot().values()),
            "checksum": checkpoint.snapshot()[max(checkpoint.snapshot(),
                key=lambda task: checkpoint.snapshot()[task]["sequence"])]["checksum"]}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)




def test_operator_scope_registry_prevents_identity_and_epoch_rebinding(tmp_path):
    root = tmp_path/"scope-authority"
    authority = SQLiteWitnessAuthority.provision(root)
    identity = "a"*64
    authority.register_scope("pinned-checkpoint", 4, identity)
    assert authority.register_scope("pinned-checkpoint", 4, identity) == "already_registered"
    binding = WitnessBinding("pinned-checkpoint", 4, authority.public_key, authority)
    assert binding.read(identity) is None
    with pytest.raises(ValueError, match="not operator-provisioned"):
        binding.read("b"*64)
    changed_epoch = WitnessBinding("pinned-checkpoint", 5, authority.public_key, authority)
    with pytest.raises(ValueError, match="not operator-provisioned"):
        changed_epoch.read(identity)
    with pytest.raises(ValueError, match="already pinned differently"):
        authority.register_scope("pinned-checkpoint", 5, identity)
    with pytest.raises(ValueError, match="already pinned differently"):
        authority.register_scope("pinned-checkpoint", 4, "b"*64)


def test_scope_registry_is_append_only_and_schema_checked(tmp_path):
    root = tmp_path/"append-only-scope-authority"
    authority = SQLiteWitnessAuthority.provision(root)
    authority.register_scope("append-only-checkpoint", 1, "e"*64)
    with sqlite3.connect(authority.db_path) as db:
        with pytest.raises(sqlite3.IntegrityError, match="immutable witness scope"):
            db.execute("UPDATE witness_scopes SET epoch=2 WHERE checkpoint_id=?",
                       ("append-only-checkpoint",))
        with pytest.raises(sqlite3.IntegrityError, match="immutable witness scope"):
            db.execute("DELETE FROM witness_scopes WHERE checkpoint_id=?",
                       ("append-only-checkpoint",))
        db.execute("DROP TRIGGER witness_scopes_no_update")
    with pytest.raises(ValueError, match="immutability triggers missing"):
        SQLiteWitnessAuthority(root)


def test_unregistered_scope_cannot_advance_or_read(tmp_path):
    authority = SQLiteWitnessAuthority.provision(tmp_path/"unregistered-authority")
    binding = WitnessBinding("unregistered-checkpoint", 1, authority.public_key, authority)
    with pytest.raises(ValueError, match="not operator-provisioned"):
        binding.read("c"*64)
    with pytest.raises(ValueError, match="not operator-provisioned"):
        binding.advance("c"*64, None, {"sequence": 1, "checksum": "d"*64})


@pytest.mark.parametrize("commit_witness",[False,True])
def test_two_store_sigkill_at_checkpoint_witness_boundary(tmp_path,commit_witness):
    args, _, metrics = setup(tmp_path)
    authority_root = tmp_path/"separate-authority"
    authority = SQLiteWitnessAuthority.provision(authority_root)
    binding = WitnessBinding("two-store-crash-test", 2, authority.public_key, authority)
    checkpoint_root = tmp_path/"two-store-checkpoint"
    checkpoint_root.mkdir(mode=0o700)
    broker_key = Ed25519PrivateKey.generate()
    verifier = BrokerRefusalVerifier("crash-test-broker", 1,
        broker_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    identity = build_checkpoint_identity(
        contract_sha256=args["contract"].fingerprint,
        grant_sha256=args["bound"].grant.fingerprint, principal=args["principal"],
        plan=args["plan"], model_identifier=args["profiles"][0].model,
        model_artifact_fingerprint=args["model_artifact_fingerprint"],
        witness=binding, broker_refusal_verifier=verifier)
    identity_sha256 = __import__("hashlib").sha256(_canonical(identity)).hexdigest()
    authority.register_scope(binding.checkpoint_id, binding.epoch, identity_sha256)
    cp = PartitionCheckpoint(checkpoint_root,
        contract_sha256=args["contract"].fingerprint,
        grant_sha256=args["bound"].grant.fingerprint, principal=args["principal"],
        plan=args["plan"], model_identifier=args["profiles"][0].model,
        model_artifact_fingerprint=args["model_artifact_fingerprint"],
        initialize=True, clock_ms=lambda:1500,
        witness=binding, broker_refusal_verifier=verifier)
    code = """import os,signal,sys
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding,PublicFormat
from assistx.heavy_agent_graph_checkpoint import PartitionCheckpoint
from assistx.heavy_agent_graph_witness import SQLiteWitnessAuthority,WitnessBinding,BrokerRefusalVerifier
from test_heavy_agent_graph_partition_execution import setup
base,authority_root,checkpoint_root,pubhex,brokerhex,commit=sys.argv[1:]
args,_,_=setup(Path(base))
authority=SQLiteWitnessAuthority(authority_root)
binding=WitnessBinding('two-store-crash-test',2,bytes.fromhex(pubhex),authority)
broker_key=Ed25519PrivateKey.from_private_bytes(bytes.fromhex(brokerhex))
verifier=BrokerRefusalVerifier('crash-test-broker',1,
    broker_key.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw))
cp=PartitionCheckpoint(checkpoint_root,contract_sha256=args['contract'].fingerprint,
    grant_sha256=args['bound'].grant.fingerprint,principal=args['principal'],
    plan=args['plan'],model_identifier=args['profiles'][0].model,
    model_artifact_fingerprint=args['model_artifact_fingerprint'],
    clock_ms=lambda:1500,witness=binding,
    broker_refusal_verifier=verifier)
original=authority.compare_and_advance
def commit_or_stop(*a,**kw):
    if commit=='True':
        original(*a,**kw)
    os.kill(os.getpid(),signal.SIGKILL)
authority.compare_and_advance=commit_or_stop
task=args['plan'].fragments[0].work.task_id
cp.mark_in_flight(task,attempt_id='a'*32,request_sha256='b'*64)
"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([
        str(__import__("pathlib").Path(__file__).resolve().parents[1]/"src"),
        str(__import__("pathlib").Path(__file__).resolve().parents[1]/"tests")]))
    proc = subprocess.run([sys.executable, "-c", code, str(tmp_path),
        str(authority_root), str(checkpoint_root), authority.public_key.hex(),
        broker_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()).hex(),
        str(commit_witness)], env=env, timeout=15, capture_output=True)
    assert proc.returncode == -signal.SIGKILL
    task=args["plan"].fragments[0].work.task_id
    if commit_witness:
        assert cp.snapshot()[task]["state"]=="in_flight"
        from assistx.heavy_agent_supervisor import PlanRejected
        args["checkpoint"]=cp
        args["require_witness"]=True
        with pytest.raises(PlanRejected,match="unresolved"):
            run_partition_workflow(**args)
    else:
        with pytest.raises(PartitionCheckpointHold, match="witness mismatch"):
            cp.snapshot()
    assert binding.read(cp._identity_sha256) is not None
    assert metrics["dispatch"]==0


def test_durable_authority_concurrent_cas_has_single_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    root = tmp_path/"cas-authority"
    first = SQLiteWitnessAuthority.provision(root)
    second = SQLiteWitnessAuthority(root)
    b1 = WitnessBinding("cas-race", 1, first.public_key, first)
    b2 = WitnessBinding("cas-race", 1, second.public_key, second)
    identity = "1"*64
    first.register_scope("cas-race", 1, identity)
    proposals = [
        {"sequence": 1, "checksum": "2"*64},
        {"sequence": 1, "checksum": "3"*64},
    ]
    def advance(pair):
        binding, proposed = pair
        try:
            binding.advance(identity, None, proposed)
            return proposed
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(advance, [(b1, proposals[0]), (b2, proposals[1])]))
    winners = [value for value in results if value is not None]
    assert len(winners) == 1
    assert b1.read(identity) == winners[0]



def test_signed_refusal_boolean_epoch_is_not_an_integer_epoch(tmp_path):
    args, _, _, cp, reopen = make(tmp_path)
    args["checkpoint"] = cp
    args["require_witness"] = True
    first = args["plan"].fragments[0].work.task_id
    original = args["broker"]
    verifier, signer = reopen.broker_verifier, reopen.broker_key
    def broker(profile, planned, deadline):
        if planned.work.task_id == first:
            cert = refusal_certificate(signer, verifier, planned,
                plan_sha256=args["plan"].plan_sha256, profile_id=profile.profile_id,
                broker_epoch=True)
            raise PreDispatchRefusal(task_id=first, plan_sha256=args["plan"].plan_sha256,
                profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],
                receipt_id=cert["body"]["certificate_id"],
                reason="capacity_refusal", certificate=cert)
        return original(profile, planned, deadline)
    args["broker"] = broker
    result = run_partition_workflow(**args)
    row = next(r for r in result["fragments"] if r["task_id"] == first)
    assert row["dispatch_state"] == "ambiguous"
    assert cp.snapshot()[first]["state"] == "ambiguous"


def test_valid_refusal_certificate_cannot_be_replayed_for_new_attempt(tmp_path):
    args, _, _, cp, reopen = make(tmp_path)
    args["checkpoint"] = cp
    args["require_witness"] = True
    first = args["plan"].fragments[0].work.task_id
    original = args["broker"]
    verifier, signer = reopen.broker_verifier, reopen.broker_key
    cached = {}
    def first_broker(profile, planned, deadline):
        if planned.work.task_id == first:
            cert = refusal_certificate(signer, verifier, planned,
                plan_sha256=args["plan"].plan_sha256, profile_id=profile.profile_id)
            cached["cert"] = cert
            raise PreDispatchRefusal(task_id=first, plan_sha256=args["plan"].plan_sha256,
                profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],
                receipt_id=cert["body"]["certificate_id"],
                reason="capacity_refusal", certificate=cert)
        return original(profile, planned, deadline)
    args["broker"] = first_broker
    assert run_partition_workflow(**args)["status"] == "hold"
    def replay_broker(profile, planned, deadline):
        if planned.work.task_id == first:
            cert = cached["cert"]
            raise PreDispatchRefusal(task_id=first, plan_sha256=args["plan"].plan_sha256,
                profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],
                receipt_id=cert["body"]["certificate_id"],
                reason="replayed_certificate", certificate=cert)
        return original(profile, planned, deadline)
    args["broker"] = replay_broker
    result = run_partition_workflow(**args)
    row = next(item for item in result["fragments"] if item["task_id"] == first)
    assert row["dispatch_state"] == "ambiguous"
    assert cp.snapshot()[first]["state"] == "ambiguous"



def test_environment_witness_gate_rejects_missing_checkpoint(tmp_path, monkeypatch):
    args, _, _ = setup(tmp_path)
    monkeypatch.setenv("ASSISTX_GRAPH_REQUIRE_WITNESS", "1")
    with pytest.raises(Exception, match="requires external witness"):
        run_partition_workflow(**args)


def test_environment_witness_gate_rejects_invalid_setting(tmp_path, monkeypatch):
    args, _, _ = setup(tmp_path)
    monkeypatch.setenv("ASSISTX_GRAPH_REQUIRE_WITNESS", "yes")
    with pytest.raises(Exception, match="invalid ASSISTX_GRAPH_REQUIRE_WITNESS"):
        run_partition_workflow(**args)


def test_witness_authority_snapshot_restore_is_not_self_protected(tmp_path):
    """Explicit negative qualification: SQLite alone cannot witness its own rollback."""
    root = tmp_path/"rollbackable-authority"
    authority = SQLiteWitnessAuthority.provision(root)
    binding = WitnessBinding("rollbackable-witness", 1, authority.public_key, authority)
    identity = "a"*64
    authority.register_scope("rollbackable-witness", 1, identity)
    backup = tmp_path/"authority-before-advance.sqlite3"
    shutil.copyfile(authority.db_path, backup)
    first = {"sequence": 4, "checksum": "b"*64}
    binding.advance(identity, None, first)
    second = {"sequence": 5, "checksum": "c"*64}
    binding.advance(identity, first, second)
    shutil.copyfile(backup, authority.db_path)
    restored = SQLiteWitnessAuthority(root)
    restored_binding = WitnessBinding("rollbackable-witness", 1,
        restored.public_key, restored)
    # The service signs the stale-but-valid restored state. This is why a
    # separate TPM counter or independently administered witness is mandatory.
    assert restored_binding.read(identity) is None


def test_witnessed_broker_acceptance_crash_never_retries(tmp_path):
    from assistx.heavy_agent_supervisor import PlanRejected
    args, _, metrics = setup(tmp_path)
    authority_root = tmp_path/"accepted-crash-authority"
    authority = SQLiteWitnessAuthority.provision(authority_root)
    binding = WitnessBinding("accepted-crash-checkpoint", 1,
        authority.public_key, authority)
    checkpoint_root = tmp_path/"accepted-crash-checkpoint"
    checkpoint_root.mkdir(mode=0o700)
    broker_key = Ed25519PrivateKey.generate()
    verifier = BrokerRefusalVerifier("accepted-crash-broker", 2,
        broker_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    identity = build_checkpoint_identity(
        contract_sha256=args["contract"].fingerprint,
        grant_sha256=args["bound"].grant.fingerprint,
        principal=args["principal"], plan=args["plan"],
        model_identifier=args["profiles"][0].model,
        model_artifact_fingerprint=args["model_artifact_fingerprint"],
        witness=binding, broker_refusal_verifier=verifier)
    import hashlib
    identity_sha = hashlib.sha256(_canonical(identity)).hexdigest()
    authority.register_scope(binding.checkpoint_id, binding.epoch, identity_sha)
    cp = PartitionCheckpoint(checkpoint_root,
        contract_sha256=args["contract"].fingerprint,
        grant_sha256=args["bound"].grant.fingerprint, principal=args["principal"],
        plan=args["plan"], model_identifier=args["profiles"][0].model,
        model_artifact_fingerprint=args["model_artifact_fingerprint"],
        initialize=True, clock_ms=lambda:1500,
        witness=binding, broker_refusal_verifier=verifier)
    marker = tmp_path/"broker-accepted.marker"
    code = """import os,signal,sys
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding,PublicFormat
from assistx.heavy_agent_graph_checkpoint import PartitionCheckpoint
from assistx.heavy_agent_graph_witness import SQLiteWitnessAuthority,WitnessBinding,BrokerRefusalVerifier
from assistx.heavy_agent_graph_partition_execution import run_partition_workflow
from test_heavy_agent_graph_partition_execution import setup
base,authority_root,checkpoint_root,pubhex,brokerhex,marker=sys.argv[1:]
args,_,_=setup(Path(base))
authority=SQLiteWitnessAuthority(authority_root)
binding=WitnessBinding('accepted-crash-checkpoint',1,bytes.fromhex(pubhex),authority)
broker_key=Ed25519PrivateKey.from_private_bytes(bytes.fromhex(brokerhex))
verifier=BrokerRefusalVerifier('accepted-crash-broker',2,
    broker_key.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw))
cp=PartitionCheckpoint(checkpoint_root,contract_sha256=args['contract'].fingerprint,
    grant_sha256=args['bound'].grant.fingerprint,principal=args['principal'],
    plan=args['plan'],model_identifier=args['profiles'][0].model,
    model_artifact_fingerprint=args['model_artifact_fingerprint'],
    clock_ms=lambda:1500,witness=binding,
    broker_refusal_verifier=verifier)
def accepted_then_crash(profile,planned,deadline):
    with open(marker,'wb') as stream:
        stream.write(b'broker accepted request; terminal outcome unknown')
        stream.flush()
        os.fsync(stream.fileno())
    os.kill(os.getpid(),signal.SIGKILL)
args['checkpoint']=cp
args['require_witness']=True
args['broker']=accepted_then_crash
run_partition_workflow(**args)
"""
    root_path = __import__("pathlib").Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([
        str(root_path/"src"), str(root_path/"tests")]))
    proc = subprocess.run([sys.executable, "-c", code, str(tmp_path),
        str(authority_root), str(checkpoint_root), authority.public_key.hex(),
        broker_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()).hex(),
        str(marker)], env=env, timeout=15, capture_output=True)
    assert proc.returncode == -signal.SIGKILL
    assert marker.read_text().startswith("broker accepted")
    states = cp.snapshot()
    assert any(states[fragment.work.task_id]["state"] == "in_flight"
        for fragment in args["plan"].fragments)
    args["checkpoint"] = cp
    args["require_witness"] = True
    with pytest.raises(PlanRejected, match="previous partition dispatch is unresolved"):
        run_partition_workflow(**args)
    assert metrics["dispatch"] == 0


def test_broker_refusal_key_loader_requires_private_owner_file(tmp_path):
    from cryptography.hazmat.primitives import serialization

    from assistx.heavy_agent_graph_witness import load_broker_refusal_signing_key
    root = tmp_path/"broker-key"
    root.mkdir(mode=0o700)
    key = Ed25519PrivateKey.generate()
    raw = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    path = root/"broker-refusal.key"
    path.write_bytes(raw)
    path.chmod(0o600)
    loaded = load_broker_refusal_signing_key(path)
    assert loaded.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw) == (
        key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    path.chmod(0o644)
    with pytest.raises(ValueError, match="unsafe broker refusal"):
        load_broker_refusal_signing_key(path)
    path.chmod(0o600)
    link = root/"broker-refusal-link.key"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="not a symlink"):
        load_broker_refusal_signing_key(link)



def test_checkpoint_cross_process_lock_is_private_and_no_follow(tmp_path):
    _, _, _, cp, _ = make(tmp_path)
    lock_stat = cp.lock_path.stat()
    assert stat.S_IMODE(lock_stat.st_mode) == 0o600
    target = tmp_path/"lock-target"
    target.write_text("not a lock")
    cp.lock_path.unlink()
    cp.lock_path.symlink_to(target)
    with pytest.raises(PartitionCheckpointHold, match="transaction rejected"):
        cp.snapshot()
    assert target.read_text() == "not a lock"
