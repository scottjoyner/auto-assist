import hashlib
import json
import threading
import time
from dataclasses import replace

import pytest
from test_heavy_agent_graph_capture_context import bind, fixture

from assistx.heavy_agent_capacity import Profile
from assistx.heavy_agent_context import Assignment
from assistx.heavy_agent_delivery import DeliveryStore
from assistx.heavy_agent_graph_partition import plan_partitions
from assistx.heavy_agent_graph_partition_execution import AggregateReview, FragmentReview, run_partition_workflow
from assistx.heavy_agent_supervisor import Completion, PlanRejected
from assistx.lfm3_sensorgraph_evidence import canonical

LIMITS=["historical_projection_only","fragment_scope_only","live_freshness_unverified",
        "global_completeness_unverified","causation_unverified"]

def setup(tmp_path,*,kind="trace",parallel=2):
    g,c,a,b,r=fixture(kind);bound=bind(g,c,a,b,r)
    counter=lambda w:len(w.prompt.encode())//4
    plan=plan_partitions(c,bound,counter,principal="p",authorize=lambda *_:True,
        clock=lambda:1500,context_limit=4096,profile_id="fixture-profile",tokenizer_identity="a"*64,
        token_sequence_sha256=lambda w:hashlib.sha256(w.prompt.encode()).hexdigest())
    profile=Profile("fixture-profile","fixture-model",4096,4096,parallel,1000000,
        99,100,10.0,1.0,True,True,True)
    flags={"allow":True};lock=threading.Lock();metrics={"active":0,"max_active":0,"dispatch":0}
    def auth(principal,grant,binding):
        return flags["allow"] and (principal,grant,binding)==("p",g,bound.binding)
    def count(p,w):return counter(w)
    def broker(p,t,deadline):
        with lock:
            metrics["active"]+=1;metrics["max_active"]=max(metrics["max_active"],metrics["active"])
            metrics["dispatch"]+=1
        try:
            payload=json.loads(t.work.prompt.split("\n",1)[1])
            fragment=payload["fragment"]
            if payload["fragment_encoding"]=="columnar":
                from assistx.heavy_agent_graph_codec import decode_page
                fragment=json.loads(decode_page(fragment))
            records=fragment["projection"]["results"]
            key="node_id" if "node_id" in records[0] else "edge_id"
            ids=[row[key] for row in records]
            obj={"schema":"graph-fragment-result.v1","fragment_sha256":payload["fragment_sha256"],"page_index":payload["page_index"],
                "row_start_inclusive":payload["row_start_inclusive"],
                "row_end_exclusive":payload["row_end_exclusive"],"covered_record_ids":ids,
                "findings":[{"subject_id":ids[0],"claim":"Synthetic local observation",
                             "evidence_record_ids":[ids[0]]}],
                "limitations":LIMITS,"global_completion_claim":False}
            time.sleep(.02)
            answer=canonical(obj).decode()
            return Completion(t.work.task_id,p.profile_id,p.model,answer,t.prompt_tokens,
                          min(t.work.output_tokens,max(20,len(answer.encode())//4)),
                              True,"stop","slot-"+t.work.task_id)
        finally:
            with lock:metrics["active"]-=1
    def review_fragment(contract,plan,fragment,parsed,answer_sha):
        return FragmentReview(contract.fingerprint,plan.plan_sha256,fragment.fragment_sha256,
            fragment.prompt_sha256,answer_sha,"independent-fragment-reviewer",
            "review-"+fragment.work.task_id,True)
    def review_aggregate(contract,plan,aggregate,aggregate_sha):
        assert len(aggregate["covered_record_ids"])==plan.rows
        return AggregateReview(contract.fingerprint,plan.plan_sha256,aggregate_sha,
            "independent-aggregate-reviewer","aggregate-review",True)
    tmp_path.chmod(0o700)
    args=dict(contract=c,bound=bound,plan=plan,principal="p",authorize=auth,
        profiles=[profile],tokenizer_identity="a"*64,
        token_sequence_sha256=lambda w:hashlib.sha256(w.prompt.encode()).hexdigest(),
        count_tokens=count,broker=broker,review_fragment=review_fragment,
        review_aggregate=review_aggregate,store=DeliveryStore(tmp_path),parallel=parallel,
        vram_bytes=2000000,reserve_bytes=100000,seconds=30,clock=lambda:1500,
        model_artifact_fingerprint="sha256:"+"c"*64)
    return args,flags,metrics

def test_parallel_fragments_independently_reviewed_and_aggregated(tmp_path):
    args,flags,metrics=setup(tmp_path)
    result=run_partition_workflow(**args)
    assert result["status"]=="verified" and result["execution"]["completion_count"]==3
    assert metrics["dispatch"]==3 and metrics["max_active"]>=2
    assert result["execution"]["parallel_max_observed"]==2
    bundle=args["store"]._load(result["delivery"]["bundle_sha256"])
    assert bundle["status"]=="verified"
    assert bundle["aggregate"]["record_count"]==101
    assert len(bundle["aggregate"]["covered_record_ids"])==101
    assert bundle["aggregate"]["freshness_verified"] is False
    assert bundle["aggregate"]["global_completion_claim"] is False
    assert bundle["execution"]["model_artifact_fingerprint"]==args["model_artifact_fingerprint"]

@pytest.mark.parametrize("kind",["trace","neighbor"])
def test_both_graph_record_types_execute_with_exact_coverage(tmp_path,kind):
    args,flags,metrics=setup(tmp_path,kind=kind)
    result=run_partition_workflow(**args)
    assert result["status"]=="verified"
    assert args["store"]._load(result["delivery"]["bundle_sha256"])["aggregate"]["record_count"]==101

def test_partial_or_failed_fragment_never_becomes_verified(tmp_path):
    args,flags,metrics=setup(tmp_path)
    original=args["broker"]
    first=args["plan"].fragments[0].work.task_id
    def broker(p,t,d):
        r=original(p,t,d)
        if t.work.task_id==first:
            return replace(r,answer="{}")
        return r
    args["broker"]=broker
    result=run_partition_workflow(**args)
    assert result["status"]=="hold"
    assert args["store"]._load(result["delivery"]["bundle_sha256"])["status"]=="hold"

def test_missing_independent_review_holds_aggregate(tmp_path):
    args,flags,metrics=setup(tmp_path)
    args["review_fragment"]=lambda *a:None
    result=run_partition_workflow(**args)
    assert result["status"]=="hold"
    assert result["aggregate_review"] is None

def test_aggregate_review_rejection_holds(tmp_path):
    args,flags,metrics=setup(tmp_path)
    args["review_aggregate"]=lambda c,p,a,s:AggregateReview(c.fingerprint,p.plan_sha256,s,"reviewer","no",False)
    result=run_partition_workflow(**args)
    assert result["status"]=="hold"

def test_authorization_revocation_after_dispatch_latches_and_no_retry(tmp_path):
    args,flags,metrics=setup(tmp_path)
    original=args["broker"]
    def broker(*a):
        result=original(*a);flags["allow"]=False;return result
    args["broker"]=broker
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==args["parallel"]
    assert not list(tmp_path.glob("*.json"))

def test_tokenizer_drift_and_plan_tampering_hold_before_dispatch(tmp_path):
    args,flags,metrics=setup(tmp_path)
    args["count_tokens"]=lambda p,w:len(w.prompt.encode())//4+1
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==0
    args,flags,metrics=setup(tmp_path)
    args["plan"]=replace(args["plan"],plan_sha256="0"*64)
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==0

def test_parallel_capacity_cannot_exceed_profile_slots(tmp_path):
    args,flags,metrics=setup(tmp_path,parallel=3)
    args["profiles"]=[replace(args["profiles"][0],measured_slots=2)]
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==0

def test_bound_projection_is_reverified_not_trusted_as_a_dataclass(tmp_path):
    from dataclasses import replace
    args,flags,metrics=setup(tmp_path)
    bound=args["bound"]
    page=replace(bound.evidence[1],content=bound.evidence[1].content.replace('"status":"ok"','"status":"error"'))
    args["bound"]=replace(bound,evidence=(bound.evidence[0],page,*bound.evidence[2:]))
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==0

def test_fragment_review_receipts_must_be_unique(tmp_path):
    args,flags,metrics=setup(tmp_path)
    original=args["review_fragment"]
    args["review_fragment"]=lambda c,p,f,x,s:replace(original(c,p,f,x,s),receipt_id="same-review")
    result=run_partition_workflow(**args)
    assert result["status"]=="hold"

def test_aggregate_review_receipt_cannot_reuse_fragment_receipt(tmp_path):
    args,flags,metrics=setup(tmp_path)
    args["review_aggregate"]=lambda c,p,a,s:AggregateReview(c.fingerprint,p.plan_sha256,s,
        "aggregate-reviewer","review-"+p.fragments[0].work.task_id,True)
    result=run_partition_workflow(**args)
    assert result["status"]=="hold"

def test_aggregate_reviewer_exception_publishes_hold_not_verified(tmp_path):
    args,flags,metrics=setup(tmp_path)
    def fail(*_):raise RuntimeError("review unavailable")
    args["review_aggregate"]=fail
    result=run_partition_workflow(**args)
    assert result["status"]=="hold"
    assert args["store"]._load(result["delivery"]["bundle_sha256"])["status"]=="hold"


def test_tokenizer_and_profile_identity_are_plan_bound(tmp_path):
    args,flags,metrics=setup(tmp_path)
    args["tokenizer_identity"]="b"*64
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==0
    args,flags,metrics=setup(tmp_path)
    args["profiles"]=[replace(args["profiles"][0],profile_id="other-profile")]
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==0


def test_same_token_count_with_different_native_token_sequence_holds(tmp_path):
    args,flags,metrics=setup(tmp_path)
    args["token_sequence_sha256"]=lambda w:"f"*64
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==0

def test_partition_context_budget_is_pinned_to_profile_and_dispatch(tmp_path):
    args,flags,metrics=setup(tmp_path)
    args["context_reserve"]=2048
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==0
    args,flags,metrics=setup(tmp_path)
    args["profiles"]=[replace(args["profiles"][0],measured_context_per_slot=8192)]
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==0

def test_wrong_principal_never_dispatches(tmp_path):
    args,flags,metrics=setup(tmp_path)
    args["principal"]="different-principal"
    with pytest.raises(PlanRejected):run_partition_workflow(**args)
    assert metrics["dispatch"]==0

def test_certified_pre_dispatch_refusal_is_safe_to_retry_but_not_retried(tmp_path):
    from assistx.heavy_agent_graph_partition_execution import PreDispatchRefusal
    args,flags,metrics=setup(tmp_path)
    original=args["broker"];first=args["plan"].fragments[0].work.task_id
    def broker(profile,planned,deadline):
        if planned.work.task_id==first:
            raise PreDispatchRefusal(task_id=planned.work.task_id,
                plan_sha256=args["plan"].plan_sha256,profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],
                receipt_id="refusal-"+planned.work.task_id,
                reason="slot busy before request")
        return original(profile,planned,deadline)
    args["broker"]=broker
    result=run_partition_workflow(**args)
    assert result["status"]=="hold" and metrics["dispatch"]==2
    row=next(x for x in result["fragments"] if x["task_id"]==first)
    assert row["dispatch_state"]=="not_dispatched"
    assert row["safe_to_retry_without_duplicate_inference"] is True
    assert sum(x["safe_to_retry_without_duplicate_inference"] for x in result["fragments"])==1

def test_ambiguous_broker_exception_is_never_marked_retryable(tmp_path):
    args,flags,metrics=setup(tmp_path)
    original=args["broker"];first=args["plan"].fragments[0].work.task_id
    def broker(profile,planned,deadline):
        result=original(profile,planned,deadline)
        if planned.work.task_id==first:raise RuntimeError("connection lost after terminal")
        return result
    args["broker"]=broker
    result=run_partition_workflow(**args)
    row=next(x for x in result["fragments"] if x["task_id"]==first)
    assert result["status"]=="hold"
    assert row["dispatch_state"]=="ambiguous"
    assert row["safe_to_retry_without_duplicate_inference"] is False

def _checkpoint(tmp_path,args):
    from assistx.heavy_agent_graph_checkpoint import PartitionCheckpoint
    root=tmp_path/"partition-checkpoint"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return PartitionCheckpoint(root,contract_sha256=args["contract"].fingerprint,
        grant_sha256=args["bound"].grant.fingerprint,principal=args["principal"],
        plan=args["plan"],model_identifier=args["profiles"][0].model,
        model_artifact_fingerprint=args["model_artifact_fingerprint"],
        initialize=True,clock_ms=lambda:1500)

def _reopen_checkpoint(tmp_path,args):
    from assistx.heavy_agent_graph_checkpoint import PartitionCheckpoint
    return PartitionCheckpoint(tmp_path/"partition-checkpoint",
        contract_sha256=args["contract"].fingerprint,
        grant_sha256=args["bound"].grant.fingerprint,principal=args["principal"],
        plan=args["plan"],model_identifier=args["profiles"][0].model,
        model_artifact_fingerprint=args["model_artifact_fingerprint"],
        initialize=False,clock_ms=lambda:1500)


def test_broker_persisted_terminal_is_not_appended_twice(tmp_path):
    args,flags,metrics=setup(tmp_path,parallel=1)
    checkpoint=_checkpoint(tmp_path,args)
    original=args["broker"]

    def persist_before_return(profile,planned,deadline):
        completion=original(profile,planned,deadline)
        checkpoint.mark_terminal(planned.work.task_id,completion)
        return completion

    args["checkpoint"]=checkpoint
    args["broker"]=persist_before_return
    result=run_partition_workflow(**args)
    assert result["status"]=="verified"
    states=checkpoint.snapshot()
    assert all(states[f.work.task_id]["state"]=="verified" for f in args["plan"].fragments)
    for fragment in args["plan"].fragments:
        assert checkpoint.load_completion(fragment.work.task_id) is not None


def test_graph_workflow_recovers_checkpointed_terminal_after_broker_release_error(tmp_path):
    args,flags,metrics=setup(tmp_path,parallel=1)
    checkpoint=_checkpoint(tmp_path,args)
    original=args["broker"]

    def persist_then_raise(profile,planned,deadline):
        completion=original(profile,planned,deadline)
        checkpoint.mark_terminal(planned.work.task_id,completion)
        raise RuntimeError("synthetic physical release ambiguity")

    args["checkpoint"]=checkpoint
    args["broker"]=persist_then_raise
    result=run_partition_workflow(**args)
    assert result["status"]=="verified"
    states=checkpoint.snapshot()
    assert all(states[f.work.task_id]["state"]=="verified" for f in args["plan"].fragments)
    assert all(checkpoint.load_completion(f.work.task_id) is not None for f in args["plan"].fragments)


def test_checkpoint_writes_a_durable_dispatch_fence_and_finalizes(tmp_path):
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args);args["checkpoint"]=checkpoint
    result=run_partition_workflow(**args)
    assert result["status"]=="verified"
    assert result["execution"]["checkpointed"] is True
    states=checkpoint.snapshot()
    assert states["__invocation__"]["state"]=="verified"
    assert all(states[f.work.task_id]["state"]=="verified" for f in args["plan"].fragments)
    dispatched=metrics["dispatch"]
    recovered=run_partition_workflow(**args)
    assert recovered["status"]=="verified"
    assert recovered["reused"] is True
    assert recovered["fresh_verification"] is False
    assert recovered["delivery"]["bundle_sha256"]==result["delivery"]["bundle_sha256"]
    assert recovered["execution"]["model_artifact_fingerprint"]==args["model_artifact_fingerprint"]
    assert metrics["dispatch"]==dispatched

