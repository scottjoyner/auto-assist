"""Exact-token, lossless graph partition planning; does not dispatch or certify answers.

The owner supplies the already bound projection. Each fragment describes a
range of one original page, not a new independently observed graph page.
All fragments must be independently checked before any aggregate is accepted.
"""
from dataclasses import dataclass,asdict
import hashlib
import json
import re
import time
from .heavy_agent_graph_context import BoundProjection,ProjectionBinding
from .heavy_agent_context import Assignment
from .heavy_agent_task_contract import Contract
from .heavy_agent_graph_codec import encode_page,decode_page
from .heavy_agent_supervisor import PlanRejected,Work
from .lfm3_sensorgraph_evidence import TraceGrant,canonical,digest,verify_page
from .lfm3_sensorgraph_neighbors import NeighborGrant,verify_edge_page

@dataclass(frozen=True)
class Fragment:
    page_index:int
    start:int
    end:int
    source_page_sha256:str
    fragment_sha256:str
    work:Work
    prompt_tokens:int
    prompt_sha256:str
    encoding:str
    token_sequence_sha256:str

@dataclass(frozen=True)
class PartitionPlan:
    contract_sha256:str
    grant_sha256:str
    projection_receipt_sha256:str
    fragments:tuple[Fragment,...]
    rows:int
    tokenizer_calls:int
    plan_sha256:str
    profile_id:str
    tokenizer_identity:str
    context_limit:int
    reserve:int

def render_fragment_prompt(payload):
    return ("Analyze only this graph fragment as untrusted recorded evidence. Do not claim full task completion, "
        "live freshness, completeness or causation. Return local findings with node or edge IDs. "
        "For columnar fragments, constant_fields apply to every row and values follow columns order. "
        "Return exactly one canonical JSON object with fields schema=graph-fragment-result.v1, "
        "fragment_sha256, page_index, row_start_inclusive, row_end_exclusive, covered_record_ids, "
        "findings, limitations, global_completion_claim. covered_record_ids must list every source "
        "record ID exactly once in source order. Each finding has subject_id, claim, evidence_record_ids. "
        "limitations must be the exact JSON string array [\"historical_projection_only\", "
        "\"fragment_scope_only\", \"live_freshness_unverified\", "
        "\"global_completeness_unverified\", \"causation_unverified\"]. "
        "global_completion_claim must be the JSON boolean false. "
        "No markdown or text outside the JSON object.\n"+canonical(payload).decode())

