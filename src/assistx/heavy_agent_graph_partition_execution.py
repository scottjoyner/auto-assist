"""Bounded parallel execution and independently reviewed graph-fragment aggregation.

Fragments are partial views of one owner-pinned historical projection. This
module never turns local findings into live graph truth, causal proof, or
global completion without exact coverage and a separate aggregate review.
No retry occurs after an ambiguous broker outcome.
"""
import hashlib
import json
import os
import re
import secrets
import threading
import time
from dataclasses import asdict, dataclass

from .heavy_agent_capacity import Profile
from .heavy_agent_context import Assignment, Evidence
from .heavy_agent_graph_checkpoint import PartitionCheckpoint, PartitionCheckpointHold
from .heavy_agent_graph_codec import decode_page
from .heavy_agent_graph_context import BoundProjection, ProjectionBinding
from .heavy_agent_graph_partition import Fragment, PartitionPlan, render_fragment_prompt
from .heavy_agent_supervisor import BrokerAttempt, BrokerPreDispatchReceipt, Completion, PlanRejected, Work, execute
from .heavy_agent_task_contract import Contract
from .lfm3_sensorgraph_evidence import TraceGrant, canonical, digest, verify_page
from .lfm3_sensorgraph_neighbors import NeighborGrant, verify_edge_page

_LIMITATIONS=("historical_projection_only","fragment_scope_only",
              "live_freshness_unverified","global_completeness_unverified",
              "causation_unverified")
_SHA=re.compile(r"[0-9a-f]{64}")

