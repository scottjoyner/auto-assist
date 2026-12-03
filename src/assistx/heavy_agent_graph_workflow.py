"""Authorized graph-backed specialist workflow, with no runtime admission.

Retrieve and bind the projection once from trusted callbacks, then recheck
authorization/capture age around planning, dispatch, review and publication.
The owner-mediated broker must independently enforce physical runtime custody.
Publication requires an owner transaction/CAS that serializes authorization
with the durable commit. The read path must independently authorize access.
"""
import re
import time
from threading import Lock
from .heavy_agent_graph_context import bind_projection
from .heavy_agent_supervisor import PlanRejected
from .heavy_agent_workflow import run_workflow

def run_graph_workflow(contract,assignment,principal,grant,binding,*,authorize,retrieve,
                       profiles,count_tokens,broker,review,observe,store,publish_if_authorized,
                       other_evidence=(),vram_bytes,reserve_bytes,seconds=300,
                       context_reserve=1024,budget=None,clock=None,graph_encoding=False):
    """Execute a graph-backed workflow under continuous authorization.

    publish_if_authorized must be an owner-authority transaction or CAS that
    serializes its final grant check with store.put against revocation and
    consults a monotonic revocation high-water (restoring a grant must not
    revive an in-flight invocation). A plain authorize(); store.put() callback
    is not sufficient. Delivery read paths must independently authorize the
    principal and grant as well.
    """
    if not callable(publish_if_authorized):
        raise PlanRejected("owner-mediated delivery publication required")
    clock=clock if clock is not None else lambda:int(time.time()*1000)
    lock=Lock()
    denied=False
    highwater=0
    def allowed():
        nonlocal denied,highwater
        with lock:
            if denied:return False
            try:
                now=clock()
                if (type(now) is not int or now<highwater
                    or not grant.issued_at_ms<=now<grant.expires_at_ms
                    or not 0<=now-binding.captured_at_ms<=contract.max_age_ms
                    or authorize(principal,grant,binding) is not True):
                    denied=True
                else:highwater=now
            except Exception:denied=True
            return not denied
    bound=bind_projection(contract,assignment,principal,grant,binding,
                          authorize=authorize,retrieve=retrieve,clock=clock)
    if not allowed():raise PlanRejected("graph workflow authorization unavailable")
    def publish(bundle):
        if not allowed():
            raise PlanRejected("graph delivery authorization unavailable")
        try:
            receipt=publish_if_authorized(principal,grant,binding,bundle,store)
        except PlanRejected:
            raise
        except Exception as exc:
            raise PlanRejected("owner-mediated graph publication unavailable") from exc
        if (not isinstance(receipt,dict)
            or not isinstance(receipt.get("bundle_sha256"),str)
            or not re.fullmatch(r"[0-9a-f]{64}",receipt["bundle_sha256"])
            or type(receipt.get("bytes")) is not int or receipt["bytes"]<0
            or receipt.get("status") not in ("verified","hold")):
            raise PlanRejected("invalid owner-mediated delivery receipt")
        return receipt
    # A caller-supplied clock is for testing/owner policy only; the normal
    # context and task gate still use their real observation clocks.
    return run_workflow(contract,(bound.assignment,),(*bound.evidence,*other_evidence),
        profiles,count_tokens,broker,review,observe,store,parallel=1,
        vram_bytes=vram_bytes,reserve_bytes=reserve_bytes,seconds=seconds,
        context_reserve=context_reserve,budget=budget,authorize=allowed,
        publish=publish,graph_encoding=graph_encoding)
