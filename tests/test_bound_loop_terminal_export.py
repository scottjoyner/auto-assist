"""Exact owner export and router interoperability, using a synthetic witness.

No physical GPU or production credentials are accessed.
"""
from dataclasses import replace
import hashlib
import json
import os
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from assistx.bound_loop_terminal_export import OwnerTerminalExporter,TerminalExportHold,canonical
from assistx.inference_attempt_ledger import DispatchBinding
from test_mobile_physical_execution import host,make_effect,terminal_for,TARGET


@pytest.fixture
def completed(host):
    key=Ed25519PrivateKey.generate()
    request=b'{"model":"fixture-model","messages":[{"role":"user","content":"fixture"}]}'
    response=b'{"model":"fixture-model","choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"fixture"}}]}'
    dispatch=DispatchBinding(TARGET.runtime_id,"fixture-model",TARGET.artifact_fingerprint[7:],
                            hashlib.sha256(request).hexdigest(),"chat_completions")
    request_id="loop:"+"a"*64
    consumed=dict(request_id=request_id,attempt=1,binding_sha256=dispatch.digest,status="consumed",dispatch_authorized=False)
    effect,_,_=make_effect(host)
    effect.begin_effect()
    obs=terminal_for(effect,response)
    receipt=effect.finish(obs,response)
    assert host[0].free_slots()==(0,)
    observed=[]
    def witness(raw,r,o,q,s):
        observed.append(raw)
        doc=json.loads(raw)
        return (r==receipt and o==obs and q==request and s==response
                and doc["request_id"]==request_id and doc["attempt"]==1
                and doc["binding_sha256"]==dispatch.digest)
    exporter=OwnerTerminalExporter(authority_id="fixture-owner",authority_generation=1,
        runtime_id=TARGET.runtime_id,runtime_generation=TARGET.runtime_generation,
        owner_key=key,verify_exact_checkpoint=witness)
    kwargs=dict(dispatch=dispatch,request_id=request_id,attempt=1,consumed=consumed,
                request_bytes=request,response_bytes=response,observation=obs,receipt=receipt)
    return exporter,kwargs,key,observed


def test_export_requires_exact_independent_checkpoint(completed):
    exporter,kwargs,key,observed=completed
    proof=exporter.export(**kwargs)
    doc=json.loads(proof.document)
    assert doc["response_sha256"]==hashlib.sha256(kwargs["response_bytes"]).hexdigest()
    assert observed==[proof.document]
    from assistx.bound_loop_terminal_export import DOMAIN
    key.public_key().verify(proof.signature,DOMAIN+proof.document)
    exporter._verify=lambda *_:1
    with pytest.raises(TerminalExportHold):
        exporter.export(**kwargs)


@pytest.mark.parametrize("change",["request","response","slot","runtime","receipt_root","wrong_attempt","wrong_reservation","nonterminal","unsigned"])
def test_substitution_never_exports(completed,change):
    exporter,kw,_,_=completed
    kw=dict(kw)
    if change=="request":kw["request_bytes"]+=b" "
    if change=="response":kw["response_bytes"]+=b" "
    if change=="slot":kw["observation"]=replace(kw["observation"],slot=1)
    if change=="runtime":kw["observation"]=replace(kw["observation"],runtime_generation=8)
    if change=="receipt_root":kw["receipt"]=replace(kw["receipt"],witness_root_sha256="0"*64)
    if change=="wrong_attempt":
        kw["attempt"]=2
        kw["consumed"]={**kw["consumed"],"attempt":2}
    if change=="wrong_reservation":
        kw["request_id"]="loop:"+"b"*64
        kw["consumed"]={**kw["consumed"],"request_id":kw["request_id"]}
    if change=="nonterminal":kw["observation"]=replace(kw["observation"],terminal=False)
    if change=="unsigned":kw["receipt"]=replace(kw["receipt"],signature="")
    with pytest.raises(TerminalExportHold):
        exporter.export(**kw)


@pytest.mark.skipif(os.getenv("KIPNERTER_CROSS_REPO_LOOP_TEST")!="1",
                    reason="requires exact Auto-Router checkout")
def test_owner_export_is_accepted_by_actual_router(completed):
    from auto_router.bound_attempt_broker import PhysicalBinding,PreparedProviderRequest,BoundReceipt
    from auto_router.bound_loop_gateway import LoopTarget,OwnerTerminal
    from auto_router.bound_loop_terminal import BoundLoopTerminalVerifier,SignedTerminal
    exporter,kw,key,observed=completed
    proof=exporter.export(**kw)
    dispatch=kw["dispatch"]
    prepared=PreparedProviderRequest(PhysicalBinding(dispatch.runtime_id,dispatch.provider_model,
                  dispatch.artifact_sha256,dispatch.payload_sha256,dispatch.route),kw["request_bytes"])
    target=LoopTarget("fixture-handle","fixture-alias",dispatch.runtime_id,dispatch.provider_model,dispatch.artifact_sha256,4096)
    reserved=BoundReceipt(kw["request_id"],1,prepared.binding.digest,"reserved")
    terminal=OwnerTerminal(replace(reserved,status="consumed"),kw["response_bytes"],SignedTerminal(proof.document,proof.signature))
    verifier=BoundLoopTerminalVerifier(authority_id="fixture-owner",authority_generation=1,
        runtime_id=TARGET.runtime_id,runtime_generation=TARGET.runtime_generation,owner_key=key.public_key(),
        verify_checkpoint=lambda raw:raw in observed)
    assert verifier(target,prepared,reserved,terminal)
    assert not verifier(target,prepared,reserved,replace(terminal,response_bytes=b"changed"))