class PreDispatchRefusal(Exception):
    """Typed broker refusal receipt proving no inference request was sent."""
    def __init__(self,*,task_id,plan_sha256,profile_id,model_artifact_fingerprint,receipt_id,reason,certificate=None):
        if (not isinstance(task_id,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",task_id)
            or not isinstance(plan_sha256,str) or not _SHA.fullmatch(plan_sha256)
            or not isinstance(profile_id,str) or not profile_id
            or not isinstance(model_artifact_fingerprint,str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}",model_artifact_fingerprint)
            or not isinstance(receipt_id,str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{16,256}",receipt_id)
            or not isinstance(reason,str) or not reason or len(reason)>128):
            raise ValueError("invalid pre-dispatch refusal receipt")
        self.task_id=task_id
        self.plan_sha256=plan_sha256
        self.profile_id=profile_id
        self.model_artifact_fingerprint=model_artifact_fingerprint
        self.receipt_id=receipt_id
        self.reason=reason
        self.request_sent=False
        self.certificate=certificate
        if certificate is not None and (not isinstance(certificate,dict)
            or set(certificate)!={"body","signature"}
            or not isinstance(certificate.get("body"),dict)
            or not isinstance(certificate.get("signature"),str)):
            raise ValueError("invalid signed refusal certificate envelope")
        super().__init__(reason)

@dataclass(frozen=True)
class FragmentReview:
    contract_sha256:str
    plan_sha256:str
    fragment_sha256:str
    prompt_sha256:str
    answer_sha256:str
    reviewer_id:str
    receipt_id:str
    passed:bool

@dataclass(frozen=True)
class AggregateReview:
    contract_sha256:str
    plan_sha256:str
    aggregate_sha256:str
    reviewer_id:str
    receipt_id:str
    passed:bool

def _sha(text):return hashlib.sha256(text.encode()).hexdigest()

def _fragment_payload(fragment):
    try:
        prompt=fragment.work.prompt
        _,raw=prompt.split("\n",1)
        payload=json.loads(raw)
        if canonical(payload).decode()!=raw:raise ValueError()
        return payload
    except Exception as exc:raise PlanRejected("fragment prompt identity unavailable") from exc

def _verified_bound_pages(contract,bound):
    if (not isinstance(contract,Contract) or not isinstance(bound,BoundProjection)
        or not isinstance(bound.assignment,Assignment) or not isinstance(bound.binding,ProjectionBinding)
        or not isinstance(bound.evidence,tuple) or not all(isinstance(e,Evidence) for e in bound.evidence)
        or not isinstance(bound.grant,(TraceGrant,NeighborGrant))
        or bound.grant.principal is None
        or bound.binding.contract_sha256!=contract.fingerprint
        or bound.binding.grant_sha256!=bound.grant.fingerprint
        or bound.binding.assignment_id!=bound.assignment.task_id
        or bound.binding.requirement_id not in bound.assignment.requirement_ids):
        raise PlanRejected("bound projection identity mismatch")
    g=bound.grant;b=bound.binding
    req=next((r for r in contract.requirements if r.requirement_id==b.requirement_id),None)
    if (req is None or req.kind not in ("read","answer") or req.check_id!="sensorgraph_pinned_projection"
        or req.target!=g.source_id or req.expected!=g.fingerprint
        or b.captured_at_ms>g.issued_at_ms or len(bound.evidence)!=len(g.pages)+1
        or set(bound.assignment.required_evidence_ids)!={e.evidence_id for e in bound.evidence}):
        raise PlanRejected("bound projection requirement mismatch")
    trace=isinstance(g,TraceGrant)
    receipt=digest({"grant_sha256":g.fingerprint,"pages":[p.sha256 for p in g.pages]})
    if bound.receipt_sha256!=receipt:raise PlanRejected("bound projection receipt mismatch")
    flags={"freshness_verified":False,"live_graph_completeness_verified":False}
    flags.update({"raw_message_completeness_verified":False} if trace else
                 {"endpoint_existence_verified":False,"causal_relationships_verified":False})
    prefix="graph-"+digest({"grant":g.fingerprint,"contract":contract.fingerprint,
        "assignment":bound.assignment.task_id,"requirement":req.requirement_id})
    source="sensorgraph:"+hashlib.sha256(g.source_id.encode()).hexdigest()
    manifest={"schema":"graph-context-manifest.v1","grant_sha256":g.fingerprint,
        "receipt_sha256":receipt,"captured_at_ms_owner_attested":b.captured_at_ms,
        "projection_kind":"trace" if trace else "adjacency","historical_projection_only":True,
        "record_count":sum(p.rows for p in g.pages),
        "pages":[{"index":i,"sha256":p.sha256,"rows":p.rows} for i,p in enumerate(g.pages)],**flags}
    previous="";pages=[]
    for i,e in enumerate(bound.evidence):
        label="manifest" if i==0 else f"page-{i-1:02}"
        expected_id=prefix+"-"+label
        expected_receipt=digest({"receipt":receipt,"block":label,"binding":prefix})
        if (e.evidence_id!=expected_id or e.source!=source or e.receipt_id!=expected_receipt
            or e.requirement_ids!=(req.requirement_id,) or e.observed_at_ms!=b.captured_at_ms
            or e.priority!=100 or e.evidence_kind!="recorded_graph_projection"
            or _sha(e.content)!=e.content_sha256):
            raise PlanRejected("bound projection evidence identity mismatch")
        try:body=json.loads(e.content)
        except Exception as exc:raise PlanRejected("bound projection content unavailable") from exc
        if canonical(body).decode()!=e.content:raise PlanRejected("bound projection is not canonical")
        if i==0:
            if body!=manifest:raise PlanRejected("bound projection manifest mismatch")
            continue
        pin=g.pages[i-1]
        expected_keys={"schema","index","page_sha256","rows","manifest_id","receipt_sha256","projection"}|set(flags)
        if (not isinstance(body,dict) or set(body)!=expected_keys
            or body.get("schema")!="graph-context-page.v1" or body.get("index")!=i-1
            or body.get("page_sha256")!=pin.sha256 or body.get("rows")!=pin.rows
            or body.get("manifest_id")!=prefix+"-manifest" or body.get("receipt_sha256")!=receipt
            or any(body.get(k) is not False for k in flags)):
            raise PlanRejected("bound projection page identity mismatch")
        if trace:previous,raw=verify_page(body["projection"],g,i-1,previous)
        else:previous,raw,_=verify_edge_page(body["projection"],g,i-1,previous)
        if len(raw)>2*1024*1024:raise PlanRejected("bound projection page too large")
        pages.append(body["projection"]["results"])
    if len(pages)!=len(g.pages) or sum(map(len,pages))!=manifest["record_count"]:
        raise PlanRejected("bound projection coverage mismatch")
    return pages

def _validate_plan(contract,bound,plan):
    if (not isinstance(bound,BoundProjection) or not isinstance(plan,PartitionPlan)
        or not isinstance(bound.grant,(TraceGrant,NeighborGrant))
        or not isinstance(plan.fragments,tuple) or not plan.fragments
        or any(not isinstance(f,Fragment) or not isinstance(f.work,Work) for f in plan.fragments)
        or not isinstance(plan.profile_id,str) or not plan.profile_id
        or not isinstance(plan.tokenizer_identity,str) or not _SHA.fullmatch(plan.tokenizer_identity)
        or not isinstance(plan.plan_sha256,str) or not _SHA.fullmatch(plan.plan_sha256)
        or plan.contract_sha256!=contract.fingerprint
        or plan.grant_sha256!=bound.grant.fingerprint
        or plan.projection_receipt_sha256!=bound.receipt_sha256
        or type(plan.rows) is not int or plan.rows!=sum(p.rows for p in bound.grant.pages)
        or type(plan.context_limit) is not int or not 1<=plan.context_limit<=262144
        or type(plan.reserve) is not int or plan.reserve<1024 or plan.reserve>=plan.context_limit
        or not 1<=len(plan.fragments)<=16
        or type(plan.tokenizer_calls) is not int or not 2*len(plan.fragments)<=plan.tokenizer_calls<=128
        or not isinstance(plan.profile_id,str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}",plan.profile_id)
        or not isinstance(plan.tokenizer_identity,str) or not _SHA.fullmatch(plan.tokenizer_identity)
        or not isinstance(plan.plan_sha256,str) or not _SHA.fullmatch(plan.plan_sha256)):
        raise PlanRejected("partition plan identity mismatch")
    expected_plan=digest({"contract":contract.fingerprint,"grant":bound.grant.fingerprint,
        "receipt":bound.receipt_sha256,
        "profile_id":plan.profile_id,"tokenizer_identity":plan.tokenizer_identity,
        "context_limit":plan.context_limit,"reserve":plan.reserve,"rows":plan.rows,
        "tokenizer_calls":plan.tokenizer_calls,
        "fragments":[[f.page_index,f.start,f.end,f.fragment_sha256,f.prompt_sha256,f.prompt_tokens,
                      f.work.output_tokens,f.token_sequence_sha256] for f in plan.fragments]})
    if expected_plan!=plan.plan_sha256:raise PlanRejected("partition plan fingerprint mismatch")
    pages=_verified_bound_pages(contract,bound)
    cursors={};all_ids=set();task_ids=set()
    order=[(f.page_index,f.start,f.end) for f in plan.fragments]
    if order!=sorted(order):raise PlanRejected("partition fragment order mismatch")
    for f in plan.fragments:
        if (not isinstance(f,Fragment) or not isinstance(f.work,Work)
            or type(f.page_index) is not int or not 0<=f.page_index<len(pages)
            or type(f.start) is not int or type(f.end) is not int or not 0<=f.start<f.end<=len(pages[f.page_index])
            or f.source_page_sha256!=bound.grant.pages[f.page_index].sha256
            or type(f.prompt_tokens) is not int or f.prompt_tokens<1
            or f.encoding not in ("full","columnar")
            or not isinstance(f.token_sequence_sha256,str) or not _SHA.fullmatch(f.token_sequence_sha256)
            or _sha(f.work.prompt)!=f.prompt_sha256
            or f.work.task_id in task_ids
            or f.work.output_tokens!=min(32768,max(bound.assignment.output_tokens,128+(f.end-f.start)*16))):
            raise PlanRejected("invalid fragment identity")
        task_ids.add(f.work.task_id)
        payload=_fragment_payload(f)
        if f.work.prompt!=render_fragment_prompt(payload):
            raise PlanRejected("fragment prompt template mismatch")
        if (payload.get("schema")!="graph-partial-analysis.v1"
            or payload.get("contract_sha256")!=contract.fingerprint
            or payload.get("requirement_id")!=bound.binding.requirement_id
            or payload.get("original_contract")!=json.loads(canonical(asdict(contract)).decode())
            or payload.get("parent_assignment")!=bound.assignment.task_id
            or payload.get("projection_manifest")!=json.loads(bound.evidence[0].content)
            or payload.get("parent_page_sha256")!=f.source_page_sha256
            or payload.get("page_index")!=f.page_index
            or payload.get("row_start_inclusive")!=f.start
            or payload.get("row_end_exclusive")!=f.end
            or payload.get("partial_only") is not True
            or payload.get("global_completion_permitted") is not False
            or payload.get("fragment_sha256")!=f.fragment_sha256
            or payload.get("fragment_encoding")!=f.encoding
            or payload.get("parent_page_rows")!=len(pages[f.page_index])
            or set(payload)!={"schema","contract_sha256","original_contract","requirement_id",
                "parent_assignment","projection_manifest","parent_page_sha256","page_index",
                "row_start_inclusive","row_end_exclusive","parent_page_rows","fragment_sha256",
                "fragment_encoding","fragment","partial_only","global_completion_permitted"}
            or f.work.role!=bound.assignment.role
            or f.work.task_id!="fragment-"+digest([contract.fingerprint,bound.grant.fingerprint,
                f.page_index,f.start,f.end])[:40]):
            raise PlanRejected("fragment envelope mismatch")
        content=payload.get("fragment")
        raw=decode_page(content) if f.encoding=="columnar" else canonical(content).decode()
        if _sha(raw)!=f.fragment_sha256:raise PlanRejected("fragment source hash mismatch")
        body=json.loads(raw)
        parent=json.loads(bound.evidence[f.page_index+1].content)
        expected_body={**parent,"rows":f.end-f.start,
            "projection":{**parent["projection"],"results":pages[f.page_index][f.start:f.end]}}
        if body!=expected_body:
            raise PlanRejected("fragment differs from owner-pinned page")
        cursors.setdefault(f.page_index,[]).append((f.start,f.end))
        key="node_id" if isinstance(bound.grant,TraceGrant) else "edge_id"
        ids=[r[key] for r in pages[f.page_index][f.start:f.end]]
        if len(ids)!=len(set(ids)) or all_ids.intersection(ids):raise PlanRejected("duplicate source record")
        all_ids.update(ids)
    expected_ids=set()
    key="node_id" if isinstance(bound.grant,TraceGrant) else "edge_id"
    for page in pages:
        expected_ids.update(r[key] for r in page)
    if all_ids!=expected_ids:raise PlanRejected("partition source coverage mismatch")
    for i,page in enumerate(pages):
        intervals=sorted(cursors.get(i,[]))
        offset=0
        for start,end in intervals:
            if start!=offset:raise PlanRejected("partition overlap or gap")
            offset=end
        if offset!=len(page):raise PlanRejected("partition page incomplete")
    return pages,key,expected_ids

def _parse_answer(answer,contract,plan,fragment,payload,expected_ids):
    try:
        obj=json.loads(answer)
        if (canonical(obj).decode()!=answer
            or set(obj)!={"schema","fragment_sha256","page_index",
                "row_start_inclusive","row_end_exclusive","covered_record_ids",
                "findings","limitations","global_completion_claim"}
            or obj["schema"]!="graph-fragment-result.v1"
            or obj["fragment_sha256"]!=fragment.fragment_sha256
            or type(obj["page_index"]) is not int or obj["page_index"]!=fragment.page_index
            or type(obj["row_start_inclusive"]) is not int or obj["row_start_inclusive"]!=fragment.start
            or type(obj["row_end_exclusive"]) is not int or obj["row_end_exclusive"]!=fragment.end
            or not isinstance(obj["covered_record_ids"],list)
            or obj["global_completion_claim"] is not False
            or obj["limitations"]!=list(_LIMITATIONS)):
            raise ValueError()
        expected=payload["fragment"]
        if fragment.encoding=="columnar":expected=json.loads(decode_page(expected))
        records=expected["projection"]["results"]
        key="node_id" if "node_id" in records[0] else "edge_id"
        ids=[r[key] for r in records]
        if obj["covered_record_ids"]!=ids or len(ids)!=len(set(ids)) or not set(ids)<=expected_ids:
            raise ValueError()
        findings=obj["findings"]
        if not isinstance(findings,list) or len(findings)>128:raise ValueError()
        for f in findings:
            if (not isinstance(f,dict) or set(f)!={"subject_id","claim","evidence_record_ids"}
                or f["subject_id"] not in ids or not isinstance(f["claim"],str)
                or not f["claim"].strip() or len(f["claim"].encode())>2000
                or not isinstance(f["evidence_record_ids"],list) or not f["evidence_record_ids"]
                or len(set(f["evidence_record_ids"]))!=len(f["evidence_record_ids"])
                or not set(f["evidence_record_ids"])<=set(ids)
                or f["subject_id"] not in f["evidence_record_ids"]):
                raise ValueError()
        return obj
    except Exception as exc:raise PlanRejected("fragment response failed structural verification") from exc

def run_partition_workflow(contract,bound,plan,*,principal,authorize,profiles,tokenizer_identity,
                           token_sequence_sha256,count_tokens,
                           broker,review_fragment,review_aggregate,store,parallel,
                           vram_bytes,reserve_bytes,seconds=300,context_reserve=1024,
                           checkpoint=None,model_artifact_fingerprint=None,clock=None,
                           require_witness=False):
    """Execute exact, bounded fan-out; independently verify every fragment and aggregate.

    profiles must contain exactly the qualified profile whose token counts
    produced the plan. For checkpointed execution, model_artifact_fingerprint
    must come from the owner-attested RuntimePin; this workflow binds that
    fingerprint but does not independently hash the model file. A mismatch is
    a hard hold, not a retokenize-and-guess.
    """
    clock=clock if clock is not None else lambda:int(time.time()*1000)
    if type(require_witness) is not bool:
        raise PlanRejected("invalid witness admission policy")
    witness_setting=os.environ.get("ASSISTX_GRAPH_REQUIRE_WITNESS","0").strip()
    tpm_setting=os.environ.get("ASSISTX_GRAPH_REQUIRE_TPM_WITNESS","0").strip()
    if witness_setting not in ("0","1"):
        raise PlanRejected("invalid ASSISTX_GRAPH_REQUIRE_WITNESS setting")
    if tpm_setting not in ("0","1"):
        raise PlanRejected("invalid ASSISTX_GRAPH_REQUIRE_TPM_WITNESS setting")
    require_witness=require_witness or witness_setting=="1"
    require_tpm_witness=tpm_setting=="1"
    if checkpoint is not None and getattr(checkpoint,"witness",None) is not None:
        require_witness=True
    if require_tpm_witness and (checkpoint is None
            or getattr(checkpoint,"witness",None) is None
            or getattr(checkpoint.witness,"require_tpm_anchor",False) is not True):
        raise PlanRejected("production graph execution requires a TPM hardware-anchor witness")
    if require_witness and (checkpoint is None
            or getattr(checkpoint,"witness",None) is None
            or getattr(checkpoint,"broker_refusal_verifier",None) is None):
        raise PlanRejected("qualified graph execution requires external witness and pinned broker refusal verifier")
    if (not isinstance(contract,Contract) or not isinstance(plan,PartitionPlan)
        or type(parallel) is not int or not 1<=parallel<=4 or type(seconds) is not int
        or not 10<=seconds<=1800 or not isinstance(profiles,(tuple,list)) or len(profiles)!=1
        or not isinstance(profiles[0],Profile) or profiles[0].profile_id!=plan.profile_id
        or not isinstance(profiles[0].model,str) or not profiles[0].model.strip()
        or profiles[0].reasoning_mode!="strict"
        or profiles[0].measured_context_per_slot!=plan.context_limit
        or tokenizer_identity!=plan.tokenizer_identity or type(context_reserve) is not int
        or context_reserve!=plan.reserve or not callable(token_sequence_sha256)
        or not callable(authorize) or not callable(count_tokens) or not callable(broker)
        or not callable(review_fragment) or not callable(review_aggregate)
        or not callable(getattr(store,"put",None))
        or model_artifact_fingerprint is not None and (
            not isinstance(model_artifact_fingerprint,str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}",model_artifact_fingerprint))
        or checkpoint is not None and (not callable(getattr(store,"_load",None))
            or model_artifact_fingerprint is None)):
        raise PlanRejected("invalid partition execution budget")
    _pages,_key,expected_ids=_validate_plan(contract,bound,plan)
    g=bound.grant
    if principal!=g.principal:raise PlanRejected("partition principal mismatch")
    if checkpoint is not None:
        if not isinstance(checkpoint,PartitionCheckpoint):
            raise PlanRejected("untrusted partition checkpoint")
        identity=checkpoint.identity
        if (identity["contract_sha256"]!=contract.fingerprint
            or identity["grant_sha256"]!=g.fingerprint
            or identity["principal_sha256"]!=_sha(principal)
            or identity["plan_sha256"]!=plan.plan_sha256
            or identity["profile_id"]!=plan.profile_id
            or identity["model_identifier_sha256"]!=_sha(profiles[0].model)
            or identity["model_artifact_fingerprint"]!=model_artifact_fingerprint
            or identity["tokenizer_identity"]!=plan.tokenizer_identity
            or (checkpoint.witness is not None and identity.get("witness")!=checkpoint.witness.identity())
            or (checkpoint.broker_refusal_verifier is not None
                and identity.get("broker_refusal_verifier")!=checkpoint.broker_refusal_verifier.identity())
            or identity["task_ids"]!=[f.work.task_id for f in plan.fragments]):
            raise PlanRejected("partition checkpoint identity mismatch")
        try:checkpoint_states=checkpoint.snapshot()
        except PartitionCheckpointHold as exc:raise PlanRejected("partition checkpoint integrity hold") from exc
        if checkpoint_states["__invocation__"]["state"] not in ("running","verified","hold"):
            raise PlanRejected("invalid partition invocation checkpoint state")
        if any(checkpoint_states[f.work.task_id]["state"] in ("in_flight","ambiguous")
               for f in plan.fragments):
            raise PlanRejected("previous partition dispatch is unresolved; no inference retry permitted")
    else:checkpoint_states=None
    lock=threading.Lock();denied=False;highwater=0
    def current():
        nonlocal denied,highwater
        with lock:
            if denied:return False
            try:
                now=clock()
                if (type(now) is not int or now<highwater
                    or not g.issued_at_ms<=now<g.expires_at_ms
                    or not 0<=now-bound.binding.captured_at_ms<=contract.max_age_ms
                    or authorize(principal,g,bound.binding) is not True):
                    denied=True
                else:highwater=now
            except Exception:denied=True
            return not denied
    if not current():raise PlanRejected("partition authorization unavailable")
    if checkpoint is not None and checkpoint_states["__invocation__"]["state"] in ("verified","hold"):
        final=checkpoint.load_final()
        try:bundle=store._load(final["delivery_sha256"])
        except Exception as exc:raise PlanRejected("finalized checkpoint delivery unavailable") from exc
        if (bundle.get("schema")!="graph-partition-delivery.v1"
            or bundle.get("contract_sha256")!=contract.fingerprint
            or bundle.get("owner_principal_sha256")!=_sha(principal)
            or bundle.get("plan_sha256")!=plan.plan_sha256
            or bundle.get("aggregate_sha256")!=final["aggregate_sha256"]
            or digest(bundle.get("aggregate"))!=final["aggregate_sha256"]
            or bundle.get("status")!=final["status"]
            or bundle.get("execution",{}).get("admission_granted") is not False
            or bundle.get("execution",{}).get("model")!=profiles[0].model
            or bundle.get("execution",{}).get("model_artifact_fingerprint")!=model_artifact_fingerprint
            or bundle.get("execution",{}).get("tokenizer_identity")!=plan.tokenizer_identity):
            raise PlanRejected("finalized checkpoint delivery identity mismatch")
        return {"status":final["status"],"contract_sha256":contract.fingerprint,
            "plan_sha256":plan.plan_sha256,"aggregate_sha256":final["aggregate_sha256"],
            "delivery":{"bundle_sha256":final["delivery_sha256"],"status":final["status"]},
            "fragments":bundle["fragments"],"aggregate_review":bundle["aggregate_review"],
            "execution":bundle["execution"],"admission_granted":False,
            "reused":True,"fresh_verification":False}
    by_task={f.work.task_id:f for f in plan.fragments}
    candidates={};reviews={};candidate_lock=threading.Lock()
    review_receipts=set();slot_receipts=set()
    slot_receipt_lock=threading.Lock()
    dispatch_states={f.work.task_id:(
        checkpoint_states[f.work.task_id]["state"] if checkpoint_states else "not_started")
        for f in plan.fragments}
    recovered_fragments=0
    pre_dispatch_receipt_lock=threading.Lock()
    pre_dispatch_receipts=(checkpoint.used_pre_dispatch_receipts() if checkpoint is not None else set())
    parallel_lock=threading.Lock();active=0;max_active=0
    def exact_count(profile,work):
        if not current():raise PlanRejected("partition authorization unavailable")
        f=by_task.get(work.task_id)
        if f is None or f.work!=work:raise PlanRejected("partition work identity mismatch")
        n=count_tokens(profile,work)
        sequence=token_sequence_sha256(work)
        if (not current() or n!=f.prompt_tokens or sequence!=f.token_sequence_sha256):
            raise PlanRejected("partition tokenizer identity drift")
        return n
    def record_pre_dispatch_refusal(task_id,refusal,*,attempt_id=None,request_sha256=None):
        certified=(refusal.task_id==task_id
            and refusal.plan_sha256==plan.plan_sha256
            and refusal.profile_id==plan.profile_id
            and refusal.model_artifact_fingerprint==model_artifact_fingerprint
            and refusal.request_sent is False
            and isinstance(refusal.receipt_id,str)
            and re.fullmatch(r"[A-Za-z0-9_.:-]{16,256}",refusal.receipt_id)
            and isinstance(refusal.reason,str) and 0<len(refusal.reason)<=128)
        refusal_body=None
        if checkpoint is not None and checkpoint.witness is not None:
            expected={"task_id":task_id,"plan_sha256":plan.plan_sha256,
                "profile_id":plan.profile_id,"attempt_id":attempt_id,
                "request_sha256":request_sha256}
            try:
                refusal_body=checkpoint.broker_refusal_verifier.verify(
                    refusal.certificate,expected=expected,now_ms=clock())
                certified=(certified
                    and refusal_body["certificate_id"]==refusal.receipt_id
                    and refusal_body["reason"]==refusal.reason)
            except Exception:
                certified=False
        elif refusal.certificate is not None:
            certified=False
        with pre_dispatch_receipt_lock:
            if refusal.receipt_id in pre_dispatch_receipts:certified=False
            elif certified:pre_dispatch_receipts.add(refusal.receipt_id)
        if not certified:
            dispatch_states[task_id]="ambiguous"
            if checkpoint is not None:checkpoint.mark_ambiguous(task_id,"uncertified_pre_dispatch_refusal")
            raise PlanRejected("pre-dispatch refusal receipt failed authentication, identity or uniqueness checks")
        dispatch_states[task_id]="not_dispatched"
        if checkpoint is not None:
            if checkpoint.witness is not None:
                checkpoint.mark_not_dispatched(task_id,refusal.reason,
                    refusal_certificate=refusal.certificate)
            else:
                checkpoint.mark_not_dispatched(task_id,refusal.reason,receipt_id=refusal.receipt_id)

    def guarded_broker(profile,planned,deadline):
        nonlocal active,max_active
        task_id=planned.work.task_id
        if not current():
            if checkpoint is not None and dispatch_states[task_id]!="not_dispatched":
                checkpoint.mark_not_dispatched(task_id,"authorization_unavailable")
            dispatch_states[task_id]="not_dispatched"
            raise PlanRejected("partition authorization unavailable")
        if (profile.measured_context_per_slot<planned.prompt_tokens+planned.work.output_tokens+context_reserve
            or time.monotonic()>=deadline):
            if checkpoint is not None and dispatch_states[task_id]!="not_dispatched":
                checkpoint.mark_not_dispatched(task_id,"dispatch_budget_unavailable")
            dispatch_states[task_id]="not_dispatched"
            raise PlanRejected("partition dispatch budget unavailable")
        fragment=by_task[task_id]
        target=getattr(broker,"target",None)
        pin=getattr(target,"pin",None)
        request_identity={"task_id":task_id,"plan_sha256":plan.plan_sha256,
            "profile_id":profile.profile_id,"model":profile.model,
            "model_artifact_fingerprint":model_artifact_fingerprint,
            "runtime_instance_id":getattr(pin,"runtime_instance_id",None),
            "runtime_generation":getattr(target,"generation",None),
            "prompt_sha256":fragment.prompt_sha256,
            "token_sequence_sha256":fragment.token_sequence_sha256,
            "prompt_tokens":fragment.prompt_tokens,
            "output_tokens":fragment.work.output_tokens}
        request_sha256=hashlib.sha256(canonical(request_identity)).hexdigest()
        attempt_id=secrets.token_hex(16)
        broker_planned=(BrokerAttempt(planned.work,planned.prompt_tokens,attempt_id,
            request_sha256,plan.plan_sha256,fragment.prompt_sha256,
            fragment.token_sequence_sha256)
            if checkpoint is not None and checkpoint.witness is not None else planned)
        if checkpoint is not None:
            # FULL-synchronous local commit plus external CAS before any network request.
            if checkpoint.witness is not None:
                checkpoint.mark_in_flight(task_id,attempt_id=attempt_id,request_sha256=request_sha256)
            else:
                checkpoint.mark_in_flight(task_id)
        with parallel_lock:
            active+=1;max_active=max(max_active,active)
        dispatch_states[task_id]="in_flight"
        try:
            try:r=broker(profile,broker_planned,deadline)
            except PreDispatchRefusal as refusal:
                record_pre_dispatch_refusal(task_id,refusal,
                    attempt_id=attempt_id,request_sha256=request_sha256)
                raise
            except Exception as exc:
                # A mobile physical broker may have durably committed the exact
                # terminal event and witness before discovering that slot release
                # or marker cleanup is unconfirmed. Recover only that exact,
                # independently revalidated Completion; never redispatch it.
                if checkpoint is not None:
                    try:
                        persisted_state=checkpoint.snapshot()[task_id]["state"]
                        if persisted_state=="terminal_received":
                            persisted=checkpoint.load_completion(task_id)
                            if isinstance(persisted,Completion) and persisted.task_id==task_id:
                                dispatch_states[task_id]="terminal_received"
                                return persisted
                    except Exception:
                        pass
                receipt=getattr(exc,"pre_dispatch_receipt",None)
                if isinstance(receipt,BrokerPreDispatchReceipt):
                    target=getattr(broker,"target",None)
                    pin=getattr(target,"pin",None)
                    if pin is not None and (
                        receipt.runtime_instance_id!=pin.runtime_instance_id
                        or receipt.generation!=getattr(target,"generation",None)
                        or receipt.model_artifact_fingerprint!=pin.artifact_fingerprint):
                        dispatch_states[task_id]="ambiguous"
                        if checkpoint is not None:
                            checkpoint.mark_ambiguous(task_id,"broker_pre_dispatch_runtime_mismatch")
                        raise PlanRejected("broker pre-dispatch receipt runtime identity mismatch") from exc
                    if checkpoint is not None and checkpoint.witness is not None:
                        if (receipt.attempt_id!=attempt_id
                            or receipt.request_sha256!=request_sha256
                            or receipt.plan_sha256!=plan.plan_sha256
                            or receipt.refusal_certificate is None):
                            dispatch_states[task_id]="ambiguous"
                            checkpoint.mark_ambiguous(task_id,"unsigned_or_unbound_broker_refusal")
                            raise PlanRejected(
                                "witnessed execution requires an attempt-bound signed broker refusal"
                            ) from exc
                    refusal=PreDispatchRefusal(task_id=receipt.task_id,
                        plan_sha256=plan.plan_sha256,profile_id=receipt.profile_id,
                        model_artifact_fingerprint=receipt.model_artifact_fingerprint,
                        receipt_id=receipt.receipt_id,reason=receipt.reason,
                        certificate=receipt.refusal_certificate)
                    record_pre_dispatch_refusal(task_id,refusal,
                        attempt_id=attempt_id,request_sha256=request_sha256)
                    raise refusal from exc
                dispatch_states[task_id]="ambiguous"
                if checkpoint is not None:
                    try:
                        persisted_state=checkpoint.snapshot()[task_id]["state"]
                        if persisted_state=="in_flight":
                            checkpoint.mark_ambiguous(task_id,type(exc).__name__)
                        elif persisted_state=="terminal_received":
                            dispatch_states[task_id]="terminal_received"
                    except Exception:
                        pass
                raise
            if not isinstance(r,Completion):
                dispatch_states[task_id]="ambiguous"
                if checkpoint is not None:checkpoint.mark_ambiguous(task_id,"invalid_terminal_type")
                raise PlanRejected("broker returned no typed terminal receipt")
            if checkpoint is not None:
                persisted_state=checkpoint.snapshot()[task_id]["state"]
                if persisted_state=="in_flight":
                    checkpoint.mark_terminal(task_id,r)
                elif (persisted_state=="terminal_received"
                        and checkpoint.load_completion(task_id)==r):
                    # The physical broker already wrote the exact terminal event
                    # and advanced the external witness before releasing its slot.
                    pass
                else:
                    raise PlanRejected("checkpoint terminal differs from broker completion")
            dispatch_states[task_id]="terminal_received"
            if not current():raise PlanRejected("partition authorization revoked after dispatch")
            return r
        finally:
            with parallel_lock:active-=1
    def verify(work,completion):
        task_id=work.task_id
        if not current():return False
        f=by_task[task_id]
        if (not isinstance(completion,Completion) or completion.task_id!=task_id
            or completion.profile_id!=plan.profile_id or completion.model!=profiles[0].model
            or completion.terminal is not True or completion.finish_reason!="stop"
            or not isinstance(completion.slot_receipt,str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{16,256}",completion.slot_receipt)
            or type(completion.prompt_tokens) is not int or completion.prompt_tokens!=f.prompt_tokens
            or type(completion.completion_tokens) is not int
            or not 0<completion.completion_tokens<=work.output_tokens
            or type(completion.reasoning_tokens) is not int or completion.reasoning_tokens!=0
            or not isinstance(completion.answer,str) or not completion.answer.strip()
            or len(completion.answer.encode("utf-8"))>1024*1024
            or re.search(r"<\s*/?\s*(think|analysis|reasoning)\b",completion.answer,re.I)):
            if checkpoint is not None and dispatch_states[task_id]=="terminal_received":
                checkpoint.mark_rejected(task_id,"invalid_terminal_envelope")
                dispatch_states[task_id]="rejected"
            return False
        with slot_receipt_lock:
            if completion.slot_receipt in slot_receipts:
                if checkpoint is not None and dispatch_states[task_id]=="terminal_received":
                    checkpoint.mark_rejected(task_id,"duplicate_slot_receipt")
                    dispatch_states[task_id]="rejected"
                return False
            slot_receipts.add(completion.slot_receipt)
        try:
            payload=_fragment_payload(f)
            parsed=_parse_answer(completion.answer,contract,plan,f,payload,expected_ids)
        except PlanRejected:
            if checkpoint is not None and dispatch_states[task_id]=="terminal_received":
                checkpoint.mark_rejected(task_id,"fragment_response_rejected")
                dispatch_states[task_id]="rejected"
            return False
        answer_sha=_sha(completion.answer)
        result=review_fragment(contract,plan,f,parsed,answer_sha)
        if not current():return False
        if result is None:
            with candidate_lock:candidates[task_id]=(parsed,answer_sha,None)
            return None
        if (not isinstance(result,FragmentReview)
            or result.contract_sha256!=contract.fingerprint or result.plan_sha256!=plan.plan_sha256
            or result.fragment_sha256!=f.fragment_sha256 or result.prompt_sha256!=f.prompt_sha256
            or result.answer_sha256!=answer_sha or not isinstance(result.reviewer_id,str)
            or not result.reviewer_id.strip() or len(result.reviewer_id)>128
            or not isinstance(result.receipt_id,str) or not result.receipt_id.strip()
            or len(result.receipt_id)>256 or type(result.passed) is not bool):
            if checkpoint is not None and dispatch_states[task_id]=="terminal_received":
                checkpoint.mark_rejected(task_id,"fragment_review_identity_rejected")
                dispatch_states[task_id]="rejected"
            return False
        with candidate_lock:
            if result.receipt_id in review_receipts:
                if checkpoint is not None and dispatch_states[task_id]=="terminal_received":
                    checkpoint.mark_rejected(task_id,"duplicate_fragment_review_receipt")
                    dispatch_states[task_id]="rejected"
                return False
            review_receipts.add(result.receipt_id)
            candidates[task_id]=(parsed,answer_sha,result)
            if result.passed:reviews[task_id]=result
        if checkpoint is not None and dispatch_states[task_id]=="terminal_received":
            if result.passed:
                checkpoint.mark_verified(task_id,completion,parsed,answer_sha,asdict(result))
                dispatch_states[task_id]="verified"
            else:
                checkpoint.mark_rejected(task_id,"independent_fragment_review_failed")
                dispatch_states[task_id]="rejected"
        return result.passed
    # Recover terminal work without repeating inference. The original answer
    # is independently parsed and reviewed again under the current grant.
    if checkpoint is not None:
        for f in plan.fragments:
            task_id=f.work.task_id
            state=dispatch_states[task_id]
            if state=="verified":
                completion,payload=checkpoint.load_verified(task_id)
                parsed=_parse_answer(completion.answer,contract,plan,f,_fragment_payload(f),expected_ids)
                answer_sha=_sha(completion.answer)
                review=FragmentReview(**payload["review"])
                if (payload.get("result")!=parsed or payload.get("answer_sha256")!=answer_sha
                    or completion.profile_id!=plan.profile_id or completion.model!=profiles[0].model
                    or completion.terminal is not True or completion.finish_reason!="stop"
                    or completion.prompt_tokens!=f.prompt_tokens or completion.reasoning_tokens!=0
                    or payload.get("slot_receipt")!=completion.slot_receipt
                    or payload.get("prompt_tokens")!=completion.prompt_tokens
                    or payload.get("completion_tokens")!=completion.completion_tokens
                    or not re.fullmatch(r"[A-Za-z0-9_.:-]{16,256}",completion.slot_receipt)
                    or completion.slot_receipt in slot_receipts
                    or review.contract_sha256!=contract.fingerprint
                    or review.plan_sha256!=plan.plan_sha256
                    or review.fragment_sha256!=f.fragment_sha256
                    or review.prompt_sha256!=f.prompt_sha256 or review.answer_sha256!=answer_sha
                    or review.passed is not True or review.receipt_id in review_receipts):
                    raise PlanRejected("checkpoint verified fragment integrity hold")
                candidates[task_id]=(parsed,answer_sha,review)
                reviews[task_id]=review
                review_receipts.add(review.receipt_id)
                slot_receipts.add(completion.slot_receipt)
                recovered_fragments+=1
            elif state=="terminal_received":
                completion=checkpoint.load_completion(task_id)
                if completion is None:raise PlanRejected("checkpoint terminal receipt unavailable")
                verify(f.work,completion)
                if dispatch_states[task_id]=="verified":recovered_fragments+=1
    pending=[f.work for f in plan.fragments
             if dispatch_states[f.work.task_id] in ("not_started","not_dispatched")]
    if pending:
        outcome=execute(pending,profiles,exact_count,guarded_broker,verify,
            parallel=min(parallel,len(pending)),vram_bytes=vram_bytes,reserve_bytes=reserve_bytes,
            seconds=seconds,context_reserve=context_reserve)
    else:
        outcome={"profile_id":profiles[0].profile_id,"model":profiles[0].model,
            "context_per_slot":profiles[0].measured_context_per_slot,"results":[]}
    if not current():raise PlanRejected("partition authorization revoked after execution")
    covered=[];findings=[];fragment_rows=[]
    by_result={r["task_id"]:r for r in outcome["results"]}
    for f in plan.fragments:
        task_id=f.work.task_id
        if task_id in by_result:continue
        item=candidates.get(task_id)
        if item and task_id in reviews:
            completion=checkpoint.load_completion(task_id) if checkpoint is not None else None
            by_result[task_id]={"task_id":task_id,"status":"verified",
                "slot_receipt":completion.slot_receipt if completion else None,
                "prompt_tokens":completion.prompt_tokens if completion else f.prompt_tokens,
                "completion_tokens":completion.completion_tokens if completion else None}
        elif item:
            by_result[task_id]={"task_id":task_id,"status":"unverified"}
    complete=True
    for f in plan.fragments:
        result=by_result.get(f.work.task_id,{})
        item=candidates.get(f.work.task_id)
        status=result.get("status","blocked")
        if status!="verified" or item is None or f.work.task_id not in reviews:
            complete=False
            fragment_rows.append({"task_id":f.work.task_id,"page_index":f.page_index,
                "start":f.start,"end":f.end,"status":status,
                "answer_sha256":item[1] if item else None,
                "result":item[0] if item else None,
                "review_receipt_id":item[2].receipt_id if item and item[2] else None,
                "reviewer_id":item[2].reviewer_id if item and item[2] else None,
                "slot_receipt":result.get("slot_receipt"),
                "dispatch_state":dispatch_states[f.work.task_id],
                "safe_to_retry_without_duplicate_inference":(
                    dispatch_states[f.work.task_id] in ("not_started","not_dispatched")),
                "prompt_tokens":result.get("prompt_tokens"),
                "completion_tokens":result.get("completion_tokens")})
            continue
        parsed,answer_sha,review=item
        covered.extend(parsed["covered_record_ids"])
        findings.extend(parsed["findings"])
        fragment_rows.append({"task_id":f.work.task_id,"page_index":f.page_index,
            "start":f.start,"end":f.end,"status":"verified","answer_sha256":answer_sha,
            "result":parsed,"review_receipt_id":review.receipt_id,"reviewer_id":review.reviewer_id,
            "slot_receipt":result.get("slot_receipt"),
            "dispatch_state":dispatch_states[f.work.task_id],
            "safe_to_retry_without_duplicate_inference":(
                dispatch_states[f.work.task_id] in ("not_started","not_dispatched")),
            "prompt_tokens":result.get("prompt_tokens"),
            "completion_tokens":result.get("completion_tokens")})
    aggregate_review_retryable=False
    if (complete and len(covered)==len(expected_ids) and set(covered)==expected_ids
        and len(covered)==len(set(covered))):
        aggregate={"schema":"graph-partition-aggregate.v1","contract_sha256":contract.fingerprint,
            "plan_sha256":plan.plan_sha256,"projection_receipt_sha256":bound.receipt_sha256,
            "record_count":len(covered),"covered_record_ids":covered,
            "findings":findings,"limitations":list(_LIMITATIONS),
            "freshness_verified":False,"live_graph_completeness_verified":False,
            "causal_relationships_verified":False,"global_completion_claim":False}
        aggregate_sha=digest(aggregate)
        try:aggregate_review=review_aggregate(contract,plan,aggregate,aggregate_sha)
        except Exception:
            aggregate_review=None
            aggregate_review_retryable=True
        if not current():raise PlanRejected("aggregate authorization revoked")
        if aggregate_review is None:aggregate_review_retryable=True
        if (isinstance(aggregate_review,AggregateReview)
            and aggregate_review.contract_sha256==contract.fingerprint
            and aggregate_review.plan_sha256==plan.plan_sha256
            and aggregate_review.aggregate_sha256==aggregate_sha
            and isinstance(aggregate_review.reviewer_id,str) and aggregate_review.reviewer_id.strip()
            and len(aggregate_review.reviewer_id)<=128
            and isinstance(aggregate_review.receipt_id,str) and aggregate_review.receipt_id.strip()
            and len(aggregate_review.receipt_id)<=256
            and aggregate_review.receipt_id not in review_receipts
            and type(aggregate_review.passed) is bool and aggregate_review.passed):
            final_status="verified"
        else:final_status="hold"
    else:
        aggregate={"schema":"graph-partition-aggregate.v1","contract_sha256":contract.fingerprint,
            "plan_sha256":plan.plan_sha256,"projection_receipt_sha256":bound.receipt_sha256,
            "record_count":len(covered),"covered_record_ids":covered,"findings":findings,
            "limitations":list(_LIMITATIONS),"freshness_verified":False,
            "live_graph_completeness_verified":False,"causal_relationships_verified":False,
            "global_completion_claim":False}
        aggregate_sha=digest(aggregate);aggregate_review=None;final_status="hold"
    bundle={"schema":"graph-partition-delivery.v1","contract_sha256":contract.fingerprint,
        "owner_principal_sha256":_sha(principal),"grant_sha256":g.fingerprint,"projection_receipt_sha256":bound.receipt_sha256,
        "plan_sha256":plan.plan_sha256,"aggregate_sha256":aggregate_sha,
        "status":final_status,"fragments":fragment_rows,"aggregate":aggregate,
        "aggregate_review":None if aggregate_review is None else {
            "reviewer_id":aggregate_review.reviewer_id,"receipt_id":aggregate_review.receipt_id,
            "passed":aggregate_review.passed},
        "execution":{"profile_id":outcome["profile_id"],"model":outcome["model"],
            "parallel_requested":parallel,"parallel_max_observed":max_active,
            "tokenizer_identity":plan.tokenizer_identity,
            "model_artifact_fingerprint":model_artifact_fingerprint,
            "context_per_slot":outcome["context_per_slot"],
            "completion_count":sum(1 for r in fragment_rows if r.get("slot_receipt")),
            "checkpointed":checkpoint is not None,"recovered_fragments":recovered_fragments,
            "admission_granted":False}}
    if not current():raise PlanRejected("partition publication authorization unavailable")
    receipt=store.put(bundle)
    if not current():raise PlanRejected("partition authorization revoked after durable publication")
    if checkpoint is not None and not aggregate_review_retryable:
        states=checkpoint.snapshot()
        if all(states[f.work.task_id]["state"] in ("verified","rejected")
               for f in plan.fragments):
            checkpoint.finalize(final_status,aggregate_sha,receipt["bundle_sha256"])
    return {"status":final_status,"contract_sha256":contract.fingerprint,
        "plan_sha256":plan.plan_sha256,"aggregate_sha256":aggregate_sha,
        "delivery":receipt,"fragments":fragment_rows,"aggregate_review":bundle["aggregate_review"],
        "execution":bundle["execution"],"admission_granted":False}