def test_checkpoint_in_flight_after_crash_never_dispatches_again(tmp_path):
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args);args["checkpoint"]=checkpoint
    task=args["plan"].fragments[0].work.task_id
    checkpoint.mark_in_flight(task)
    with pytest.raises(PlanRejected,match="unresolved"):
        run_partition_workflow(**args)
    assert metrics["dispatch"]==0
    assert checkpoint.snapshot()[task]["state"]=="in_flight"


def test_checkpoint_in_flight_survives_abrupt_process_exit_and_blocks_retry(tmp_path):
    import os
    import pickle
    import subprocess
    import sys
    from pathlib import Path

    from assistx.heavy_agent_graph_checkpoint import PartitionCheckpoint
    from assistx.heavy_agent_supervisor import PlanRejected
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args)
    task=args["plan"].fragments[0].work.task_id
    plan_path=tmp_path/"plan.pickle"
    plan_path.write_bytes(pickle.dumps(args["plan"],protocol=pickle.HIGHEST_PROTOCOL))
    root=Path(__file__).resolve().parents[1]
    child="""
import os,pickle,sys
from assistx.heavy_agent_graph_checkpoint import PartitionCheckpoint
root,plan_path,contract,grant,principal,model,artifact,task=sys.argv[1:]
with open(plan_path,'rb') as stream: plan=pickle.load(stream)
checkpoint=PartitionCheckpoint(root,contract_sha256=contract,grant_sha256=grant,
    principal=principal,plan=plan,model_identifier=model,
    model_artifact_fingerprint=artifact,initialize=False)
checkpoint.mark_in_flight(task)
os._exit(73)
"""
    env=os.environ.copy()
    env["PYTHONPATH"]=str(root/"src")+os.pathsep+env.get("PYTHONPATH","")
    exited=subprocess.run([sys.executable,"-c",child,str(checkpoint.root),str(plan_path),
        args["contract"].fingerprint,args["bound"].grant.fingerprint,args["principal"],
        args["profiles"][0].model,args["model_artifact_fingerprint"],task],
        cwd=root,env=env,capture_output=True,text=True,timeout=10)
    assert exited.returncode==73,exited.stderr
    args["checkpoint"]=PartitionCheckpoint(checkpoint.root,
        contract_sha256=args["contract"].fingerprint,
        grant_sha256=args["bound"].grant.fingerprint,principal=args["principal"],
        plan=args["plan"],model_identifier=args["profiles"][0].model,
        model_artifact_fingerprint=args["model_artifact_fingerprint"],
        initialize=False,clock_ms=lambda:1500)
    with pytest.raises(PlanRejected,match="unresolved"):
        run_partition_workflow(**args)
    assert metrics["dispatch"]==0
    assert args["checkpoint"].snapshot()[task]["state"]=="in_flight"

