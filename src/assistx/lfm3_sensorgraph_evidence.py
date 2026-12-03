"""Bounded SensorGraph trace projection retrieval.

The reviewed MCP sg_read_slice uses independent read-only connections and
redacted/truncated projections. Its watermark is NOT a snapshot or clock.
A trusted owner must supply an independently established page manifest.
Matching all pages proves only that projected content matches that manifest,
not that the live graph is complete, unchanged or causally authoritative.
"""
from dataclasses import dataclass,asdict
import hashlib
import json
import re
import time

from .lfm3_exact_tools import ExactToolHold

_FIELDS={"node_id","trace_id","span_id","trace_name","trace_kind","source_type",
         "timestamp_utc_unverified","status","node_type","message","message_truncated",
         "message_untrusted","feature_or_embedding_returned"}
_BOUNDS={"node_id":200,"trace_id":200,"span_id":200,"trace_name":120,
         "trace_kind":80,"source_type":80,"timestamp_utc_unverified":40,
         "status":80,"node_type":80,"message":400}
_SHA=re.compile(r"[0-9a-f]{64}")
_ID=re.compile(r"[A-Za-z0-9_.:@/-]{1,200}")
_MAX_PAGE_BYTES=256*1024

def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False,
                      allow_nan=False).encode("utf-8")

def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()

@dataclass(frozen=True)
class PagePin:
    cursor:str
    sha256:str
    rows:int

    def __post_init__(self):
        if (not isinstance(self.cursor,str) or self.cursor and not _ID.fullmatch(self.cursor)
            or not isinstance(self.sha256,str) or not _SHA.fullmatch(self.sha256)
            or type(self.rows) is not int or not 0<=self.rows<=50):
            raise ExactToolHold("invalid graph page pin")

@dataclass(frozen=True)
class TraceGrant:
    principal:str
    request_id:str
    source_id:str
    trace_id:str
    page_size:int
    pages:tuple[PagePin,...]
    issued_at_ms:int
    expires_at_ms:int

    def __post_init__(self):
        if (any(not isinstance(v,str) or not _ID.fullmatch(v)
                for v in (self.principal,self.request_id,self.source_id,self.trace_id))
            or type(self.page_size) is not int or not 1<=self.page_size<=50
            or not isinstance(self.pages,tuple) or not 1<=len(self.pages)<=32
            or any(not isinstance(p,PagePin) or p.rows>self.page_size for p in self.pages)
            or self.pages[0].cursor!="" or any(not p.cursor for p in self.pages[1:])
            or len({p.cursor for p in self.pages})!=len(self.pages)
            or any(p.rows!=self.page_size for p in self.pages[:-1])
            or len(self.pages)>1 and self.pages[-1].rows==0
            or type(self.issued_at_ms) is not int or type(self.expires_at_ms) is not int
            or not 0<self.issued_at_ms<self.expires_at_ms<=self.issued_at_ms+300000):
            raise ExactToolHold("invalid graph trace grant")

    @property
    def fingerprint(self):return digest(asdict(self))

def verify_page(page,grant,index,previous):
    pin=grant.pages[index]
    if (not isinstance(page,dict) or set(page)!={"results","next_cursor","truncated","read_only","scanned_scope"}
        or page["read_only"] is not True or page["scanned_scope"]!="trace_id=<pinned>"
        or type(page["truncated"]) is not bool or not isinstance(page["results"],list)
        or len(page["results"])!=pin.rows):
        raise ExactToolHold("graph page envelope mismatch")
    more=index+1<len(grant.pages)
    if page["truncated"] is not more or (more and page["next_cursor"]!=grant.pages[index+1].cursor) or (not more and page["next_cursor"] is not None):
        raise ExactToolHold("graph page continuation mismatch")
    rows=page["results"]
    for row in rows:
        if (not isinstance(row,dict) or set(row)!=_FIELDS
            or any(not isinstance(row[k],str) or len(row[k])>bound for k,bound in _BOUNDS.items())
            or not _ID.fullmatch(row["node_id"]) or row["node_id"]<=previous
            or row["trace_id"]!=grant.trace_id or "[REDACTED]" in row["node_id"]
            or row["message_untrusted"] is not True or row["feature_or_embedding_returned"] is not False
            or type(row["message_truncated"]) is not bool):
            raise ExactToolHold("graph row identity or projection mismatch")
        previous=row["node_id"]
    if more and (not rows or page["next_cursor"]!=previous):
        raise ExactToolHold("graph cursor does not match projected identity")
    raw=canonical(page)
    if len(raw)>_MAX_PAGE_BYTES or hashlib.sha256(raw).hexdigest()!=pin.sha256:
        raise ExactToolHold("graph page fingerprint mismatch")
    return previous,raw

class TraceEvidence:
    def __init__(self,*,authorize,read_slice,clock=None):
        self.authorize=authorize
        self.read_slice=read_slice
        self.clock=clock or (lambda:int(time.time()*1000))

    def retrieve(self,principal,grant):
        if not isinstance(grant,TraceGrant) or principal!=grant.principal:
            raise ExactToolHold("graph grant unavailable")
        deadline=time.monotonic()+30
        def current():
            now=self.clock()
            if (type(now) is not int or not grant.issued_at_ms<=now<grant.expires_at_ms
                or time.monotonic()>=deadline or self.authorize(principal,grant) is not True):
                raise ExactToolHold("graph read authorization unavailable")
        previous="";partitions=[];total_bytes=0;rows=0;truncated=0
        try:
            current()
            for index,pin in enumerate(grant.pages):
                current()
                # Only the fixed reviewed tool and owner-pinned trace/cursor.
                page=self.read_slice(grant.source_id,key="trace_id",value=grant.trace_id,
                                     limit=grant.page_size,cursor=pin.cursor)
                current()
                previous,raw=verify_page(page,grant,index,previous)
                total_bytes+=len(raw)
                if total_bytes>2*1024*1024:raise ExactToolHold("graph projection exceeds bound")
                rows+=pin.rows
                truncated+=sum(r["message_truncated"] for r in page["results"])
                partitions.append({"index":index,"page_sha256":pin.sha256,"rows":pin.rows,
                                   "projection":json.loads(raw)})
            current()
            receipt=digest({"grant_sha256":grant.fingerprint,
                            "pages":[p.sha256 for p in grant.pages]})
            return {"schema":"lfm3-sensorgraph-projection.v1","status":"verified_against_pinned_projection",
                    "request_id":grant.request_id,"grant_sha256":grant.fingerprint,
                    "receipt_sha256":receipt,"rows":rows,"partitions":partitions,
                    "truncated_messages":truncated,"raw_message_completeness_verified":False,
                    "live_graph_completeness_verified":False,"freshness_verified":False,
                    "model_calls":0,"admission_granted":False}
        except ExactToolHold:raise
        except Exception as e:raise ExactToolHold("graph evidence retrieval unavailable") from e
