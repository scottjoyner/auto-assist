"""Lossless, model-readable columnar projection encoding.

Only the reviewed graph-context page schema is eligible. Constant columns
are stored once, remaining columns use explicit positional arrays.
No record, field, identifier, message, or provenance value is omitted.
"""
import json
from .lfm3_sensorgraph_evidence import canonical
from .heavy_agent_supervisor import PlanRejected

def encode_page(content):
    try:
        page=json.loads(content)
        if canonical(page).decode()!=content or page.get("schema")!="graph-context-page.v1":
            raise PlanRejected("unsupported compact graph page")
        projection=page["projection"]
        rows=projection["results"]
        if not isinstance(rows,list) or len(rows)>50 or len(rows)!=page["rows"]:
            raise PlanRejected("invalid graph rows")
        if rows:
            keys=sorted(rows[0])
            if not keys or any(not isinstance(r,dict) or sorted(r)!=keys for r in rows):
                raise PlanRejected("inconsistent graph columns")
            constants={k:rows[0][k] for k in keys
                       if all(canonical(r[k])==canonical(rows[0][k]) for r in rows)}
            columns=[k for k in keys if k not in constants]
            matrix=[[r[k] for k in columns] for r in rows]
        else:constants={};columns=[];matrix=[]
        encoded={"encoding":"graph-columnar.v1",
            "page":{**page,"projection":{k:v for k,v in projection.items() if k!="results"}},
            "constant_fields":constants,"columns":columns,"rows":matrix}
        if decode_page(encoded)!=content:raise PlanRejected("graph codec roundtrip mismatch")
        return encoded
    except PlanRejected:raise
    except Exception as exc:raise PlanRejected("graph encoding unavailable") from exc

def decode_page(encoded):
    try:
        if set(encoded)!={"encoding","page","constant_fields","columns","rows"} or encoded["encoding"]!="graph-columnar.v1":
            raise ValueError()
        page=encoded["page"];constant=encoded["constant_fields"];columns=encoded["columns"];matrix=encoded["rows"]
        if (not isinstance(page,dict) or page.get("schema")!="graph-context-page.v1"
            or not isinstance(page.get("projection"),dict) or "results" in page["projection"]
            or not isinstance(constant,dict) or not isinstance(columns,list)
            or any(not isinstance(k,str) for k in columns)
            or len(set(columns))!=len(columns) or set(columns)&set(constant)
            or not isinstance(matrix,list) or len(matrix)>50 or len(matrix)!=page["rows"]
            or any(not isinstance(r,list) or len(r)!=len(columns) for r in matrix)):
            raise ValueError()
        rows=[{**constant,**dict(zip(columns,r))} for r in matrix]
        return canonical({**page,"projection":{**page["projection"],"results":rows}}).decode()
    except Exception as exc:raise PlanRejected("invalid columnar graph page") from exc

def render_evidence(e):
    """Preserve Evidence metadata and content SHA, replace only wire content."""
    from dataclasses import asdict
    record=asdict(e)
    if e.evidence_kind!="recorded_graph_projection":return record
    obj=json.loads(e.content)
    if obj.get("schema")=="graph-context-page.v1":
        record["content"]=encode_page(e.content)
        record["content_encoding"]="graph-columnar.v1"
    elif obj.get("schema")=="graph-context-manifest.v1":
        if canonical(obj).decode()!=e.content:raise PlanRejected("noncanonical graph manifest")
        record["content"]=obj
        record["content_encoding"]="canonical-json.v1"
    return record
