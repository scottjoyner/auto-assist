"""Bind independently pinned graph projections to an authorized task.

The observed_at_ms on an Evidence block describes owner review of the
projection, not freshness of the underlying graph. Only historical
projection analysis is supported. All pages are mandatory; no partial
projection may silently become the basis of an answer.
"""
from dataclasses import dataclass,replace
import hashlib
import re
import time

from .heavy_agent_context import Assignment,Evidence,pack
from .heavy_agent_task_contract import Contract,ID
from .heavy_agent_supervisor import PlanRejected
from .lfm3_sensorgraph_evidence import TraceGrant,verify_page,canonical,digest
from .lfm3_sensorgraph_neighbors import NeighborGrant,verify_edge_page

@dataclass(frozen=True)
class GraphBinding:
    contract_sha256:str
    task_id:str
    requirement_ids:tuple[str,...]
    grant:TraceGrant|NeighborGrant
    reviewed_at_ms:int

def prepare_graph_context(principal,contract,assignment,binding,result,authorize,
                          count_tokens,*,context_limit,reserve=1024,clock=None):
    """Revalidate every page and bind its scope before and after tokenization.

    authorize is the trusted caller's current permission check over the
    entire binding, including the task, requirements and graph grant.
    The returned prompt is a plan, not permission to dispatch it later.
    """
    clock=clock if clock is not None else lambda:int(time.time()*1000)
    def current():
        now=clock()
        if (type(now) is not int or
            not binding.grant.issued_at_ms<=now<binding.grant.expires_at_ms or
            not 0<=now-binding.reviewed_at_ms<=contract.max_age_ms or
            authorize(principal,binding) is not True):
            raise PlanRejected("graph context authorization unavailable")
        return now
    try:
        if (not isinstance(contract,Contract) or not isinstance(assignment,Assignment)
            or not isinstance(binding,GraphBinding)
            or not isinstance(binding.grant,(TraceGrant,NeighborGrant))
            or principal!=binding.grant.principal
            or binding.contract_sha256!=contract.fingerprint
            or binding.task_id!=assignment.task_id
            or not isinstance(binding.requirement_ids,tuple)
            or not binding.requirement_ids
            or len(set(binding.requirement_ids))!=len(binding.requirement_ids)
            or not set(binding.requirement_ids)<=set(assignment.requirement_ids)
            or type(binding.reviewed_at_ms) is not int
            or not binding.grant.issued_at_ms<=binding.reviewed_at_ms<binding.grant.expires_at_ms):
            raise PlanRejected("graph context binding mismatch")
        # No freshness assertions, state changes, or causal proof from this adapter.
        req={r.requirement_id:r for r in contract.requirements}
        if any(req[r].kind not in ("read","answer") or
               req[r].check_id!="historical_graph_projection" for r in binding.requirement_ids):
            raise PlanRejected("unsupported graph evidence requirement")
        current()
        g=binding.grant
        trace=isinstance(g,TraceGrant)
        schema="lfm3-sensorgraph-projection.v1" if trace else "lfm3-sensorgraph-adjacency.v1"
        receipt=digest({"grant_sha256":g.fingerprint,"pages":[p.sha256 for p in g.pages]})
        if (not isinstance(result,dict) or result.get("schema")!=schema
            or result.get("status")!="verified_against_pinned_projection"
            or result.get("request_id")!=g.request_id
            or result.get("grant_sha256")!=g.fingerprint
            or result.get("receipt_sha256")!=receipt
            or any(result.get(k) is not False for k in
                   ("freshness_verified","live_graph_completeness_verified","admission_granted"))
            or not isinstance(result.get("partitions"),list)
            or len(result["partitions"])!=len(g.pages)):
            raise PlanRejected("graph projection receipt mismatch")
        caveats={"freshness_verified":False,"live_graph_completeness_verified":False,
                 "historical_projection_only":True}
        extra=("raw_message_completeness_verified",) if trace else (
            "endpoint_existence_verified","causal_relationships_verified")
        for k in extra:
            if result.get(k) is not False:raise PlanRejected("unsupported graph assertion")
            caveats[k]=False
        evidence=[];previous="";size=0
        for i,(pin,part) in enumerate(zip(g.pages,result["partitions"])):
            if (not isinstance(part,dict) or set(part)!={"index","page_sha256","rows","projection"}
                or type(part["index"]) is not int or part["index"]!=i
                or type(part["rows"]) is not int or part["rows"]!=pin.rows
                or part["page_sha256"]!=pin.sha256):
                raise PlanRejected("graph partition manifest mismatch")
            if trace:
                previous,raw=verify_page(part["projection"],g,i,previous)
            else:
                previous,raw,_=verify_edge_page(part["projection"],g,i,previous)
            size+=len(raw)
            if size>2*1024*1024:raise PlanRejected("graph projection exceeds bound")
            # Preserve the entire page and its caveats; no model summary.
            body=canonical({"schema":schema,"scope_sha256":g.fingerprint,
                "projection_receipt":receipt,"page_index":i,"page_count":len(g.pages),
                "page_sha256":pin.sha256,"limitations":caveats,
                "projection":part["projection"]}).decode("utf-8")
            eid="graph-"+digest([binding.contract_sha256,g.fingerprint,i])
            rid=digest([receipt,i,pin.sha256])
            evidence.append(Evidence(eid,"sensorgraph-projection",rid,
                binding.requirement_ids,body,hashlib.sha256(body.encode()).hexdigest(),
                binding.reviewed_at_ms,100,"recorded_graph_projection"))
        # This interface is graph-only; unrelated required evidence must not
        # disappear. Callers may use the returned blocks in a separate plan.
        ids=tuple(e.evidence_id for e in evidence)
        if not set(assignment.required_evidence_ids)<=set(ids):
            raise PlanRejected("other mandatory evidence unavailable")
        a=replace(assignment,required_evidence_ids=ids)
        packed=pack(contract,a,evidence,count_tokens,context_limit=context_limit,
                    reserve=reserve,now_ms=current())
        current()
        if set(packed.included)!=set(ids) or packed.omitted:
            raise PlanRejected("graph context coverage incomplete")
        return a,tuple(evidence),packed
    except PlanRejected:raise
    except Exception as exc:raise PlanRejected("graph context unavailable") from exc