def test_checkpoint_resumes_only_certified_pre_dispatch_refusal(tmp_path):
    from assistx.heavy_agent_supervisor import BrokerPreDispatchReceipt
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args);args["checkpoint"]=checkpoint
    first=args["plan"].fragments[0].work.task_id;refused={"once":False}
    original=args["broker"]
    def broker(profile,planned,deadline):
        if planned.work.task_id==first and not refused["once"]:
            refused["once"]=True
            exc=RuntimeError("slot was occupied before HTTP dispatch")
            exc.pre_dispatch_receipt=BrokerPreDispatchReceipt(
                task_id=planned.work.task_id,profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],
                runtime_instance_id="runtime-fixture",generation=1,
                receipt_id="broker-pre-dispatch-"+planned.work.task_id,
                reason="resource_guard")
            raise exc
        return original(profile,planned,deadline)
    args["broker"]=broker
    first_result=run_partition_workflow(**args)
    assert first_result["status"]=="hold"
    assert checkpoint.snapshot()[first]["state"]=="not_dispatched"
    assert metrics["dispatch"]==2
    second_result=run_partition_workflow(**args)
    assert second_result["status"]=="verified"
    assert second_result["execution"]["recovered_fragments"]==2
    assert metrics["dispatch"]==3
    assert checkpoint.snapshot()["__invocation__"]["state"]=="verified"

