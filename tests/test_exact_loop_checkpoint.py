"""Real filesystem, host ledger and signed SQLite witness qualification.

The provider response and resource ownership are synthetic. No production
witness scopes, credentials, model endpoints or TPM counters are accessed.
"""
from dataclasses import replace
import hashlib
import json
import os
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from assistx.bound_loop_terminal_export import OwnerTerminalExporter, TerminalExportHold
from assistx.exact_loop_checkpoint import ExactLoopCheckpoint, ExactCheckpointHold
from assistx.heavy_agent_graph_witness import SQLiteWitnessAuthority, WitnessBinding
from assistx.inference_attempt_ledger import DispatchBinding
from assistx.mobile_physical_execution import MobileExecutionHold
from test_mobile_physical_execution import host,make_effect,terminal_for,TARGET


@pytest.fixture
def lab(host,tmp_path):
    key=Ed25519PrivateKey.generate()
    witness=SQLiteWitnessAuthority.provision(tmp_path/"witness")
    scope=WitnessBinding("exact-loop-fixture",1,witness.public_key,witness)
    root=tmp_path/"checkpoint"
    root.mkdir(mode=0o700)
    request=b'{"model":"fixture-model","messages":[{"role":"user","content":"fixture"}]}'
    response=b'{"model":"fixture-model","choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"fixture"}}]}'
    dispatch=DispatchBinding(TARGET.runtime_id,"fixture-model",TARGET.artifact_fingerprint[7:],
                            hashlib.sha256(request).hexdigest(),"chat_completions")
    request_id="loop:"+"a"*64
    consumed=dict(request_id=request_id,attempt=1,binding_sha256=dispatch.digest,status="consumed",dispatch_authorized=False)
    box={}
    effect,_,_=make_effect(host,persist=lambda *a:box["cp"].persist(*a),
                           verify=lambda *a:box["cp"].verify_terminal(*a))
    def reopen():
        return ExactLoopCheckpoint(root,witness=scope,dispatch=dispatch,request_id=request_id,
             attempt=1,target=TARGET,binding=effect.binding,execution_id=effect.execution_id)
    cp=box["cp"]=reopen()
    witness.register_scope(scope.checkpoint_id,scope.epoch,cp.identity_sha256)
    def begin():
        cp.begin(request,verify_consumed_and_slot=lambda raw:
            effect.check_lock(effect.lease,TARGET,effect.identity) and
            json.loads(raw)["binding_sha256"]==consumed["binding_sha256"])
        effect.begin_effect()
    def finish():
        obs=terminal_for(effect,response)
        receipt=effect.finish(obs,response)
        return obs,receipt
    def export(obs,receipt,checkpoint=cp):
        exporter=OwnerTerminalExporter(authority_id="fixture-owner",authority_generation=1,
            runtime_id=TARGET.runtime_id,runtime_generation=TARGET.runtime_generation,
            owner_key=key,verify_exact_checkpoint=checkpoint.verify_exact_checkpoint)
        return exporter.export(dispatch=dispatch,request_id=request_id,attempt=1,
            consumed=consumed,request_bytes=request,response_bytes=response,
            observation=obs,receipt=receipt)
    return locals()


def test_durable_exact_terminal_and_reopen(lab):
    cp=lab["cp"]
    lab["begin"]()
    assert cp.witness.read(cp.identity_sha256)["sequence"]==1
    with pytest.raises(ExactCheckpointHold):
        cp.begin(lab["request"],verify_consumed_and_slot=lambda _:True)
    obs,receipt=lab["finish"]()
    assert lab["host"][0].free_slots()==(0,)
    reopened=lab["reopen"]()
    assert reopened.verify_terminal(receipt,obs)
    assert reopened.witness.read(reopened.identity_sha256)["sequence"]==2
    proof=lab["export"](obs,receipt,reopened)
    assert json.loads(proof.document)["response_sha256"]==hashlib.sha256(lab["response"]).hexdigest()
    assert (cp.root/"response.bin").read_bytes()==lab["response"]


def test_refused_consumption_does_not_create_intent(lab):
    cp=lab["cp"]
    with pytest.raises(ExactCheckpointHold):
        cp.begin(lab["request"],verify_consumed_and_slot=lambda _:False)
    assert not (cp.root/"intent.json").exists()
    assert cp.witness.read(cp.identity_sha256) is None
    lab["effect"].close()


@pytest.mark.parametrize("file",["intent.json","terminal.json","response.bin"])
def test_tamper_refuses_recovery_and_export(lab,file):
    lab["begin"]()
    obs,receipt=lab["finish"]()
    (lab["cp"].root/file).write_bytes(b"changed")
    reopened=lab["reopen"]()
    assert not reopened.verify_terminal(receipt,obs)
    with pytest.raises(TerminalExportHold):lab["export"](obs,receipt,reopened)


def test_witness_unavailable_after_effect_retains_slot(lab,monkeypatch):
    lab["begin"]()
    def offline(*_):raise OSError("synthetic outage")
    monkeypatch.setattr(lab["witness"],"compare_and_advance",offline)
    with pytest.raises(MobileExecutionHold):lab["finish"]()
    assert lab["host"][0].free_slots()==()
    assert (lab["cp"].root/"response.bin").exists()
    assert (lab["host"][2]/lab["effect"].marker_name).exists()
    assert lab["cp"].witness.read(lab["cp"].identity_sha256)["sequence"]==1


@pytest.mark.skipif(os.getenv("KIPNERTER_CROSS_REPO_LOOP_TEST")!="1",
                    reason="requires exact router checkout")
def test_real_router_accepts_witnessed_export(lab):
    from auto_router.bound_attempt_broker import PhysicalBinding,PreparedProviderRequest,BoundReceipt
    from auto_router.bound_loop_gateway import LoopTarget,OwnerTerminal
    from auto_router.bound_loop_terminal import BoundLoopTerminalVerifier,SignedTerminal
    lab["begin"]()
    obs,receipt=lab["finish"]()
    proof=lab["export"](obs,receipt)
    d=lab["dispatch"]
    prepared=PreparedProviderRequest(PhysicalBinding(d.runtime_id,d.provider_model,d.artifact_sha256,
        d.payload_sha256,d.route),lab["request"])
    target=LoopTarget("fixture-handle","fixture-alias",d.runtime_id,d.provider_model,d.artifact_sha256,4096)
    reserved=BoundReceipt(lab["request_id"],1,prepared.binding.digest,"reserved")
    terminal=OwnerTerminal(replace(reserved,status="consumed"),lab["response"],
                           SignedTerminal(proof.document,proof.signature))
    cp=lab["reopen"]()
    verifier=BoundLoopTerminalVerifier(authority_id="fixture-owner",authority_generation=1,
        runtime_id=TARGET.runtime_id,runtime_generation=TARGET.runtime_generation,
        owner_key=lab["key"].public_key(),
        verify_checkpoint=lambda raw:cp.verify_exact_checkpoint(raw,receipt,obs,lab["request"],lab["response"]))
    assert verifier(target,prepared,reserved,terminal)
    (cp.root/"response.bin").write_bytes(b"changed")
    assert not verifier(target,prepared,reserved,terminal)