# Capture-time-pinned contract integration; distinct from the review-time adapter.
_SHA=re.compile(r"[0-9a-f]{64}")

@dataclass(frozen=True)
class ProjectionBinding:
    contract_sha256:str
    assignment_id:str
    requirement_id:str
    grant_sha256:str
    captured_at_ms:int

    def __post_init__(self):
        if (any(not isinstance(x,str) or not _SHA.fullmatch(x)
                for x in (self.contract_sha256,self.grant_sha256))
            or not isinstance(self.assignment_id,str) or not isinstance(self.requirement_id,str)
            or type(self.captured_at_ms) is not int or self.captured_at_ms<=0):
            raise PlanRejected("invalid graph context binding")

@dataclass(frozen=True)
class BoundProjection:
    assignment:Assignment
    evidence:tuple[Evidence,...]
    receipt_sha256:str
    binding:ProjectionBinding
    grant:TraceGrant|NeighborGrant

def bind_projection(contract,assignment,principal,grant,binding,*,authorize,retrieve,clock=None):
    """Reverify each returned page against the approved grant, then bind all
    pages and their manifest as mandatory context. No partial package is returned.
    The capture timestamp is owner-attested metadata, not source freshness.
    """
    clock=clock if clock is not None else lambda:int(time.time()*1000)
    if (not isinstance(contract,Contract) or not isinstance(assignment,Assignment)
        or not isinstance(grant,(TraceGrant,NeighborGrant)) or not isinstance(binding,ProjectionBinding)
        or principal!=grant.principal or binding.contract_sha256!=contract.fingerprint
        or binding.assignment_id!=assignment.task_id or binding.grant_sha256!=grant.fingerprint
        or binding.requirement_id not in assignment.requirement_ids):
        raise PlanRejected("graph context identity mismatch")
    req=next((r for r in contract.requirements if r.requirement_id==binding.requirement_id),None)
    if (req is None or req.kind not in ("read","answer")
        or req.check_id!="sensorgraph_pinned_projection" or req.target!=grant.source_id
        or req.expected!=grant.fingerprint):
        raise PlanRejected("graph context requirement is not a pinned projection")
    def current():
        now=clock()
        if (type(now) is not int or not grant.issued_at_ms<=now<grant.expires_at_ms
            or binding.captured_at_ms>grant.issued_at_ms
            or not 0<=now-binding.captured_at_ms<=contract.max_age_ms
            or authorize(principal,grant,binding) is not True):
            raise PlanRejected("graph context authorization or capture age unavailable")
    try:
        current()
        result=retrieve(principal,grant)
        current()
        trace=isinstance(grant,TraceGrant)
        schema="lfm3-sensorgraph-projection.v1" if trace else "lfm3-sensorgraph-adjacency.v1"
        receipt=digest({"grant_sha256":grant.fingerprint,"pages":[p.sha256 for p in grant.pages]})
        if (not isinstance(result,dict) or result.get("schema")!=schema
            or result.get("status")!="verified_against_pinned_projection"
            or result.get("request_id")!=grant.request_id or result.get("grant_sha256")!=grant.fingerprint
            or result.get("receipt_sha256")!=receipt or type(result.get("model_calls")) is not int
            or result["model_calls"]!=0
            or any(result.get(k) is not False for k in ("freshness_verified","live_graph_completeness_verified","admission_granted"))
            or not isinstance(result.get("partitions"),list) or len(result["partitions"])!=len(grant.pages)):
            raise PlanRejected("graph projection receipt mismatch")
        count_key="rows" if trace else "edges"
        count=sum(p.rows for p in grant.pages)
        if type(result.get(count_key)) is not int or result[count_key]!=count:
            raise PlanRejected("graph projection count mismatch")
        flags={"freshness_verified":False,"live_graph_completeness_verified":False}
        flags.update({"raw_message_completeness_verified":False} if trace else
                     {"endpoint_existence_verified":False,"causal_relationships_verified":False})
        if any(result.get(k) is not False for k in flags):
            raise PlanRejected("graph projection overclaims evidence")
        source="sensorgraph:"+hashlib.sha256(grant.source_id.encode()).hexdigest()
        prefix="graph-"+digest({"grant":grant.fingerprint,"contract":contract.fingerprint,
                               "assignment":assignment.task_id,"requirement":req.requirement_id})
        blocks=[]
        def block(label,payload):
            content=canonical(payload).decode()
            return Evidence(prefix+"-"+label,source,digest({"receipt":receipt,"block":label,
                "binding":prefix}), (req.requirement_id,),content,hashlib.sha256(content.encode()).hexdigest(),
                binding.captured_at_ms,100,"recorded_graph_projection")
        manifest={"schema":"graph-context-manifest.v1","grant_sha256":grant.fingerprint,
            "receipt_sha256":receipt,"captured_at_ms_owner_attested":binding.captured_at_ms,
            "projection_kind":"trace" if trace else "adjacency",
            "historical_projection_only":True,"record_count":count,"pages":[{"index":i,"sha256":p.sha256,"rows":p.rows}
                for i,p in enumerate(grant.pages)],**flags}
        blocks.append(block("manifest",manifest))
        previous="";total=0;truncated=0;neighbors=set()
        for i,(pin,p) in enumerate(zip(grant.pages,result["partitions"])):
            if (not isinstance(p,dict) or set(p)!={"index","page_sha256","rows","projection"}
                or type(p["index"]) is not int or p["index"]!=i
                or type(p["rows"]) is not int or p["rows"]!=pin.rows or p["page_sha256"]!=pin.sha256
                or previous!=pin.cursor):
                raise PlanRejected("graph partition identity mismatch")
            if trace:
                previous,raw=verify_page(p["projection"],grant,i,previous)
                truncated+=sum(r["message_truncated"] for r in p["projection"]["results"])
            else:
                previous,raw,adjacent=verify_edge_page(p["projection"],grant,i,previous)
                neighbors.update(adjacent)
            total+=len(raw)
            if total>2*1024*1024:raise PlanRejected("graph projection exceeds context input bound")
            blocks.append(block(f"page-{i:02}",{"schema":"graph-context-page.v1",
                "manifest_id":blocks[0].evidence_id,"receipt_sha256":receipt,**p,**flags}))
        if trace:
            if type(result.get("truncated_messages")) is not int or result["truncated_messages"]!=truncated:
                raise PlanRejected("graph truncation count mismatch")
        elif result.get("neighbor_ids")!=sorted(neighbors):
            raise PlanRejected("graph adjacency summary mismatch")
        ids=tuple(e.evidence_id for e in blocks)
        required=assignment.required_evidence_ids+ids
        if len(required)>64 or len(set(required))!=len(required):
            raise PlanRejected("graph context evidence budget or identity conflict")
        current()
        return BoundProjection(replace(assignment,required_evidence_ids=required),tuple(blocks),receipt,binding,grant)
    except PlanRejected:raise
    except Exception as e:raise PlanRejected("graph context binding unavailable") from e