def test_checkpoint_revalidates_persisted_terminal_without_repeating_inference(tmp_path):
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args);args["checkpoint"]=checkpoint
    first=args["plan"].fragments[0].work.task_id
    original=args["review_fragment"];fail={"once":True}
    def reviewer(c,p,f,result,answer_sha):
        if f.work.task_id==first and fail["once"]:
            fail["once"]=False
            raise RuntimeError("review service temporarily unavailable")
        return original(c,p,f,result,answer_sha)
    args["review_fragment"]=reviewer
    first_result=run_partition_workflow(**args)
    assert first_result["status"]=="hold"
    assert checkpoint.snapshot()[first]["state"]=="terminal_received"
    dispatch_count=metrics["dispatch"]
    args["review_fragment"]=original
    args["checkpoint"]=_reopen_checkpoint(tmp_path,args)
    second_result=run_partition_workflow(**args)
    assert second_result["status"]=="verified"
    assert second_result["execution"]["recovered_fragments"]==3
    assert metrics["dispatch"]==dispatch_count
    assert checkpoint.snapshot()[first]["state"]=="verified"

def test_checkpoint_ambiguous_failure_is_a_permanent_no_retry_fence(tmp_path):
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args);args["checkpoint"]=checkpoint
    first=args["plan"].fragments[0].work.task_id;original=args["broker"]
    def broker(profile,planned,deadline):
        result=original(profile,planned,deadline)
        if planned.work.task_id==first:raise RuntimeError("connection lost after inference")
        return result
    args["broker"]=broker
    result=run_partition_workflow(**args)
    assert result["status"]=="hold"
    assert checkpoint.snapshot()[first]["state"]=="ambiguous"
    dispatch_count=metrics["dispatch"]
    with pytest.raises(PlanRejected,match="unresolved"):
        run_partition_workflow(**args)
    assert metrics["dispatch"]==dispatch_count

