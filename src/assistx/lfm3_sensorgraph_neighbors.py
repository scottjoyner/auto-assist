"""Owner-pinned, bounded SensorGraph adjacency retrieval.

The reviewed sg_neighbors projection uses independently opened read-only
connections. Even a complete matching projection is not a fresh snapshot,
a proof of endpoint existence, or a causal graph. No automatic expansion
from model-proposed nodes, arbitrary queries, or graph writes.
"""
from dataclasses import asdict,dataclass
import hashlib
import json
import math
import time
from .lfm3_exact_tools import ExactToolHold
from .lfm3_sensorgraph_evidence import PagePin,canonical,digest,_ID,_MAX_PAGE_BYTES

@dataclass(frozen=True)
class NeighborGrant:
    principal:str
    request_id:str
    source_id:str
    node_id:str
    direction:str
    relationship:str
    page_size:int
    pages:tuple[PagePin,...]
    issued_at_ms:int
    expires_at_ms:int

    def __post_init__(self):
        if (any(not isinstance(v,str) or not _ID.fullmatch(v)
                for v in (self.principal,self.request_id,self.source_id,self.node_id))
            or self.direction not in ("in","out","both")
            or not isinstance(self.relationship,str)
            or len(self.relationship)>80
            or self.relationship and not _ID.fullmatch(self.relationship)
            or type(self.page_size) is not int or not 1<=self.page_size<=50
            or not isinstance(self.pages,tuple) or not 1<=len(self.pages)<=32
            or any(not isinstance(p,PagePin) or p.rows>self.page_size for p in self.pages)
            or self.pages[0].cursor!="" or any(not p.cursor for p in self.pages[1:])
            or len({p.cursor for p in self.pages})!=len(self.pages)
            or any(p.rows!=self.page_size for p in self.pages[:-1])
            or len(self.pages)>1 and self.pages[-1].rows==0
            or type(self.issued_at_ms) is not int or type(self.expires_at_ms) is not int
            or not 0<self.issued_at_ms<self.expires_at_ms<=self.issued_at_ms+300000):
            raise ExactToolHold("invalid adjacency grant")

    @property
    def fingerprint(self):return digest(asdict(self))

def verify_edge_page(page,grant,index,previous):
    pin=grant.pages[index]
    if (not isinstance(page,dict)
        or set(page)!={"target_node_id","direction","results","next_cursor","truncated","read_only","relation"}
        or page["target_node_id"]!=grant.node_id or page["direction"]!=grant.direction
        or page["read_only"] is not True or page["relation"]!="indexed_edge_adjacency_not_causal"
        or type(page["truncated"]) is not bool or not isinstance(page["results"],list)
        or len(page["results"])!=pin.rows or previous!=pin.cursor):
        raise ExactToolHold("adjacency page envelope mismatch")
    more=index+1<len(grant.pages)
    if (page["truncated"] is not more
        or (more and page["next_cursor"]!=grant.pages[index+1].cursor)
        or (not more and page["next_cursor"] is not None)):
        raise ExactToolHold("adjacency continuation mismatch")
    neighbors=set()
    for row in page["results"]:
        if (not isinstance(row,dict)
            or set(row)!={"edge_id","from_node","to_node","relationship","weight","evidence_ref"}
            or any(not isinstance(row[k],str) or not _ID.fullmatch(row[k])
                   for k in ("edge_id","from_node","to_node"))
            or row["edge_id"]<=previous
            or not isinstance(row["relationship"],str) or len(row["relationship"])>80
            or (grant.relationship and row["relationship"]!=grant.relationship)
            or not isinstance(row["evidence_ref"],str) or len(row["evidence_ref"])>200
            or (row["weight"] is not None and
                (type(row["weight"]) not in (int,float) or
                 (type(row["weight"]) is float and not math.isfinite(row["weight"]))
                 or abs(row["weight"])>10**18))):
            raise ExactToolHold("adjacency edge identity or projection mismatch")
        outgoing=row["from_node"]==grant.node_id
        incoming=row["to_node"]==grant.node_id
        if not ((outgoing and grant.direction in ("out","both"))
                or (incoming and grant.direction in ("in","both"))):
            raise ExactToolHold("edge is outside authorized adjacency")
        if outgoing:neighbors.add(row["to_node"])
        if incoming:neighbors.add(row["from_node"])
        previous=row["edge_id"]
    if more and (not page["results"] or page["next_cursor"]!=previous):
        raise ExactToolHold("adjacency cursor does not match projected edge")
    raw=canonical(page)
    if len(raw)>_MAX_PAGE_BYTES or hashlib.sha256(raw).hexdigest()!=pin.sha256:
        raise ExactToolHold("adjacency page fingerprint mismatch")
    return previous,raw,neighbors

