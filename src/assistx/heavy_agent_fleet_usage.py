"""Read-only aggregation of trusted complete ledger snapshots.

An owner inventory pins every expected ledger, contract and profile-to-node
mapping. Neither exported claims nor a model alias grant authority. Missing
or stale sources yield partial coverage, never a fabricated fleet total.
Windowed activity uses separate reservation, settlement and credit timestamps;
outstanding reservations are an as-of stock, not observed token consumption.
"""
from dataclasses import dataclass
import re
import time

class UsageHold(ValueError):
    pass

_HEX32=re.compile(r"[0-9a-f]{32}")
_SHA=re.compile(r"[0-9a-f]{64}")
_ID=re.compile(r"[A-Za-z0-9_.:-]{1,128}")

@dataclass(frozen=True)
class Source:
    ledger_id: str
    contract_sha256: str
    profile_nodes: tuple[tuple[str,str],...]

    def __post_init__(self):
        if (not isinstance(self.ledger_id,str) or not _HEX32.fullmatch(self.ledger_id)
            or not isinstance(self.contract_sha256,str) or not _SHA.fullmatch(self.contract_sha256)
            or not isinstance(self.profile_nodes,tuple) or not 1<=len(self.profile_nodes)<=256
            or any(not isinstance(pair,tuple) or len(pair)!=2
                or not isinstance(pair[0],str) or not _SHA.fullmatch(pair[0])
                or not isinstance(pair[1],str) or not _ID.fullmatch(pair[1]) for pair in self.profile_nodes)
            or len(dict(self.profile_nodes))!=len(self.profile_nodes)):
            raise UsageHold("invalid owner inventory")

def aggregate(sources,exports,*,start_ms,end_ms,now_ms=None,max_age_ms=300000):
    now=int(time.time()*1000) if now_ms is None else now_ms
    if (any(type(v) is not int for v in (start_ms,end_ms,now,max_age_ms))
        or not 0<=start_ms<end_ms<=now or end_ms-start_ms>31*86400000
        or not 1<=max_age_ms<=3600000):
        raise UsageHold("invalid reporting window")
    sources=tuple(sources)
    if not 1<=len(sources)<=1024 or any(not isinstance(s,Source) for s in sources):
        raise UsageHold("invalid inventory")
    inventory={s.ledger_id:s for s in sources}
    if len(inventory)!=len(sources):raise UsageHold("duplicate inventory ledger")
    seen=set();receipts=set();reservations=set();nodes={};stale=[]
    total_records=0
    def blank():
        return {"reservations_in_window":0,"settled_calls":0,"prompt_tokens":0,
                "completion_tokens":0,"reasoning_tokens":0,"final_tokens":0,
                "verified_delivery_calls":0,"verified_final_tokens":0,
                "outstanding_reserved_tokens_as_of_snapshot":0}
    for s in sources:
        for _,node in s.profile_nodes:nodes.setdefault(node,blank())
    for export in exports:
        try:
            lid=export["ledger_id"]
            if lid not in inventory or lid in seen:raise UsageHold("unknown or duplicate export ledger")
            seen.add(lid);source=inventory[lid];mapping=dict(source.profile_nodes)
            observed=export["observed_at_ms"]
            if (export["schema"]!="heavy-usage-export.v1" or export["contract_sha256"]!=source.contract_sha256
                or export["admission_granted"] is not False or type(observed) is not int
                or not 0<=observed<=now or not isinstance(export["records"],list)
                or len(export["records"])>100000):
                raise UsageHold("invalid export envelope")
            total_records+=len(export["records"])
            if total_records>1000000:raise UsageHold("aggregate record limit")
            fresh=end_ms<=observed and now-observed<=max_age_ms
            if not fresh:stale.append(lid)
            for row in export["records"]:
                rid=row["reservation_id"];profile=row["profile_sha256"]
                if not isinstance(rid,str) or not _HEX32.fullmatch(rid) or rid in reservations or profile not in mapping:
                    raise UsageHold("unknown profile or duplicate reservation")
                reservations.add(rid)
                state=row["state"];p,o,charge=row["prompt"],row["output_cap"],row["charged"]
                reserved=row["reserved_at_ms"];settled=row["settled_at_ms"];credited=row["credited_at_ms"]
                comp,reason,receipt=row["completion"],row["reasoning"],row["receipt_sha256"]
                delivery=row["delivery_sha256"];elapsed=row["elapsed_ms"]
                if (state not in ("reserved","uncertain","settled")
                    or any(type(v) is not int for v in (p,o,charge,reserved))
                    or not 1<=p<=10**7 or not 1<=o<=32768 or not 0<=reserved<=observed):
                    raise UsageHold("invalid reservation")
                if state=="settled":
                    if (type(comp) is not int or type(reason) is not int or not 0<=reason<comp<=o
                        or charge!=p+comp or type(settled) is not int or not reserved<=settled<=observed
                        or not isinstance(receipt,str) or not _SHA.fullmatch(receipt) or receipt in receipts
                        or (elapsed is not None and (type(elapsed) is not int or not 0<=elapsed<=86400000))
                        or ((delivery is None)!=(credited is None))
                        or (credited is not None and (type(credited) is not int or not settled<=credited<=observed
                            or not isinstance(delivery,str) or not _SHA.fullmatch(delivery)))):
                        raise UsageHold("invalid or duplicate settlement")
                    receipts.add(receipt)
                elif charge!=p+o or any(v is not None for v in (comp,reason,receipt,settled,credited,delivery,elapsed)):
                    raise UsageHold("invalid unresolved reservation")
                if not fresh:continue
                n=nodes[mapping[profile]]
                if start_ms<=reserved<end_ms:n["reservations_in_window"]+=1
                if state!="settled":
                    n["outstanding_reserved_tokens_as_of_snapshot"]+=charge
                elif start_ms<=settled<end_ms:
                    n["settled_calls"]+=1;n["prompt_tokens"]+=p;n["completion_tokens"]+=comp
                    n["reasoning_tokens"]+=reason;n["final_tokens"]+=comp-reason
                if credited is not None and start_ms<=credited<end_ms:
                    n["verified_delivery_calls"]+=1;n["verified_final_tokens"]+=comp-reason
        except (KeyError,TypeError,AttributeError) as exc:
            raise UsageHold("malformed usage export") from exc
    missing=sorted(set(inventory)-seen)
    unavailable=set(missing)|set(stale)
    coverage={}
    for node in nodes:
        expected={s.ledger_id for s in sources if node in dict(s.profile_nodes).values()}
        coverage[node]={"expected_ledgers":len(expected),
                        "fresh_ledgers":len(expected-unavailable),
                        "complete":not bool(expected&unavailable)}
    complete=not missing and not stale
    return {"schema":"fleet-heavy-usage.v1","status":"complete_inventory" if complete else "partial",
            "start_ms":start_ms,"end_ms":end_ms,"missing_ledgers":missing,"stale_ledgers":sorted(stale),
            "expected_ledgers":len(inventory),"fresh_ledgers":len(seen)-len(stale),
            "nodes":nodes,"node_coverage":coverage,"observed_totals":{k:sum(n[k] for n in nodes.values()) for k in blank()},
            "fleet_totals_verified":False,"scope":"owner_inventory_only","admission_granted":False}