def test_checkpoint_retries_aggregate_review_without_repeating_fragments(tmp_path):
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args);args["checkpoint"]=checkpoint
    original=args["review_aggregate"];fail={"once":True}
    def reviewer(*a):
        if fail["once"]:
            fail["once"]=False
            raise RuntimeError("aggregate reviewer unavailable")
        return original(*a)
    args["review_aggregate"]=reviewer
    first=run_partition_workflow(**args)
    assert first["status"]=="hold"
    assert checkpoint.snapshot()["__invocation__"]["state"]=="running"
    dispatch_count=metrics["dispatch"]
    args["review_aggregate"]=original
    args["checkpoint"]=_reopen_checkpoint(tmp_path,args)
    second=run_partition_workflow(**args)
    assert second["status"]=="verified"
    assert metrics["dispatch"]==dispatch_count
    assert checkpoint.snapshot()["__invocation__"]["state"]=="verified"

def test_checkpoint_plan_identity_and_hash_chain_are_enforced(tmp_path):
    import sqlite3

    from assistx.heavy_agent_graph_checkpoint import PartitionCheckpoint, PartitionCheckpointHold
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args)
    with pytest.raises(PartitionCheckpointHold):
        PartitionCheckpoint(checkpoint.root,contract_sha256="f"*64,
            grant_sha256=args["bound"].grant.fingerprint,principal=args["principal"],
            plan=args["plan"],model_identifier=args["profiles"][0].model,
            model_artifact_fingerprint=args["model_artifact_fingerprint"])
    with sqlite3.connect(checkpoint.path) as db:
        db.execute("DROP TRIGGER events_no_update")
        db.execute("UPDATE events SET payload='{}' WHERE sequence=2")
    with pytest.raises(PartitionCheckpointHold,match="corruption"):
        checkpoint.snapshot()


