"""Real disposable host slot ledger and witnessed mobile permit storage."""
import hashlib
import sqlite3
import time
from dataclasses import replace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.fleet_resource_slot_ledger import FencedSlotLedger, SlotLeaseDenied
from assistx.mobile_broker_admission import (
    MobileAdmissionDenied, MobileBrokerAdmission, MobilePermit, canonical,
    identity_from_claim, permit_payload, _DOMAIN,
)
from assistx.mobile_host_lease_check import MobileHostLeaseCheck, slot_binding_from_lease
from test_witnessed_mobile_permit_storage import witnessed, ledger, rows  # noqa: F401
from test_inference_dispatch_fence import lab  # noqa: F401
from test_mobile_broker_admission import harness  # noqa: F401


@pytest.fixture
def host(harness, tmp_path):
    issue, token, payload, target, _, _, _, _, _, verifier = harness
    claims = verifier.decode(token, audience="auto-router")
    directory = tmp_path / "host-slot"
    directory.mkdir(mode=0o700)
    path = directory / "slots.sqlite"
    now = int(time.time()*1000)
    with sqlite3.connect(path) as conn:
        conn.executescript("""
        CREATE TABLE resource_grant (
            id INTEGER PRIMARY KEY, runtime_id TEXT NOT NULL, generation INTEGER NOT NULL,
            capacity INTEGER NOT NULL, owner_receipt_sha256 TEXT NOT NULL,
            expires_at_ms INTEGER NOT NULL, status TEXT NOT NULL, clock_highwater_ms INTEGER NOT NULL);
        CREATE TABLE resource_slot (
            slot INTEGER PRIMARY KEY, fence_epoch INTEGER NOT NULL, token_sha256 TEXT,
            task_id TEXT, claim_id TEXT, lease_expires_at_ms INTEGER NOT NULL);
        """)
        conn.execute("INSERT INTO resource_grant VALUES (1,?,?,?,?,?,?,?)",
                     (target.runtime_id,target.runtime_generation,1,"a"*64,now+120000,"active",now))
        conn.execute("INSERT INTO resource_slot VALUES (0,0,NULL,NULL,NULL,0)")
    path.chmod(0o600)
    slot_ledger = FencedSlotLedger(path, runtime_id=target.runtime_id, generation=target.runtime_generation,
                                   capacity=1, owner_receipt_sha256="a"*64)
    held = [slot_ledger.acquire(claims["task_id"], claims["claim_id"], duration_ms=30000)]
    attest = [True]
    check = MobileHostLeaseCheck(ledger=slot_ledger, verifier=verifier,
        held_lease=lambda:held[0], owner_attest=lambda *args:attest[0])
    return slot_ledger, held, attest, check


def test_signed_dispatch_uses_real_host_lease_and_shared_witness(harness, host, witnessed):
    issue, token, payload, target, _, _, _, _, port, verifier = harness
    authority, witness, _ = witnessed
    slot_ledger, held, attest, check = host
    binding = slot_binding_from_lease(held[0])
    assert binding.lease_token_sha256 == hashlib.sha256(held[0].token.encode("ascii")).hexdigest()
    owner = Ed25519PrivateKey.generate()
    attempt = uuid4().hex
    broker = MobileBrokerAdmission(ledger=port, claim_verifier=verifier, owner_public_key=owner.public_key(),
        authority_id="owner", authority_generation=1, broker_id="broker", broker_generation=1,
        live_check=lambda *_: True, physical_slot_check=check)
    def consume(phase, slot=None):
        now = int(time.time()*1000)
        ident = identity_from_claim(token=token, verifier=verifier, payload=payload,target=target,now_ms=now)
        doc = permit_payload(identity=ident,attempt_id=attempt,phase=phase,
            authority_id="owner",authority_generation=1,broker_id="broker",broker_generation=1,
            permit_id=uuid4().hex,issued_at_ms=now,expires_at_ms=now+10000,
            slot_binding=slot,version=2)
        raw = canonical(doc)
        return broker.consume(token=token,payload=payload,target=target,attempt_id=attempt,
            permit=MobilePermit(raw.decode(),owner.sign(_DOMAIN+raw).hex()),phase=phase,slot_binding=slot)
    consume("preflight")
    for altered in (replace(binding, epoch=binding.epoch+1),
                    replace(binding, lease_token_sha256="b"*64)):
        with pytest.raises(MobileAdmissionDenied):
            consume("dispatch", altered)
    attest[0] = False
    with pytest.raises(MobileAdmissionDenied):
        consume("dispatch", binding)
    attest[0] = True
    assert rows(authority) == (1,0,1) and witness.generation == 1
    consume("dispatch", binding)
    assert rows(authority) == (1,1,2) and witness.generation == 2
    with sqlite3.connect(authority.path) as conn:
        assert conn.execute("SELECT slot_binding_sha256 FROM mobile_reservations").fetchone() == (binding.sha256,)
    with pytest.raises(MobileAdmissionDenied):
        consume("dispatch", binding)


def test_host_lease_renewal_and_release_fence(harness, host):
    _, token, payload, target, _, _, _, _, _, verifier = harness
    slot_ledger, held, _, check = host
    ident = identity_from_claim(token=token,verifier=verifier,payload=payload,target=target,
                                now_ms=int(time.time()*1000))
    binding = slot_binding_from_lease(held[0])
    assert check(token,ident,target,binding)
    held[0] = slot_ledger.renew(held[0],duration_ms=25000)
    assert check(token,ident,target,binding)
    slot_ledger.release(held[0])
    assert not check(token,ident,target,binding)
    held[0] = slot_ledger.acquire(held[0].task_id,held[0].claim_id)
    assert not check(token,ident,target,binding)
    assert check(token,ident,target,slot_binding_from_lease(held[0]))


def test_expired_occupied_slot_not_reclaimed_by_default(host):
    slot_ledger, held, _, _ = host
    with pytest.raises(SlotLeaseDenied):
        slot_ledger.acquire("other-task","other-claim",now_ms=held[0].expires_at_ms+1)


def test_owner_custody_loss_during_check(harness,host):
    _, token, payload, target, _, _, _, _, _, verifier = harness
    slot_ledger, held, _, _ = host
    ident = identity_from_claim(token=token,verifier=verifier,payload=payload,target=target,
                                now_ms=int(time.time()*1000))
    binding = slot_binding_from_lease(held[0])
    def lose(*args):
        slot_ledger.release(held[0])
        return True
    check = MobileHostLeaseCheck(ledger=slot_ledger,verifier=verifier,held_lease=lambda:held[0],owner_attest=lose)
    assert not check(token,ident,target,binding)
