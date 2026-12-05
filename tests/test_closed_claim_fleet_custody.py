"""Synthetic historical owner inventory; real signed evidence and ledger reads."""
from dataclasses import replace
import json
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from assistx.closed_claim_fleet_custody import *
from assistx.closed_claim_attempt_census import read_closed_claim_census
from test_exact_loop_checkpoint import lab as checkpoint_lab
from test_mobile_physical_execution import host
from test_inference_attempt_recovery import recoverable
from test_inference_attempt_witness import anchored
from test_inference_dispatch_fence import lab

@pytest.fixture
def closed(recoverable):
    ledger,_,grant,_,_,_=recoverable
    ledger.revoke(grant)
    return read_closed_claim_census(ledger,grant)

def setup(census):
    keys=[Ed25519PrivateKey.generate(),Ed25519PrivateKey.generate()]
    pins=[RuntimePin("runtime",i+1,"a"*64,2,key.public_key()) for i,key in enumerate(keys)]
    digest=inventory_digest(pins)
    challenge="d"*64
    def sign(index,**changes):
        pin=pins[index]
        obs=LocalCustody(pin.runtime_id,pin.generation,pin.owner_receipt_sha256,pin.capacity,((0,1,False),(1,2,False)))
        doc=json.loads(observation_document(pin=pin,observation=obs,census=census,inventory_sha256=digest,
                   challenge=challenge,issued_at_ms=99000,expires_at_ms=105000))
        raw=canonical({**doc,**changes})
        return RuntimeCustodyProof(raw,keys[index].sign(DOMAIN+raw))
    kw=dict(census=census,pins=pins,proofs=[sign(0),sign(1)],challenge=challenge,
            verify_inventory=lambda c,h:c==census and h==digest,clock_ms=lambda:100000)
    return kw,sign

def test_exact_historical_set(closed):
    kw,sign=setup(closed)
    assert verify_fleet_custody(**kw)
    assert verify_fleet_custody(**{**kw,"proofs":list(reversed(kw["proofs"]))})
    assert not verify_fleet_custody(**{**kw,"proofs":[sign(0)]})
    assert not verify_fleet_custody(**{**kw,"proofs":[sign(0),sign(0)]})
    assert not verify_fleet_custody(**{**kw,"pins":[kw["pins"][0]],"proofs":[sign(0)]})
    assert not verify_fleet_custody(**{**kw,"verify_inventory":lambda *_:1})

@pytest.mark.parametrize("changes",[
    {"challenge":"f"*64},{"claim_key":"f"*64},{"census_sha256":"f"*64},
    {"inventory_sha256":"f"*64},{"expires_at_ms":100000},{"issued_at_ms":100001},
    {"slots":[[0,1,False],[1,2,True]]},{"slots":[[0,1,False]]},
    {"slots":[[0,True,False],[1,2,False]]},{"slots":[[0,1,0],[1,2,False]]}])
def test_signed_but_invalid_observation(closed,changes):
    kw,sign=setup(closed)
    assert not verify_fleet_custody(**{**kw,"proofs":[sign(0,**changes),sign(1)]})

def test_forged_owner_and_changed_inventory(closed):
    kw,sign=setup(closed)
    bad=replace(sign(0),signature=sign(1).signature)
    assert not verify_fleet_custody(**{**kw,"proofs":[bad,sign(1)]})
    calls=iter([True,False])
    assert not verify_fleet_custody(**{**kw,"verify_inventory":lambda *_:next(calls)})

def test_real_closed_claim_composition(recoverable,checkpoint_lab):
    f=checkpoint_lab
    ledger,token,grant,_,_,_=recoverable
    kwargs=dict(request_id=f["request_id"],model="local/model",input_tokens=10,
                output_tokens=10,dispatch=f["dispatch"])
    ledger.reserve(token,**kwargs)
    ledger.consume_dispatch(token,**kwargs)
    f["begin"]()
    f["finish"]()
    ledger.revoke(grant)
    census=read_closed_claim_census(ledger,grant)
    cp=f["reopen"]()
    key=Ed25519PrivateKey.generate()
    pin=RuntimePin(cp.target.runtime_id,cp.target.runtime_generation,"a"*64,1,key.public_key())
    obs=LocalCustody(pin.runtime_id,pin.generation,pin.owner_receipt_sha256,1,((0,cp.binding.epoch,False),))
    inv=inventory_digest([pin])
    raw=observation_document(pin=pin,observation=obs,census=census,inventory_sha256=inv,
                 challenge="d"*64,issued_at_ms=99000,expires_at_ms=105000)
    proof=RuntimeCustodyProof(raw,key.sign(DOMAIN+raw))
    doc=canonical(dict(task_id=grant.task_id,claim_id=grant.claim_id,agent_id=grant.agent_id,
        owner_issuer=grant.owner_issuer,owner_subject=grant.owner_subject,generation=grant.projection_generation,
        census_sha256=census.sha256,checkpoint_sha256="b"*64))
    kw=dict(ledger=ledger,grant=grant,document=doc,checkpoints=[cp],pins=[pin],proofs=[proof],challenge="d"*64,
        verify_inventory=lambda c,h:c==census and h==inv,
        verify_recovery_checkpoint=lambda c,rows,h:c==census and len(rows)==1 and h=="b"*64,clock_ms=lambda:100000)
    assert verify_release_census(**kw)
    assert not verify_release_census(**{**kw,"checkpoints":[]})
    assert not verify_release_census(**{**kw,"proofs":[]})
    assert not verify_release_census(**{**kw,"verify_recovery_checkpoint":lambda *_:False})
    (cp.root/"response.bin").write_bytes(b"changed")
    assert not verify_release_census(**kw)