def test_forged_pre_dispatch_refusal_is_ambiguous_not_retryable(tmp_path):
    from assistx.heavy_agent_graph_partition_execution import PreDispatchRefusal
    args,flags,metrics=setup(tmp_path)
    first=args["plan"].fragments[0].work.task_id
    original=args["broker"]
    def broker(profile,planned,deadline):
        if planned.work.task_id==first:
            raise PreDispatchRefusal(task_id=planned.work.task_id,
                plan_sha256="0"*64,profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],receipt_id="forged-refusal-receipt",reason="forged")
        return original(profile,planned,deadline)
    args["broker"]=broker
    result=run_partition_workflow(**args)
    row=next(x for x in result["fragments"] if x["task_id"]==first)
    assert row["dispatch_state"]=="ambiguous"
    assert row["safe_to_retry_without_duplicate_inference"] is False



def test_broker_pre_dispatch_receipt_from_different_artifact_is_ambiguous(tmp_path):
    from assistx.heavy_agent_supervisor import BrokerPreDispatchReceipt
    args,flags,metrics=setup(tmp_path)
    first=args["plan"].fragments[0].work.task_id
    original=args["broker"]
    def broker(profile,planned,deadline):
        if planned.work.task_id==first:
            exc=RuntimeError("resource hold")
            exc.pre_dispatch_receipt=BrokerPreDispatchReceipt(
                task_id=planned.work.task_id,profile_id=profile.profile_id,
                model_artifact_fingerprint="sha256:"+"d"*64,
                runtime_instance_id="runtime-fixture",generation=1,
                receipt_id="broker-pre-dispatch-wrong-artifact",
                reason="resource_guard")
            raise exc
        return original(profile,planned,deadline)
    args["broker"]=broker
    result=run_partition_workflow(**args)
    row=next(x for x in result["fragments"] if x["task_id"]==first)
    assert row["dispatch_state"]=="ambiguous"
    assert row["safe_to_retry_without_duplicate_inference"] is False