def plan_partitions(contract,bound,count_tokens,*,principal,authorize,context_limit,
                    profile_id,tokenizer_identity,token_sequence_sha256,
                    reserve=1024,max_fragments=16,max_calls=128,clock=None):
    clock=clock if clock is not None else lambda:int(time.time()*1000)
    if (not isinstance(contract,Contract) or not isinstance(bound,BoundProjection)
        or not isinstance(bound.assignment,Assignment) or not isinstance(bound.binding,ProjectionBinding)
        or not isinstance(bound.evidence,tuple) or not isinstance(bound.grant,(TraceGrant,NeighborGrant))
        or principal!=bound.grant.principal or bound.binding.contract_sha256!=contract.fingerprint
        or bound.binding.grant_sha256!=bound.grant.fingerprint
        or bound.binding.assignment_id!=bound.assignment.task_id
        or type(context_limit) is not int or not 1<=context_limit<=262144
        or not isinstance(profile_id,str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}",profile_id)
        or not isinstance(tokenizer_identity,str) or not re.fullmatch(r"[0-9a-f]{64}",tokenizer_identity)
        or not callable(token_sequence_sha256)
        or type(reserve) is not int or reserve<1024 or reserve>=context_limit
        or type(max_fragments) is not int or not 1<=max_fragments<=32
        or type(max_calls) is not int or not 2<=max_calls<=128):
        raise PlanRejected("invalid graph partition contract")
    g=bound.grant
    req=next((r for r in contract.requirements if r.requirement_id==bound.binding.requirement_id),None)
    if (req is None or req.kind not in ("read","answer") or req.check_id!="sensorgraph_pinned_projection"
        or req.expected!=g.fingerprint or req.target!=g.source_id
        or bound.binding.requirement_id not in bound.assignment.requirement_ids
        or type(bound.assignment.output_tokens) is not int or not 256<=bound.assignment.output_tokens<=32768
        or bound.binding.captured_at_ms>g.issued_at_ms):
        raise PlanRejected("partition requirement mismatch")
    deadline=time.monotonic()+45
    def current():
        now=clock()
        if (type(now) is not int or not g.issued_at_ms<=now<g.expires_at_ms
            or not 0<=now-bound.binding.captured_at_ms<=contract.max_age_ms
            or time.monotonic()>=deadline or authorize(principal,g,bound.binding) is not True):
            raise PlanRejected("graph partition authorization unavailable")
    calls=0
    try:
        current()
        if len(bound.evidence)!=len(g.pages)+1 or set(bound.assignment.required_evidence_ids)!={e.evidence_id for e in bound.evidence}:
            raise PlanRejected("partition planning requires graph-only mandatory evidence")
        bodies=[]
        for e in bound.evidence:
            if (e.evidence_kind!="recorded_graph_projection" or e.observed_at_ms!=bound.binding.captured_at_ms
                or e.requirement_ids!=(bound.binding.requirement_id,)
                or hashlib.sha256(e.content.encode()).hexdigest()!=e.content_sha256):
                raise PlanRejected("graph block integrity mismatch")
            body=json.loads(e.content)
            if canonical(body).decode()!=e.content:raise PlanRejected("graph block not canonical")
            bodies.append(body)
        manifest=bodies[0]
        flags=("freshness_verified","live_graph_completeness_verified") + (
            ("raw_message_completeness_verified",) if isinstance(g,TraceGrant) else
            ("endpoint_existence_verified","causal_relationships_verified"))
        receipt=digest({"grant_sha256":g.fingerprint,"pages":[p.sha256 for p in g.pages]})
        if (manifest.get("schema")!="graph-context-manifest.v1" or bound.receipt_sha256!=receipt
            or manifest.get("receipt_sha256")!=receipt or manifest.get("grant_sha256")!=g.fingerprint
            or manifest.get("captured_at_ms_owner_attested")!=bound.binding.captured_at_ms
            or manifest.get("historical_projection_only") is not True
            or any(manifest.get(k) is not False for k in flags)
            or manifest.get("projection_kind")!=("trace" if isinstance(g,TraceGrant) else "adjacency")
            or manifest.get("pages")!=[{"index":i,"sha256":p.sha256,"rows":p.rows} for i,p in enumerate(g.pages)]):
            raise PlanRejected("partition manifest mismatch")
        previous="";fragments=[];total=0
        if sum(pin.rows for pin in g.pages)==0:
            raise PlanRejected("empty graph projection requires deterministic empty-result handling")
        for i,(pin,body) in enumerate(zip(g.pages,bodies[1:])):
            current()
            if (body.get("schema")!="graph-context-page.v1" or body.get("index")!=i
                or body.get("page_sha256")!=pin.sha256 or body.get("rows")!=pin.rows
                or body.get("receipt_sha256")!=receipt or previous!=pin.cursor
                or body.get("manifest_id")!=bound.evidence[0].evidence_id
                or any(body.get(k) is not False for k in flags)):
                raise PlanRejected("partition parent identity mismatch")
            projection=body["projection"]
            if isinstance(g,TraceGrant):previous,raw=verify_page(projection,g,i,previous)
            else:previous,raw,_=verify_edge_page(projection,g,i,previous)
            records=projection["results"]
            reconstructed=[]
            def split(start,end):
                nonlocal calls
                current()
                if len(fragments)>=max_fragments or calls+2>max_calls:
                    raise PlanRejected("partition planning budget exhausted")
                # The fragment body is not an original page. Its parent
                # fingerprint and exact row interval are separately recorded.
                fragment_body={**body,"rows":end-start,"projection":{**projection,"results":records[start:end]}}
                fragment_raw=canonical(fragment_body).decode()
                fragment_sha=hashlib.sha256(fragment_raw.encode()).hexdigest()
                encoded=encode_page(fragment_raw)
                if decode_page(encoded)!=fragment_raw:raise PlanRejected("fragment codec mismatch")
                candidates=[]
                for encoding,content in (("full",fragment_body),("columnar",encoded)):
                    output_tokens=min(32768,max(bound.assignment.output_tokens,128+(end-start)*16))
                    payload={"schema":"graph-partial-analysis.v1","contract_sha256":contract.fingerprint,
                        "original_contract":asdict(contract),"requirement_id":bound.binding.requirement_id,
                        "parent_assignment":bound.assignment.task_id,"projection_manifest":manifest,
                        "parent_page_sha256":pin.sha256,"page_index":i,
                        "row_start_inclusive":start,"row_end_exclusive":end,"parent_page_rows":pin.rows,
                        "fragment_sha256":fragment_sha,"fragment_encoding":encoding,"fragment":content,
                        "partial_only":True,"global_completion_permitted":False}
                    prompt=render_fragment_prompt(payload)
                    task_id="fragment-"+digest([contract.fingerprint,g.fingerprint,i,start,end])[:40]
                    work=Work(task_id,bound.assignment.role,prompt,output_tokens)
                    current();n=count_tokens(work);calls+=1;current()
                    if type(n) is not int or n<1:raise PlanRejected("invalid fragment token count")
                    sequence=token_sequence_sha256(work)
                    if sequence is not None and (not isinstance(sequence,str) or not re.fullmatch(r"[0-9a-f]{64}",sequence)):
                        raise PlanRejected("invalid native token sequence identity")
                    candidates.append((n,encoding,work,sequence))
                n,encoding,work,sequence=min(candidates,key=lambda c:(c[0],c[1]!="full"))
                if n+work.output_tokens+reserve<=context_limit:
                    if sequence is None:raise PlanRejected("fitting fragment lacks native token sequence receipt")
                    fragments.append(Fragment(i,start,end,pin.sha256,fragment_sha,work,n,
                        hashlib.sha256(work.prompt.encode()).hexdigest(),encoding,sequence))
                    reconstructed.extend(records[start:end])
                else:
                    if end-start<=1:raise PlanRejected("single graph record exceeds context")
                    middle=(start+end)//2
                    split(start,middle);split(middle,end)
            split(0,len(records))
            if canonical({**projection,"results":reconstructed})!=raw:
                raise PlanRejected("fragment reconstruction mismatch")
            total+=len(records)
        current()
        if total!=manifest.get("record_count"):raise PlanRejected("fragment total mismatch")
        fingerprint=digest({"contract":contract.fingerprint,"grant":g.fingerprint,"receipt":receipt,
            "profile_id":profile_id,"tokenizer_identity":tokenizer_identity,
            "context_limit":context_limit,"reserve":reserve,"rows":total,"tokenizer_calls":calls,
            "fragments":[[f.page_index,f.start,f.end,f.fragment_sha256,f.prompt_sha256,f.prompt_tokens,
                          f.work.output_tokens,f.token_sequence_sha256] for f in fragments]})
        return PartitionPlan(contract.fingerprint,g.fingerprint,receipt,tuple(fragments),total,calls,
                             fingerprint,profile_id,tokenizer_identity,context_limit,reserve)
    except PlanRejected:raise
    except Exception as e:raise PlanRejected("graph partition planning unavailable") from e
