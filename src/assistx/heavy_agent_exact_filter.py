"""Deterministic selection for explicitly typed, complete structured evidence.

Not a natural-language intent classifier. Only trusted callers may choose
the operation and establish the authoritative source digest. Results attest
the supplied source, not completeness of an external database.
"""
import hashlib
import json
import re
from dataclasses import dataclass

class FilterHold(ValueError):pass

@dataclass(frozen=True)
class ExactFilter:
    source_sha256:str
    expected_rows:int
    batch:str

    def __post_init__(self):
        if (not isinstance(self.source_sha256,str) or not re.fullmatch(r"[0-9a-f]{64}",self.source_sha256)
            or type(self.expected_rows) is not int or not 1<=self.expected_rows<=20000
            or not isinstance(self.batch,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}",self.batch)):
            raise FilterHold("invalid exact filter contract")

def select(source,contract):
    if (not isinstance(contract,ExactFilter) or not isinstance(source,bytes)
        or not 0<len(source)<=8*1024*1024
        or hashlib.sha256(source).hexdigest()!=contract.source_sha256):
        raise FilterHold("source identity mismatch")
    def unique(pairs):
        out={}
        for k,v in pairs:
            if k in out:raise FilterHold("duplicate field")
            out[k]=v
        return out
    try:
        rows=json.loads(source,object_pairs_hook=unique,
             parse_constant=lambda _:(_ for _ in ()).throw(FilterHold("nonfinite value")))
    except (ValueError,UnicodeError,RecursionError) as e:
        raise FilterHold("invalid structured source") from e
    if not isinstance(rows,list) or len(rows)!=contract.expected_rows:
        raise FilterHold("incomplete source coverage")
    seen=set();selected=[]
    for row in rows:
        if (not isinstance(row,dict) or set(row)!={"id","batch","units"}
            or type(row["id"]) is not int or not 0<=row["id"]<contract.expected_rows
            or row["id"] in seen or type(row["units"]) is not int
            or not 0<=row["units"]<=10**12
            or not isinstance(row["batch"],str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}",row["batch"])):
            raise FilterHold("invalid or duplicate row")
        seen.add(row["id"])
        if row["batch"]==contract.batch:
            selected.append({"id":row["id"],"units":row["units"]})
    selected.sort(key=lambda r:r["id"])
    return {"schema":"heavy-exact-filter.v1","source_sha256":contract.source_sha256,
        "source_rows":len(rows),"selection":{"records":selected},
        "total_units":sum(r["units"] for r in selected),
        "status":"verified_against_supplied_source","inference_calls":0,
        "admission_granted":False}