def test_duplicate_pre_dispatch_receipt_cannot_clear_two_dispatch_fences(tmp_path):
    from assistx.heavy_agent_graph_partition_execution import PreDispatchRefusal
    args,flags,metrics=setup(tmp_path)
    first,second=[f.work.task_id for f in args["plan"].fragments[:2]]
    original=args["broker"]
    def broker(profile,planned,deadline):
        if planned.work.task_id in (first,second):
            raise PreDispatchRefusal(task_id=planned.work.task_id,
                plan_sha256=args["plan"].plan_sha256,profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],
                receipt_id="reused-refusal-receipt",reason="slot busy")
        return original(profile,planned,deadline)
    args["broker"]=broker
    result=run_partition_workflow(**args)
    rows={r["task_id"]:r for r in result["fragments"]}
    assert {rows[first]["dispatch_state"],rows[second]["dispatch_state"]}=={"not_dispatched","ambiguous"}
    assert sum(rows[x]["safe_to_retry_without_duplicate_inference"] for x in (first,second))==1

def test_pre_dispatch_receipt_cannot_be_replayed_after_checkpoint_resume(tmp_path):
    from assistx.heavy_agent_graph_partition_execution import PreDispatchRefusal
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args);args["checkpoint"]=checkpoint
    first=args["plan"].fragments[0].work.task_id
    receipt="single-use-refusal-receipt"
    def broker(profile,planned,deadline):
        if planned.work.task_id==first:
            raise PreDispatchRefusal(task_id=planned.work.task_id,
                plan_sha256=args["plan"].plan_sha256,profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],receipt_id=receipt,reason="slot busy")
        return setup_original(profile,planned,deadline)
    setup_original=args["broker"]
    args["broker"]=broker
    first_result=run_partition_workflow(**args)
    assert first_result["status"]=="hold"
    assert checkpoint.snapshot()[first]["state"]=="not_dispatched"
    def replay(profile,planned,deadline):
        if planned.work.task_id==first:
            raise PreDispatchRefusal(task_id=planned.work.task_id,
                plan_sha256=args["plan"].plan_sha256,profile_id=profile.profile_id,
                model_artifact_fingerprint=args["model_artifact_fingerprint"],
                receipt_id=receipt,reason="replayed refusal")
        return setup_original(profile,planned,deadline)
    args["broker"]=replay
    second_result=run_partition_workflow(**args)
    row=next(x for x in second_result["fragments"] if x["task_id"]==first)
    assert row["dispatch_state"]=="ambiguous"
    assert row["safe_to_retry_without_duplicate_inference"] is False
    assert checkpoint.snapshot()[first]["state"]=="ambiguous"


def test_checkpoint_model_identity_is_bound_even_when_profile_id_is_reused(tmp_path):
    from assistx.heavy_agent_graph_partition_execution import run_partition_workflow
    from assistx.heavy_agent_supervisor import PlanRejected
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args);args["checkpoint"]=checkpoint
    args["profiles"]=[replace(args["profiles"][0],model="different-model-same-profile")]
    with pytest.raises(PlanRejected,match="checkpoint identity mismatch"):
        run_partition_workflow(**args)
    assert metrics["dispatch"]==0

def test_checkpoint_artifact_fingerprint_is_bound_even_when_model_alias_is_reused(tmp_path):
    from assistx.heavy_agent_supervisor import PlanRejected
    args,flags,metrics=setup(tmp_path)
    args["checkpoint"]=_checkpoint(tmp_path,args)
    args["model_artifact_fingerprint"]="sha256:"+"d"*64
    with pytest.raises(PlanRejected,match="checkpoint identity mismatch"):
        run_partition_workflow(**args)
    assert metrics["dispatch"]==0

def test_checkpoint_refuses_receiptless_in_flight_to_not_dispatched(tmp_path):
    from assistx.heavy_agent_graph_checkpoint import PartitionCheckpointHold
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args)
    task=args["plan"].fragments[0].work.task_id
    checkpoint.mark_in_flight(task)
    with pytest.raises(PartitionCheckpointHold,match="broker refusal receipt"):
        checkpoint.mark_not_dispatched(task,"unverified refusal")
    assert checkpoint.snapshot()[task]["state"]=="in_flight"
    checkpoint.mark_not_dispatched(task,"broker refused before request",receipt_id="refusal-receipt-0001")
    assert checkpoint.snapshot()[task]["state"]=="not_dispatched"