class NeighborEvidence:
    def __init__(self,*,authorize,read_neighbors,clock=None):
        self.authorize=authorize
        self.read_neighbors=read_neighbors
        self.clock=clock if clock is not None else lambda:int(time.time()*1000)

    def retrieve(self,principal,grant):
        if not isinstance(grant,NeighborGrant) or principal!=grant.principal:
            raise ExactToolHold("adjacency grant unavailable")
        deadline=time.monotonic()+30
        def current():
            now=self.clock()
            if (type(now) is not int or not grant.issued_at_ms<=now<grant.expires_at_ms
                or time.monotonic()>=deadline or self.authorize(principal,grant) is not True):
                raise ExactToolHold("adjacency authorization unavailable")
        previous="";partitions=[];neighbors=set();total_bytes=0;edges=0
        try:
            current()
            for index,pin in enumerate(grant.pages):
                current()
                page=self.read_neighbors(grant.source_id,node_id=grant.node_id,
                    direction=grant.direction,relationship=grant.relationship,
                    limit=grant.page_size,cursor=pin.cursor)
                current()
                previous,raw,adjacent=verify_edge_page(page,grant,index,previous)
                total_bytes+=len(raw)
                if total_bytes>2*1024*1024:raise ExactToolHold("adjacency projection exceeds bound")
                neighbors.update(adjacent);edges+=pin.rows
                partitions.append({"index":index,"page_sha256":pin.sha256,"rows":pin.rows,
                                   "projection":json.loads(raw)})
            current()
            receipt=digest({"grant_sha256":grant.fingerprint,"pages":[p.sha256 for p in grant.pages]})
            return {"schema":"lfm3-sensorgraph-adjacency.v1",
                    "status":"verified_against_pinned_projection",
                    "request_id":grant.request_id,"grant_sha256":grant.fingerprint,
                    "receipt_sha256":receipt,"edges":edges,"neighbor_ids":sorted(neighbors),
                    "partitions":partitions,"endpoint_existence_verified":False,
                    "causal_relationships_verified":False,"live_graph_completeness_verified":False,
                    "freshness_verified":False,"model_calls":0,"admission_granted":False}
        except ExactToolHold:raise
        except Exception as e:raise ExactToolHold("adjacency retrieval unavailable") from e

@dataclass(frozen=True)
class TraversalGrant:
    """Explicitly authorized expansion list; discovery never grants access."""
    principal:str
    request_id:str
    source_id:str
    root_node_id:str
    max_hops:int
    expansions:tuple[NeighborGrant,...]

    def __post_init__(self):
        if (any(not isinstance(v,str) or not _ID.fullmatch(v)
                for v in (self.principal,self.request_id,self.source_id,self.root_node_id))
            or type(self.max_hops) is not int or not 1<=self.max_hops<=3
            or not isinstance(self.expansions,tuple) or not 1<=len(self.expansions)<=8
            or any(not isinstance(g,NeighborGrant) for g in self.expansions)
            or self.expansions[0].node_id!=self.root_node_id
            or any((g.principal,g.source_id)!=(self.principal,self.source_id) for g in self.expansions)
            or len({g.node_id for g in self.expansions})!=len(self.expansions)
            or len({g.request_id for g in self.expansions})!=len(self.expansions)
            or sum(len(g.pages) for g in self.expansions)>64):
            raise ExactToolHold("invalid graph traversal grant")

    @property
    def fingerprint(self):return digest(asdict(self))

