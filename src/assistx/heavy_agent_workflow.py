"""Integrated non-admitting specialist workflow.

Trusted caller supplies authorized assignments, exact profile qualification,
tokenizer, owner-mediated broker, independent evidence and delivery custody.
No endpoint discovery, external mutation, or runtime admission here.
"""
from dataclasses import asdict
import hashlib
import time

from .heavy_agent_context import prepare_context_batch
from .heavy_agent_delivery import assemble, validate_assignments
from .heavy_agent_supervisor import execute, PlanRejected
from .heavy_agent_task_contract import evaluate

def run_workflow(contract, assignments, evidence, profiles, count_tokens, broker,
                 review, observe, store, *, parallel, vram_bytes, reserve_bytes,
                 seconds=300, context_reserve=1024, budget=None, authorize=None,
                 publish=None, graph_encoding=False):
    """Pack, dispatch, independently check, and retain full output.

    Model proposals never determine assignments or authorization. Both
    answer-bound review and the task contract's independent effect/evidence
    gate must pass. The caller still enforces broker/observer deadlines.
    """
    if type(seconds) is not int or not 10<=seconds<=1800:
        raise PlanRejected("invalid workflow deadline")
    if budget is not None and budget.pin.contract_sha256!=contract.fingerprint:
        raise PlanRejected('budget contract mismatch')
    if budget is not None:
        broker=budget.wrap(broker)
    deadline=time.monotonic()+seconds
    def current():
        if authorize is not None and (time.monotonic()>=deadline or authorize() is not True):
            raise PlanRejected("workflow authorization or deadline unavailable")
    def checked_count(p,w):
        current()
        n=count_tokens(p,w)
        current()
        return n
    current()
    assignments,_,_=validate_assignments(contract,assignments)
    profile,planned,bundles=prepare_context_batch(
        contract,assignments,evidence,profiles,checked_count,parallel=parallel,
        vram_bytes=vram_bytes,reserve_bytes=reserve_bytes,context_reserve=context_reserve,graph_encoding=graph_encoding)
    by_id={p.work.task_id:p for p in planned}
    remaining=int(deadline-time.monotonic())
    if remaining<10:
        raise PlanRejected("workflow planning exhausted deadline")
    def recount(p,w):
        pinned=by_id[w.task_id]
        if p!=profile or w!=pinned.work:
            raise PlanRejected("prepared work identity changed")
        actual=checked_count(p,w)
        if actual!=pinned.prompt_tokens:
            raise PlanRejected("rendered token count drift")
        return actual
    def dispatch(p,t,d):
        if time.monotonic()>=deadline:raise TimeoutError("workflow deadline")
        current()
        # Let the owner broker/budget settle actual work before checking
        # publication authorization. Revocation must not erase usage.
        result=broker(p,t,min(d,deadline))
        current()
        return result
    # No self-certification. Preserve terminal responses as unverified until
    # the independent per-requirement checks in assemble have run.
    outcome=execute([p.work for p in planned],[profile],recount,dispatch,
        lambda *_:None,parallel=parallel,vram_bytes=vram_bytes,
        reserve_bytes=reserve_bytes,seconds=remaining,context_reserve=context_reserve)
    def checked_review(*args):
        if time.monotonic()>=deadline:return None
        current()
        result=review(*args)
        current()
        return result if time.monotonic()<deadline else None
    # Refuse to hand a revoked result to reviewers or the delivery store.
    current()
    bundle=assemble(contract,assignments,outcome,checked_review)
    gate=None
    try:
        if time.monotonic()>=deadline:raise TimeoutError
        current()
        observations,audit=observe(contract,deadline)
        current()
        gate=evaluate(contract,observations,audit=audit)
    except Exception:
        pass
    complete=(bundle["status"]=="verified" and gate is not None
              and gate["status"]=="verified" and time.monotonic()<deadline)
    bundle["status"]="verified" if complete else "hold"
    bundle["contract_gate"]=gate
    bundle["execution"]={
        "profile_id":profile.profile_id,"model":profile.model,
        "parallel_requested":parallel,
        "contexts":[{"task_id":b.work.task_id,"prompt_sha256":b.prompt_sha256,
                     "prompt_tokens":b.prompt_tokens,"output_tokens":b.work.output_tokens,
                     "included":list(b.included),"omitted":[list(x) for x in b.omitted]}
                    for b in bundles],
        "workers":[{k:v for k,v in row.items() if k!="answer"} for row in outcome["results"]]}
    if graph_encoding=="auto":
        bundle["execution"]["graph_encoding"]="auto"
        for context,b in zip(bundle["execution"]["contexts"],bundles):
            context["graph_encoding"]=b.graph_encoding
    elif graph_encoding:
        bundle["execution"]["graph_encoding"]="graph-columnar.v1"
    if budget is not None:
        bundle["execution"]["budget"]=budget.snapshot()
    current()
    if publish is not None and not callable(publish):
        raise PlanRejected("invalid delivery publisher")
    # Graph-backed callers may supply an owner-mediated transaction that
    # serializes final authorization with durable publication. A check here
    # followed by store.put() is not an atomic authorization fence.
    receipt=publish(bundle) if publish is not None else store.put(bundle)
    current()
    if budget is not None and complete:
        # Credit after durable publication; a failure must not publish a
        # fresh verified workflow result. Reconciliation can link the same
        # content-addressed delivery without dispatching more inference.
        budget.link_verified_delivery(contract,store,receipt["bundle_sha256"])
    current()
    return {"contract_sha256":contract.fingerprint,"status":bundle["status"],
            "delivery":receipt,"requirements":bundle["requirements"],
            "contract_gate":gate,"execution":bundle["execution"],
            "admission_granted":False}
