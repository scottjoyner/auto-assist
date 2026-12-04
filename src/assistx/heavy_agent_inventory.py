"""Read-only fleet discovery and conservative per-node capacity policy.

A catalog is not a loaded-model witness. Native idle slots are observations,
not grants. Configured LM Studio parallelism is not measured capacity.
Physical device identity and owner admission remain external prerequisites.
"""
from dataclasses import dataclass
import hashlib
import re

from .heavy_agent_native_transport import _decode

class InventoryHold(ValueError):
    pass

@dataclass(frozen=True)
class Lane:
    node: str
    port: int
    base: str

def alias(value):
    if not isinstance(value,str) or not 1<=len(value)<=2048 or any(ord(c)<32 for c in value):
        raise InventoryHold("invalid model alias")
    # Do not emit local filesystem paths. Keep a stable identity digest.
    return {"model":value.rsplit("/",1)[-1] if value.startswith("/") else value,
            "alias_sha256":hashlib.sha256(value.encode()).hexdigest()}

def observe(lane,fetch):
    row={"node":lane.node,"port":lane.port,"status":"unreachable",
         "adapter":None,"models":[],"reported_slots":None,
         "idle_slots":None,"admission_granted":False}
    try:
        d=_decode(fetch(lane,"/v1/models"))
        models=d["data"]
        if not isinstance(models,list) or not 1<=len(models)<=512:
            raise InventoryHold("invalid catalog")
        ids=[m["id"] for m in models]
        if len(set(ids))!=len(ids):raise InventoryHold("ambiguous catalog")
        for v in ids:alias(v)
        row["status"]="catalog_only"
    except Exception:
        return row
    try:
        slots=_decode(fetch(lane,"/slots"))
        if not isinstance(slots,list) or not 1<=len(slots)<=64 or len(ids)!=1:
            raise InventoryHold("native slot identity unavailable")
        for s in slots:
            if (type(s["id"]) is not int or type(s["n_ctx"]) is not int
                or not 1<=s["n_ctx"]<=2**22 or type(s["is_processing"]) is not bool):
                raise InventoryHold("invalid slot")
        if sorted(s["id"] for s in slots)!=list(range(len(slots))):
            raise InventoryHold("duplicate or missing slot")
        if _decode(fetch(lane,"/v1/models"))["data"]!=models:
            raise InventoryHold("catalog drift")
        row.update(status="native_observed",adapter="native",
                   models=[alias(ids[0])],reported_slots=len(slots),
                   idle_slots=sum(not s["is_processing"] for s in slots),
                   context_per_slot=[s["n_ctx"] for s in sorted(slots,key=lambda s:s["id"])])
        return row
    except Exception:
        pass
    try:
        catalog=_decode(fetch(lane,"/api/v1/models"))["models"]
        if not isinstance(catalog,list) or len(catalog)>512:
            raise InventoryHold("invalid loaded catalog")
        loaded=[];embedding=0;seen=set()
        for m in catalog:
            instances=m.get("loaded_instances",[])
            if not isinstance(instances,list) or len(instances)>64:
                raise InventoryHold("invalid instances")
            for i in instances:
                ident=i["id"]
                if ident in seen:raise InventoryHold("duplicate loaded identity")
                seen.add(ident)
                if m["type"]=="embedding":
                    embedding+=1;continue
                if m["type"]!="llm":raise InventoryHold("unknown loaded model type")
                c=i["config"];ctx=c["context_length"];parallel=c["parallel"]
                if (type(ctx) is not int or not 1<=ctx<=2**22
                    or type(parallel) is not int or not 1<=parallel<=64):
                    raise InventoryHold("invalid configured capacity")
                if ident not in ids:raise InventoryHold("loaded model absent from catalog")
                loaded.append({**alias(ident),"configured_context":ctx,"configured_parallel":parallel})
        row.update(status="loaded_config_observed",adapter="lmstudio",
                   models=loaded,embedding_instances=embedding)
    except Exception:
        pass
    return row

def assess(rows,policy,presence):
    """Report observed workload eligibility gaps; do not allocate or dispatch.

    Policy limits count loaded generative instances, not native slots.
    Missing lanes and offline peers are never treated as idle.
    """
    if (not isinstance(policy,dict) or not policy
        or any(not isinstance(n,str) or type(v) is not int or not 0<=v<=8 for n,v in policy.items())):
        raise InventoryHold("invalid node policy")
    by_node={n:[] for n in policy};seen=set()
    for r in rows:
        key=(r["node"],r["port"])
        if r["node"] not in by_node or key in seen or r.get("admission_granted") is not False:
            raise InventoryHold("unknown or duplicate observation")
        seen.add(key);by_node[r["node"]].append(r)
    result=[]
    for node,cap in policy.items():
        lanes=by_node[node]
        known=[r for r in lanes if r["status"] in ("native_observed","loaded_config_observed")]
        count=sum(len(r["models"]) for r in known)
        idle=sum(r["idle_slots"] for r in known if r["adapter"]=="native")
        status="nas_only" if cap==0 else "offline" if presence.get(node) is False else (
            "over_policy_observed" if count>cap else "observed_not_admitted" if known else "unknown")
        if cap==0 and count:status="policy_conflict_observed"
        result.append({"node":node,"status":status,"generative_instance_limit":cap,
                       "observed_generative_instances":count if known else None,
                       "observed_native_idle_slots":idle if any(r["adapter"]=="native" for r in known) else None,
                       "probed_lanes":len(lanes),"unresolved_lanes":len(lanes)-len(known),
                       "dispatchable_slots":0})
    return {"schema":"heavy-fleet-inventory.v1","nodes":result,"lanes":list(rows),
            "physical_inventory_complete":False,"admission_granted":False}