def pack_projection(contract,bound,other_evidence,count_tokens,*,principal,authorize,
                    context_limit,reserve=1024,clock=None,graph_encoding=False):
    """Recheck owner authorization around exact-token planning, not dispatch."""
    clock=clock if clock is not None else lambda:int(time.time()*1000)
    if (not isinstance(bound,BoundProjection) or not isinstance(contract,Contract)
        or principal!=bound.grant.principal
        or bound.binding.contract_sha256!=contract.fingerprint
        or bound.binding.grant_sha256!=bound.grant.fingerprint
        or bound.binding.assignment_id!=bound.assignment.task_id):
        raise PlanRejected("bound projection identity mismatch")
    def current():
        now=clock()
        if (type(now) is not int or not bound.grant.issued_at_ms<=now<bound.grant.expires_at_ms
            or not 0<=now-bound.binding.captured_at_ms<=contract.max_age_ms
            or authorize(principal,bound.grant,bound.binding) is not True):
            raise PlanRejected("graph planning authorization unavailable")
        return now
    try:
        packed=pack(contract,bound.assignment,(*bound.evidence,*other_evidence),count_tokens,
                    context_limit=context_limit,reserve=reserve,now_ms=current(),graph_encoding=graph_encoding)
        current()
        if not set(e.evidence_id for e in bound.evidence)<=set(packed.included):
            raise PlanRejected("graph context coverage incomplete")
        return packed
    except PlanRejected:raise
    except Exception as e:raise PlanRejected("graph planning unavailable") from e