def test_checkpoint_history_rejects_receiptless_in_flight_recovery_event(tmp_path):
    import sqlite3

    from assistx.heavy_agent_graph_checkpoint import PartitionCheckpointHold, _canonical, _sha
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args)
    task=args["plan"].fragments[0].work.task_id
    checkpoint.mark_in_flight(task)
    with sqlite3.connect(checkpoint.path) as db:
        rows=db.execute(
            "SELECT sequence,task_id,state,payload,created_at_ms,previous_hash,checksum "
            "FROM events ORDER BY sequence"
        ).fetchall()
        payload={"reason":"unverified refusal"}
        unsigned={"sequence":len(rows)+1,"task_id":task,"state":"not_dispatched",
            "payload":payload,"created_at_ms":1500,"previous_hash":rows[-1][6]}
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?)",
            (unsigned["sequence"],task,"not_dispatched",_canonical(payload),1500,
             rows[-1][6],_sha(_canonical(unsigned))))
    with pytest.raises(PartitionCheckpointHold,match="broker refusal receipt"):
        checkpoint.snapshot()

def test_checkpoint_rejects_duplicate_refusal_receipts_in_event_history(tmp_path):
    import sqlite3

    from assistx.heavy_agent_graph_checkpoint import PartitionCheckpointHold, _canonical, _sha
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args)
    task=args["plan"].fragments[0].work.task_id
    checkpoint.mark_in_flight(task)
    checkpoint.mark_not_dispatched(task,"pre_dispatch_refusal",receipt_id="same-refusal-receipt")
    # A second task reusing the same broker receipt is rejected on replay.
    other=args["plan"].fragments[1].work.task_id
    checkpoint.mark_in_flight(other)
    with sqlite3.connect(checkpoint.path) as db:
        db.execute("DROP TRIGGER events_no_update")
        rows=db.execute(
            "SELECT sequence,task_id,state,payload,created_at_ms,previous_hash,checksum "
            "FROM events ORDER BY sequence"
        ).fetchall()
        payload={"reason":"reused","receipt_id":"same-refusal-receipt"}
        unsigned={"sequence":len(rows)+1,"task_id":other,"state":"not_dispatched",
            "payload":payload,"created_at_ms":1500,"previous_hash":rows[-1][6]}
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?)",
            (unsigned["sequence"],other,"not_dispatched",_canonical(payload),1500,
             rows[-1][6],_sha(_canonical(unsigned))))
    with pytest.raises(PartitionCheckpointHold):
        checkpoint.snapshot()


def test_finalized_checkpoint_refuses_delivery_object_corruption(tmp_path):
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args);args["checkpoint"]=checkpoint
    result=run_partition_workflow(**args)
    path=args["store"].root/(result["delivery"]["bundle_sha256"]+".json")
    path.write_text("{}")
    with pytest.raises(PlanRejected,match="delivery unavailable"):
        run_partition_workflow(**args)
    assert metrics["dispatch"]==3

def test_duplicate_physical_slot_receipt_cannot_verify_two_fragments(tmp_path):
    args,flags,metrics=setup(tmp_path)
    checkpoint=_checkpoint(tmp_path,args);args["checkpoint"]=checkpoint
    first,second=[f.work.task_id for f in args["plan"].fragments[:2]]
    original=args["broker"]
    def broker(profile,planned,deadline):
        result=original(profile,planned,deadline)
        if planned.work.task_id in (first,second):
            return replace(result,slot_receipt="shared-slot-receipt-123")
        return result
    args["broker"]=broker
    result=run_partition_workflow(**args)
    assert result["status"]=="hold"
    states=checkpoint.snapshot()
    assert {states[first]["state"],states[second]["state"]}=={"verified","rejected"}

def test_checkpoint_custody_is_private_and_does_not_store_principal(tmp_path):
    import sqlite3
    import stat
    args,flags,metrics=setup(tmp_path)
    args["principal"]="private-owner-identifier"
    checkpoint=_checkpoint(tmp_path,args)
    assert stat.S_IMODE(checkpoint.root.stat().st_mode)==0o700
    assert stat.S_IMODE(checkpoint.path.stat().st_mode)==0o600
    with sqlite3.connect(checkpoint.path) as db:
        identity=db.execute("SELECT body FROM identity WHERE id=1").fetchone()[0]
    assert "private-owner-identifier" not in identity
    assert checkpoint.identity["principal_sha256"] in identity