class BoundedTraversal:
    def __init__(self,*,authorize,read_neighbors,clock=None):
        self.authorize=authorize
        self.read_neighbors=read_neighbors
        self.clock=clock if clock is not None else lambda:int(time.time()*1000)

    def retrieve(self,principal,grant):
        if not isinstance(grant,TraversalGrant) or principal!=grant.principal:
            raise ExactToolHold("graph traversal grant unavailable")
        deadline=time.monotonic()+45
        def current(subgrant=None):
            now=self.clock()
            if (type(now) is not int or time.monotonic()>=deadline
                or any(not g.issued_at_ms<=now<g.expires_at_ms for g in grant.expansions)
                or self.authorize(principal,grant) is not True
                or (subgrant is not None and self.authorize(principal,subgrant) is not True)):
                raise ExactToolHold("graph traversal authorization unavailable")
        def authorized(p,g):
            if p!=principal:return False
            current(g)
            return True
        def read(source,**kw):
            if time.monotonic()>=deadline:raise ExactToolHold("traversal deadline exceeded")
            return self.read_neighbors(source,**kw)
        # Expand only the pinned nodes in nondecreasing depth order. A neighbor
        # discovered in a projection does not authorize reading that node.
        depths={grant.root_node_id:0};expanded=set();edges={};receipts=[]
        last_depth=-1;total_bytes=0
        try:
            current()
            for sub in grant.expansions:
                current(sub)
                depth=depths.get(sub.node_id)
                if depth is None or depth>=grant.max_hops or depth<last_depth:
                    raise ExactToolHold("unreachable or out-of-order expansion")
                r=NeighborEvidence(authorize=authorized,read_neighbors=read,clock=self.clock).retrieve(principal,sub)
                last_depth=depth;expanded.add(sub.node_id)
                for p in r["partitions"]:
                    total_bytes+=len(canonical(p["projection"]))
                    if total_bytes>4*1024*1024:raise ExactToolHold("traversal evidence exceeds bound")
                    for e in p["projection"]["results"]:
                        eid=e["edge_id"]
                        if eid in edges and edges[eid]!=e:raise ExactToolHold("cross-partition edge conflict")
                        edges[eid]=e
                for neighbor in r["neighbor_ids"]:
                    depths[neighbor]=min(depths.get(neighbor,depth+1),depth+1)
                receipts.append({"node_id":sub.node_id,"depth":depth,
                    "grant_sha256":sub.fingerprint,"receipt_sha256":r["receipt_sha256"],
                    "edges":r["edges"]})
            current()
            ordered=sorted(edges.values(),key=lambda e:e["edge_id"])
            receipt=digest({"grant_sha256":grant.fingerprint,"expansions":receipts,"edges":ordered})
            return {"schema":"lfm3-sensorgraph-traversal.v1",
                "status":"verified_against_pinned_projections","request_id":grant.request_id,
                "grant_sha256":grant.fingerprint,"receipt_sha256":receipt,
                "expansions":receipts,"edges":ordered,
                "discovered_nodes":[{"node_id":n,"depth":d,"expanded":n in expanded}
                                    for n,d in sorted(depths.items())],
                "endpoint_existence_verified":False,"causal_relationships_verified":False,
                "live_graph_completeness_verified":False,"freshness_verified":False,
                "model_calls":0,"admission_granted":False}
        except ExactToolHold:raise
        except Exception as e:raise ExactToolHold("bounded traversal unavailable") from e
