"""Real host slot and witnessed reservation SQLite files, synthetic owner/witness."""
import sqlite3
import time
from dataclasses import replace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.fleet_resource_slot_ledger import FencedSlotLedger
from assistx.mobile_broker_admission import (
    MobileAdmissionDenied, MobileBrokerAdmission, MobilePermit, canonical,
    identity_from_claim, permit_payload, _DOMAIN,
)
from assistx.mobile_physical_lease_check import MobilePhysicalLeaseCheck, binding_from_lease
from test_mobile_broker_admission import harness  # noqa: F401
from test_witnessed_mobile_permit_storage import witnessed, ledger, rows  # noqa: F401
from test_inference_dispatch_fence import lab  # noqa: F401


@pytest.fixture
def physical(harness, tmp_path):
    issue, token, payload, target, _, _, _, _, port, verifier = harness
    claims = verifier.decode(token, audience="auto-router")
    root = tmp_path / "physical"
    root.mkdir(mode=0o700)
    path = root / "slots.sqlite"
    now = int(time.time()*1000)
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE resource_grant (
              id INTEGER PRIMARY KEY, runtime_id TEXT, generation INTEGER,
              capacity INTEGER, owner_receipt_sha256 TEXT, expires_at_ms INTEGER,
              status TEXT, clock_highwater_ms INTEGER);
            CREATE TABLE resource_slot (
              slot INTEGER PRIMARY KEY, fence_epoch INTEGER, token_sha256 TEXT,
              task_id TEXT, claim_id TEXT, lease_expires_at_ms INTEGER);
        """)
        conn.execute("INSERT INTO resource_grant VALUES (1,?,?,1,?,?, 'active',?)",
                     (target.runtime_id,target.runtime_generation,"a"*64,now+120000,now))
        conn.execute("INSERT INTO resource_slot VALUES (0,0,NULL,NULL,NULL,0)")
    path.chmod(0o600)
    slots = FencedSlotLedger(path,runtime_id=target.runtime_id,
                            generation=target.runtime_generation,capacity=1,
                            owner_receipt_sha256="a"*64)
    held = [slots.acquire(claims["task_id"],claims["claim_id"],duration_ms=25000)]
    custody = [True]
    calls = []
    def custody_check(lease, checked_target, ident):
        calls.append(lease.epoch)
        return custody[0] and lease == held[0] and checked_target == target
    checker = MobilePhysicalLeaseCheck(ledger=slots,verifier=verifier,
                                      lease_supplier=lambda:held[0],effect_lock_check=custody_check)
    return slots,held,custody,calls,checker


def test_strict_owner_mode_is_mandatory_for_physical_validation(harness, physical, monkeypatch):
    _, token, payload, target, _, _, _, _, _, verifier = harness
    _, held, _, _, check = physical
    identity = identity_from_claim(token=token,verifier=verifier,payload=payload,target=target,
                                  now_ms=int(time.time()*1000))
    binding = binding_from_lease(held[0])
    assert check(token,identity,target,binding)
    monkeypatch.setenv("ASSISTX_REQUIRE_OWNER_BINDING","false")
    assert not check(token,identity,target,binding)


def test_real_host_lease_checker_rejects_substitution_and_revocation(harness, physical):
    _, token, payload, target, _, _, _, _, _, verifier = harness
    slots, held, custody, calls, check = physical
    identity = identity_from_claim(token=token,verifier=verifier,payload=payload,target=target,
                                  now_ms=int(time.time()*1000))
    binding = binding_from_lease(held[0])
    assert check(token,identity,target,binding)
    for changed in (replace(binding,epoch=binding.epoch+1),
                    replace(binding,slot=1),
                    replace(binding,lease_token_sha256="0"*64),
                    replace(binding,runtime_generation=binding.runtime_generation+1)):
        assert not check(token,identity,target,changed)
    assert not check(token,replace(identity,claim_sha256="0"*64),target,binding)
    custody[0] = False
    assert not check(token,identity,target,binding)
    custody[0] = True
    slots.release(held[0])
    assert not check(token,identity,target,binding)
    held[0] = slots.acquire(held[0].task_id,held[0].claim_id,duration_ms=25000)
    assert not check(token,identity,target,binding)
    new = binding_from_lease(held[0])
    assert new.epoch == binding.epoch+1 and check(token,identity,target,new)
    with sqlite3.connect(slots.path) as conn:
        conn.execute("UPDATE resource_grant SET status='HOLD'")
    assert not check(token,identity,target,new)


def test_signed_dispatch_uses_real_host_lease_and_witness(harness, physical, witnessed):
    _, token, payload, target, _, _, _, _, port, verifier = harness
    slots, held, custody, calls, check = physical
    authority,witness,_ = witnessed
    key = Ed25519PrivateKey.generate()
    attempt = uuid4().hex
    broker = MobileBrokerAdmission(ledger=port,claim_verifier=verifier,
        owner_public_key=key.public_key(),authority_id="owner",authority_generation=1,
        broker_id="broker",broker_generation=1,live_check=lambda *_:True,
        physical_slot_check=check)
    def consume(phase, binding=None):
        now = int(time.time()*1000)
        ident = identity_from_claim(token=token,verifier=verifier,payload=payload,target=target,now_ms=now)
        raw = canonical(permit_payload(identity=ident,attempt_id=attempt,phase=phase,
            authority_id="owner",authority_generation=1,broker_id="broker",broker_generation=1,
            permit_id=uuid4().hex,issued_at_ms=now,expires_at_ms=now+10000,
            slot_binding=binding,version=2))
        return broker.consume(token=token,payload=payload,target=target,attempt_id=attempt,
            permit=MobilePermit(raw.decode(),key.sign(_DOMAIN+raw).hex()),phase=phase,slot_binding=binding)
    consume("preflight")
    assert rows(authority)==(1,0,1)
    binding = binding_from_lease(held[0])
    custody[0]=False
    with pytest.raises(MobileAdmissionDenied):
        consume("dispatch",binding)
    assert rows(authority)==(1,0,1) and witness.generation==1
    custody[0]=True
    consume("dispatch",binding)
    assert calls[-2:]==[binding.epoch,binding.epoch]
    with sqlite3.connect(authority.path) as conn:
        assert conn.execute("SELECT slot_binding_sha256 FROM mobile_reservations").fetchone()==(binding.sha256,)
    with pytest.raises(MobileAdmissionDenied):
        consume("dispatch",binding)
    assert rows(authority)==(1,1,2) and witness.generation==2
