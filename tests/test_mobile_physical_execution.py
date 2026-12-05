import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import replace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from assistx import executor_security as auth, mobile_agent_routes as mobile
from assistx.fleet_resource_slot_ledger import FencedSlotLedger
from assistx.mobile_broker_admission import (
    MobileAdmissionIdentity,
    MobileTarget,
    identity_from_claim,
)
from assistx.mobile_physical_execution import (
    MobileExecutionHold,
    MobilePhysicalEffectLease,
    MobileTerminalObservation,
    MobileTerminalPersistenceReceipt,
)
from assistx.mobile_physical_lease_check import MobilePhysicalLeaseCheck, binding_from_lease
from assistx.mobile_request_digest import mobile_request_digest
from test_owner_signed_router_contract import NativeMemoryFake, task, token_response, OWNER_A

OWNER = "a" * 64
RUNTIME = "mobile-runtime"
GENERATION = 7
TARGET = MobileTarget(RUNTIME, GENERATION, "sha256:" + "b" * 64)
IDENTITY = MobileAdmissionIdentity("c" * 64, "d" * 64, "e" * 64, "f" * 64)
RESPONSE = b'{"choices":[{"message":{"role":"assistant","content":"ok"}}]}'


@pytest.fixture
def host(tmp_path):
    ledger_dir = tmp_path / "ledger"
    ledger_dir.mkdir(mode=0o700)
    path = ledger_dir / "slots.sqlite"
    now = int(time.time() * 1000)
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE resource_grant (
                id INTEGER PRIMARY KEY, runtime_id TEXT NOT NULL, generation INTEGER NOT NULL,
                capacity INTEGER NOT NULL, owner_receipt_sha256 TEXT NOT NULL,
                expires_at_ms INTEGER NOT NULL, status TEXT NOT NULL, clock_highwater_ms INTEGER NOT NULL
            );
            CREATE TABLE resource_slot (
                slot INTEGER PRIMARY KEY, fence_epoch INTEGER NOT NULL, token_sha256 TEXT,
                task_id TEXT, claim_id TEXT, lease_expires_at_ms INTEGER NOT NULL
            );
        """)
        conn.execute(
            "INSERT INTO resource_grant VALUES (1,?,?,?,?,?,?,?)",
            (RUNTIME, GENERATION, 1, OWNER, now + 120_000, "active", now - 1),
        )
        conn.execute("INSERT INTO resource_slot VALUES (0,0,NULL,NULL,NULL,0)")
    path.chmod(0o600)
    ledger = FencedSlotLedger(
        path, runtime_id=RUNTIME, generation=GENERATION, capacity=1,
        owner_receipt_sha256=OWNER,
    )
    lease = ledger.acquire("task-mobile", "claim-mobile", duration_ms=10_000)
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir(mode=0o700)
    return ledger, lease, marker_dir


def make_effect(host, *, persist=None, verify=None, cancel=None,
                heartbeat_seconds=5.0, lease_duration_ms=25_000,
                owner_check=None):
    ledger, lease, marker_dir = host
    events = []
    cancelled = threading.Event()

    def owner(*args):
        return True if owner_check is None else owner_check(*args)

    def persist_default(execution_id, target, identity, binding, terminal, response):
        events.append("persist")
        return receipt_for(execution_id, target, binding, terminal)

    def verify_default(receipt, terminal):
        events.append("verify")
        return True

    effect = MobilePhysicalEffectLease(
        ledger=ledger,
        lease=lease,
        target=TARGET,
        identity=IDENTITY,
        marker_directory=marker_dir,
        owner_check=owner,
        persist_terminal=persist or persist_default,
        verify_terminal=verify or verify_default,
        cancel_upstream=lambda execution_id: cancelled.set(),
        lease_duration_ms=lease_duration_ms,
        heartbeat_seconds=heartbeat_seconds,
    )
    return effect, events, cancelled


def receipt_for(execution_id, target, binding, terminal):
    target_sha = hashlib.sha256(
        json.dumps({
            "runtime_id": target.runtime_id,
            "runtime_generation": target.runtime_generation,
            "artifact_fingerprint": target.artifact_fingerprint,
        }, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return MobileTerminalPersistenceReceipt(
        journal_id=uuid4().hex,
        execution_id=execution_id,
        target_sha256=target_sha,
        slot_binding_sha256=binding.sha256,
        response_sha256=terminal.response_sha256,
        persisted_at_ms=int(time.time() * 1000),
        witness_generation=1,
        witness_root_sha256="9" * 64,
        signature="8" * 128,
        durable=True,
    )


def terminal_for(effect, response=RESPONSE, **changes):
    lease = effect.lease
    fields = dict(
        execution_id=effect.execution_id,
        runtime_id=lease.runtime_id,
        runtime_generation=lease.generation,
        artifact_fingerprint=effect.target.artifact_fingerprint,
        slot=lease.slot,
        epoch=lease.epoch,
        lease_token_sha256=effect.binding.lease_token_sha256,
        response_sha256=hashlib.sha256(response).hexdigest(),
        finish_reason="stop",
        terminal=True,
    )
    fields.update(changes)
    return MobileTerminalObservation(**fields)


def marker_path(effect, host):
    return host[2] / effect.marker_name


def wait_for_lease_renewal(effect, previous_expiry, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if effect.lease.expires_at_ms > previous_expiry:
            return
        if effect.lease_lost.is_set():
            break
        time.sleep(0.01)
    pytest.fail("host lease was not renewed before the bounded test deadline")


def test_terminal_is_persisted_and_independently_verified_before_release(host):
    ledger, _, _ = host
    events = []
    active = {}

    def persist(execution_id, target, identity, binding, terminal, response):
        effect = active["effect"]
        assert marker_path(effect, host).exists()
        ledger.validate_effect(effect.lease)
        events.append("persist")
        return receipt_for(execution_id, target, binding, terminal)

    def verify(receipt, terminal):
        effect = active["effect"]
        assert marker_path(effect, host).exists()
        ledger.validate_effect(effect.lease)
        events.append("verify")
        return True

    effect, _, _ = make_effect(host, persist=persist, verify=verify)
    active["effect"] = effect
    effect.begin_effect()
    marker = marker_path(effect, host)
    assert marker.exists()
    receipt = effect.finish(terminal_for(effect), RESPONSE)
    assert events == ["persist", "verify"]
    assert receipt.execution_id == effect.execution_id
    assert not marker.exists()
    assert ledger.free_slots() == (0,)


def test_heartbeat_renews_during_generation_and_terminal_persistence(host):
    ledger, _, _ = host
    entered = threading.Event()
    release = threading.Event()

    def persist(execution_id, target, identity, binding, terminal, response):
        entered.set()
        assert release.wait(2)
        return receipt_for(execution_id, target, binding, terminal)

    effect, _, _ = make_effect(
        host, persist=persist, heartbeat_seconds=0.2, lease_duration_ms=10_000
    )
    initial_expiry = effect.lease.expires_at_ms
    effect.begin_effect()
    wait_for_lease_renewal(effect, initial_expiry)
    assert not effect.lease_lost.is_set()
    effect._validate_live()
    terminal = terminal_for(effect)
    result = {}

    def complete():
        try:
            result["receipt"] = effect.finish(terminal, RESPONSE)
        except Exception as exc:
            result["error"] = exc

    worker = threading.Thread(target=complete)
    worker.start()
    assert entered.wait(1), repr(result.get("error"))
    during_persist_expiry = effect.lease.expires_at_ms
    wait_for_lease_renewal(effect, during_persist_expiry)
    release.set()
    worker.join(2)
    assert not worker.is_alive()
    assert "error" not in result, repr(result.get("error"))
    assert result["receipt"].execution_id == effect.execution_id
    assert ledger.free_slots() == (0,)


def test_heartbeat_failure_requests_cancel_but_retains_slot_and_marker(host):
    ledger, _, _ = host
    effect, _, cancelled = make_effect(
        host, heartbeat_seconds=0.03, lease_duration_ms=10_000
    )

    def fail_renewal(*args, **kwargs):
        raise OSError("synthetic lease store failure")

    ledger.renew = fail_renewal
    marker = marker_path(effect, host)
    effect.begin_effect()
    assert effect.lease_lost.wait(1)
    assert cancelled.wait(1)
    effect.close()
    assert marker.exists()
    assert ledger.free_slots() == ()


def test_ambiguous_close_retains_marker_and_blocks_reacquisition(host):
    ledger, lease, marker_dir = host
    effect, _, _ = make_effect(host)
    effect.begin_effect()
    effect.close()
    assert marker_path(effect, host).exists()
    assert ledger.free_slots() == ()
    with pytest.raises(MobileExecutionHold):
        MobilePhysicalEffectLease(
            ledger=ledger, lease=lease, target=TARGET, identity=IDENTITY,
            marker_directory=marker_dir, owner_check=lambda *_: True,
            persist_terminal=lambda *_: None, verify_terminal=lambda *_: True,
            cancel_upstream=lambda *_: None,
        )


def test_pre_effect_refusal_releases_lease_and_marker(host):
    ledger, _, _ = host
    effect, _, _ = make_effect(host)
    marker = marker_path(effect, host)
    assert marker.exists()
    effect.close()
    assert not marker.exists()
    assert ledger.free_slots() == (0,)


def test_terminal_persistence_failure_never_releases_physical_slot(host):
    ledger, _, _ = host

    def fail(*args):
        raise OSError("synthetic journal unavailable")

    effect, _, _ = make_effect(host, persist=fail)
    effect.begin_effect()
    marker = marker_path(effect, host)
    with pytest.raises(MobileExecutionHold):
        effect.finish(terminal_for(effect), RESPONSE)
    assert marker.exists()
    assert ledger.free_slots() == ()


def test_invalid_terminal_identity_never_releases_physical_slot(host):
    ledger, _, _ = host
    effect, events, _ = make_effect(host)
    effect.begin_effect()
    marker = marker_path(effect, host)
    bad = terminal_for(effect, epoch=effect.lease.epoch + 1)
    with pytest.raises(MobileExecutionHold):
        effect.finish(bad, RESPONSE)
    assert events == []
    assert marker.exists()
    assert ledger.free_slots() == ()


def test_independent_terminal_receipt_rejection_retains_slot(host):
    ledger, _, _ = host
    effect, _, _ = make_effect(host, verify=lambda *_: False)
    effect.begin_effect()
    marker = marker_path(effect, host)
    with pytest.raises(MobileExecutionHold):
        effect.finish(terminal_for(effect), RESPONSE)
    assert marker.exists()
    assert ledger.free_slots() == ()


def test_mobile_physical_lease_check_callback_includes_exact_effect_lock(host):
    effect, _, _ = make_effect(host)
    assert effect.check_lock(effect.lease, TARGET, IDENTITY)
    assert not effect.check_lock(
        replace(effect.lease, epoch=effect.lease.epoch + 1), TARGET, IDENTITY
    )
    effect.close()


def test_live_effect_lock_excludes_second_coordinator(host):
    ledger, lease, marker_dir = host
    effect, _, _ = make_effect(host)
    with pytest.raises(MobileExecutionHold):
        MobilePhysicalEffectLease(
            ledger=ledger, lease=lease, target=TARGET, identity=IDENTITY,
            marker_directory=marker_dir, owner_check=lambda *_: True,
            persist_terminal=lambda *_: None, verify_terminal=lambda *_: True,
            cancel_upstream=lambda *_: None,
        )
    effect.close()


def test_marker_tampering_is_detected_and_retained(host):
    ledger, _, _ = host
    effect, _, _ = make_effect(host)
    effect.begin_effect()
    marker = marker_path(effect, host)
    marker.write_text("{}")
    assert not effect.check_lock(effect.lease, TARGET, IDENTITY)
    effect.close()
    assert marker.exists()
    assert ledger.free_slots() == ()





def test_real_mobile_physical_lease_checker_uses_held_effect_lock(monkeypatch, tmp_path):
    monkeypatch.setenv("ASSISTX_REQUIRE_OWNER_BINDING", "true")
    monkeypatch.setenv("ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN", "synthetic-bootstrap-only")
    monkeypatch.setenv("KIPNERTER_MOBILE_MODEL_HANDLE_SECRET", "synthetic-test-only")
    key = Ed25519PrivateKey.generate()
    codec = auth.ExecutorTokenCodec(private_key=key, key_id="test-mobile")
    verifier = auth.ExecutorTokenCodec(public_key=key.public_key(), key_id="test-mobile")
    monkeypatch.setattr(
        auth.ExecutorTokenCodec, "signer_from_env",
        classmethod(lambda cls: codec),
    )
    artifact = "sha256:" + "a" * 64
    handle = mobile._mobile_model_handle({"artifact_fingerprint": artifact})
    now = int(time.time() * 1000)
    monkeypatch.setattr(
        mobile, "_current_runtime_projection",
        lambda: {
            "generation": 81,
            "expires_at_ms": now + 60_000,
            "providers": [{"models": [{"artifact_fingerprint": artifact, "alias": "auto/local"}]}],
        },
    )
    payload = mobile._mobile_model_router_payload(
        mobile.MobileModelChatIn(
            model_handle=handle,
            messages=[{"role": "user", "content": "synthetic"}],
            max_tokens=16,
            stream=False,
        ),
        {"artifact_fingerprint": artifact},
        mobile_request_id="kmr:" + "b" * 32,
    )
    owner_task = task(OWNER_A, claim="claim-alpha")
    owner_task.update(
        kind="mobile_model_inference_v1",
        payload_json=json.dumps(payload),
        mobile_wire_sha256=mobile_request_digest(payload),
    )
    app = FastAPI()
    app.include_router(auth.build_executor_security_router(
        lambda: NativeMemoryFake(owner_task)
    ))
    response = token_response(TestClient(app), claim="claim-alpha")
    assert response.status_code == 200, response.text
    token = response.json()["token"]
    now = int(time.time() * 1000)
    target = MobileTarget("runtime-a", 3, artifact)
    identity = identity_from_claim(
        token=token, verifier=verifier, payload=payload, target=target, now_ms=now
    )
    claims = verifier.decode(token, audience="auto-router")

    root = tmp_path / "mobile-physical-check"
    root.mkdir(mode=0o700)
    db_path = root / "slots.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE resource_grant (
                id INTEGER PRIMARY KEY, runtime_id TEXT NOT NULL, generation INTEGER NOT NULL,
                capacity INTEGER NOT NULL, owner_receipt_sha256 TEXT NOT NULL,
                expires_at_ms INTEGER NOT NULL, status TEXT NOT NULL, clock_highwater_ms INTEGER NOT NULL
            );
            CREATE TABLE resource_slot (
                slot INTEGER PRIMARY KEY, fence_epoch INTEGER NOT NULL, token_sha256 TEXT,
                task_id TEXT, claim_id TEXT, lease_expires_at_ms INTEGER NOT NULL
            );
        """)
        conn.execute(
            "INSERT INTO resource_grant VALUES (1,?,?,?,?,?,?,?)",
            (target.runtime_id, target.runtime_generation, 1, OWNER, now + 120_000, "active", now),
        )
        conn.execute("INSERT INTO resource_slot VALUES (0,0,NULL,NULL,NULL,0)")
    db_path.chmod(0o600)
    ledger = FencedSlotLedger(
        db_path, runtime_id=target.runtime_id, generation=target.runtime_generation,
        capacity=1, owner_receipt_sha256=OWNER,
    )
    lease = ledger.acquire(claims["task_id"], claims["claim_id"], duration_ms=10_000)
    marker_dir = root / "markers"
    marker_dir.mkdir(mode=0o700)
    effect = MobilePhysicalEffectLease(
        ledger=ledger, lease=lease, target=target, identity=identity,
        marker_directory=marker_dir, owner_check=lambda *_: True,
        persist_terminal=lambda *_: None, verify_terminal=lambda *_: True,
        cancel_upstream=lambda *_: None,
    )
    checker = MobilePhysicalLeaseCheck(
        ledger=ledger, verifier=verifier, lease_supplier=lambda: effect.lease,
        effect_lock_check=effect.check_lock,
    )
    assert checker(token, identity, target, binding_from_lease(lease)) is True
    effect.close()
    assert ledger.free_slots() == (0,)

