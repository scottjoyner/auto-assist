"""Read-only endpoint observations, never admission or task verification.

Only owner-configured endpoints may be probed. Idle slots are instantaneous
observations, not utilization over a window. Cumulative native metrics are
not equivalent to verified task ledger accounting. No inference is issued.
"""
from dataclasses import dataclass
import re
import time
from urllib.parse import urlsplit

from .heavy_agent_native_transport import _decode

class UsageUnavailable(ValueError):
    pass

_ID=re.compile(r"[A-Za-z0-9_.:-]{1,160}")
_SHA=re.compile(r"[0-9a-f]{64}")
COUNTERS={"llamacpp:prompt_tokens_total":"prompt_tokens",
          "llamacpp:tokens_predicted_total":"generated_tokens"}

@dataclass(frozen=True)
class Endpoint:
    node: str
    lane: str
    base: str
    model: str
    native: bool

    def __post_init__(self):
        p=urlsplit(self.base)
        if (not all(isinstance(v,str) and _ID.fullmatch(v) for v in (self.node,self.lane))
            or not isinstance(self.model,str) or not 1<=len(self.model)<=256
            or p.scheme!="http" or not p.hostname or p.username or p.password
            or p.path or p.query or p.fragment or not p.port
            or type(self.native) is not bool):
            raise UsageUnavailable("invalid owner endpoint")

def parse_counters(raw):
    """Recognize only unlabeled, exact nonnegative integer native counters."""
    if not isinstance(raw,bytes) or len(raw)>262144:
        raise UsageUnavailable("invalid metrics size")
    found={}
    for line in raw.decode("utf-8").splitlines():
        if not line or line.startswith("#"):continue
        fields=line.split()
        if not fields or fields[0] not in COUNTERS:continue
        key=COUNTERS[fields[0]]
        if key in found or len(fields)!=2 or not re.fullmatch(r"[0-9]{1,20}",fields[1]):
            raise UsageUnavailable("ambiguous native counter")
        n=int(fields[1])
        if n>2**64-1:raise UsageUnavailable("counter out of bounds")
        found[key]=n
    if set(found)!=set(COUNTERS.values()):
        raise UsageUnavailable("required native counters absent")
    return found

def observe(endpoint,fetch,*,continuity=None):
    """Continuity is an optional trusted callback returning an owner epoch hash.

    The callback must independently establish non-reused runtime identity,
    including model generation and counter continuity. HTTP identity alone is
    insufficient. Callers without such evidence must leave it unset.
    """
    if not isinstance(endpoint,Endpoint):raise UsageUnavailable("owner endpoint required")
    row={"node":endpoint.node,"lane":endpoint.lane,"model":endpoint.model,
         "identity":"unavailable","slots":None,"counters":None,
         "counter_status":"unavailable","continuity_epoch":None,
         "observed_at_ms":int(time.time()*1000),"admission_granted":False}
    def epoch():
        v=continuity(endpoint) if continuity is not None else None
        return v if isinstance(v,str) and _SHA.fullmatch(v) else None
    try:
        before=epoch()
        models=_decode(fetch(endpoint,"/v1/models"))
        if not isinstance(models.get("data"),list) or len(models["data"])!=1 or models["data"][0].get("id")!=endpoint.model:
            row["identity"]="mismatch"
            return row
        row["identity"]="matched_alias"
    except Exception:
        return row
    if not endpoint.native:
        row["counter_status"]="unsupported_adapter"
        return row
    try:
        slots=_decode(fetch(endpoint,"/slots"))
        if not isinstance(slots,list) or not 1<=len(slots)<=64:
            raise UsageUnavailable("slot telemetry unavailable")
        ids=[]
        for s in slots:
            if (type(s["id"]) is not int or type(s["n_ctx"]) is not int
                or not 1<=s["n_ctx"]<=2**22 or type(s["is_processing"]) is not bool):
                raise UsageUnavailable("invalid slot")
            ids.append(s["id"])
        if sorted(ids)!=list(range(len(slots))):raise UsageUnavailable("ambiguous slots")
        row["slots"]={"reported":len(slots),"processing":sum(s["is_processing"] for s in slots),
                      "context_per_slot":[s["n_ctx"] for s in sorted(slots,key=lambda s:s["id"])]}
    except Exception:
        pass
    try:
        row["counters"]=parse_counters(fetch(endpoint,"/metrics"))
        after=epoch()
        row["counter_status"]="observed_unpinned"
        if before is not None and after==before:
            row["continuity_epoch"]=before
            row["counter_status"]="owner_pinned"
    except Exception:
        row["counters"]=None
    row["observed_at_ms"]=int(time.time()*1000)
    return row

def delta(a,b):
    """No rate or token delta without a matching independently pinned epoch."""
    if (any(a.get(k)!=b.get(k) for k in ("node","lane","model","continuity_epoch"))
        or not isinstance(a.get("continuity_epoch"),str) or not _SHA.fullmatch(a["continuity_epoch"])
        or any(r.get("counter_status")!="owner_pinned" or r.get("identity")!="matched_alias"
               or r.get("admission_granted") is not False for r in (a,b))):
        raise UsageUnavailable("counter continuity unavailable")
    t,u=a["observed_at_ms"],b["observed_at_ms"]
    if type(t) is not int or type(u) is not int or not 0<u-t<=31*86400000:
        raise UsageUnavailable("invalid counter interval")
    values={}
    for k in COUNTERS.values():
        x,y=a["counters"][k],b["counters"][k]
        if type(x) is not int or type(y) is not int or not 0<=x<=y<=2**64-1:
            raise UsageUnavailable("counter reset or invalid value")
        values[k]=y-x
    return {"interval_ms":u-t,**values,"verified_productivity":False,"admission_granted":False}
