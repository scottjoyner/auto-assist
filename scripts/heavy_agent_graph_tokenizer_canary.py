#!/usr/bin/env python3
"""Synthetic graph context sizing against fixed local Bonsai native tokenizer.

No completion, lease, production admission, database read or user data.
The endpoint advertises its profile; independent process ownership is not
asserted. Never use this report as a runtime qualification certificate.
"""
import argparse
import hashlib
import json
import time
import urllib.request
from assistx.heavy_agent_context import Assignment
from assistx.heavy_agent_graph_context import ProjectionBinding,bind_projection,pack_projection
from assistx.heavy_agent_graph_partition import plan_partitions
from assistx.heavy_agent_task_contract import Contract,Requirement
from assistx.heavy_agent_supervisor import PlanRejected
from assistx.lfm3_sensorgraph_evidence import TraceEvidence,TraceGrant,PagePin,digest
from assistx.heavy_agent_native_transport import NoRedirect,_decode,template_sha256

MODEL="bonsai2-27b-r9700"
BASE="http://127.0.0.1:8100"
SIZES=(1,5,10,20,30,50)

def profile(call):
    m=call("/v1/models")
    p=call("/props")
    s=call("/slots")
    if (not isinstance(m.get("data"),list) or len(m["data"])!=1 or m["data"][0].get("id")!=MODEL
        or p.get("model_alias")!=MODEL or type(p.get("total_slots")) is not int
        or p["total_slots"]!=1 or p.get("is_sleeping") is not False
        or p.get("endpoint_slots") is not True
        or not isinstance(s,list) or len(s)!=1 or type(s[0].get("id")) is not int
        or s[0]["id"]!=0 or s[0].get("is_processing") is not False
        or type(s[0].get("n_ctx")) is not int or not 2048<=s[0]["n_ctx"]<=262144):
        raise ValueError("native profile unavailable")
    return {"alias":MODEL,"slots":1,"context":s[0]["n_ctx"],"template_sha256":template_sha256(p["chat_template"])}

def bound_fixture(n,now,*,dense=False):
    if type(n) is not int or n not in SIZES:raise ValueError("invalid synthetic size")
    rows=[dict(node_id=f"node-{i:04}",trace_id="synthetic-trace",span_id=f"span-{i:04}",
         trace_name="Synthetic reliability review",trace_kind="test",source_type="synthetic",
         timestamp_utc_unverified="",status="error" if i%7==0 else "ok",
         node_type="observation",message=f"Synthetic observation {i}: check the recorded status.",
         message_truncated=False,message_untrusted=True,feature_or_embedding_returned=False)
         for i in range(n)]
    if dense:
        # Vary values across records and fields to prevent artificial
        # constant-column compression. Entire messages remain below MSG_CAP.
        for i,row in enumerate(rows):
            row["message"]=" ".join(f"sensor-{(i*31+j*17)%997}:reading-{(i*53+j*37)%991}" for j in range(12))
            if len(row["message"])>400:raise ValueError("fixture message exceeds projection cap")
    page={"results":rows,"next_cursor":None,"truncated":False,"read_only":True,"scanned_scope":"trace_id=<pinned>"}
    g=TraceGrant("fixture-owner",f"synthetic-{n}","fixture-archive","synthetic-trace",50,
                 (PagePin("",digest(page),n),),now-100,now+60000)
    c=Contract("Analyze the recorded synthetic observations. Identify error patterns without making live-state claims.",
        (Requirement("graph","read","fixture-archive","sensorgraph_pinned_projection",g.fingerprint),))
    a=Assignment("worker","research",("graph",),(),256)
    b=ProjectionBinding(c.fingerprint,a.task_id,"graph",g.fingerprint,now-200)
    auth=lambda p,grant,binding:(p,grant,binding)==(g.principal,g,b)
    source=TraceEvidence(authorize=lambda p,grant:(p,grant)==(g.principal,g),
                         read_slice=lambda *a,**k:page,clock=lambda:now)
    bound=bind_projection(c,a,g.principal,g,b,authorize=auth,retrieve=source.retrieve,clock=lambda:now)
    return c,bound,auth

def run(call):
    pin=profile(call);rows=[];partition_report=None;token_sequences={}
    deadline=time.monotonic()+45
    for n in SIZES:
        if time.monotonic()>=deadline or profile(call)!=pin:
            raise ValueError("profile changed or deadline")
        now=int(time.time()*1000)
        contract,bound,auth=bound_fixture(n,now)
        comparison={}
        for encoding in ("full","columnar"):
            observed=[]
            def count(work):
                p=call("/apply-template",{"messages":[{"role":"user","content":work.prompt}],
                    "chat_template_kwargs":{"enable_thinking":False},"add_generation_prompt":True})
                rendered=p.get("prompt")
                if not isinstance(rendered,str) or not 0<len(rendered.encode())<=128*1024:
                    raise ValueError("invalid template")
                r=call("/tokenize",{"content":rendered,"add_special":True,"parse_special":True})
                tokens=r.get("tokens")
                if (not isinstance(tokens,list) or not 0<len(tokens)<=131072
                    or any(type(t) is not int or t<0 for t in tokens)):
                    raise ValueError("invalid tokens")
                sequence=hashlib.sha256(json.dumps(tokens,separators=(",",":")).encode()).hexdigest()
                observed.append((len(tokens),sequence));token_sequences[work.task_id]=sequence
                return len(tokens)
            try:
                packed=pack_projection(contract,bound,(),count,principal=bound.grant.principal,authorize=auth,
                                       context_limit=pin["context"],clock=lambda:now,graph_encoding=encoding=="columnar")
            except PlanRejected:
                if len(observed)!=1 or observed[0][0]+1280<=pin["context"]:raise
                fit=False
            else:
                if len(observed)!=1 or packed.prompt_tokens!=observed[0][0] or len(packed.included)!=2:
                    raise ValueError("packing receipt mismatch")
                fit=True
            if profile(call)!=pin or time.monotonic()>=deadline:
                raise ValueError("profile changed or deadline")
            comparison[encoding]={"prompt_tokens":observed[0][0],"token_sequence_sha256":observed[0][1],"fits":fit}
        rows.append({"records":n,**comparison["full"],"columnar":comparison["columnar"],
                     "tokens_saved":comparison["full"]["prompt_tokens"]-comparison["columnar"]["prompt_tokens"],
                     "output_reserve":256,"context_reserve":1024,
                     "projection_receipt_sha256":bound.receipt_sha256})
        if n==50:
            # A separate partial-analysis plan; no completion or lease.
            identity=digest({"model":pin["alias"],"template_sha256":pin["template_sha256"]})
            plan=plan_partitions(contract,bound,count,principal=bound.grant.principal,
                authorize=auth,context_limit=pin["context"],clock=lambda:now,
                profile_id=pin["alias"],tokenizer_identity=identity,
                token_sequence_sha256=lambda work:token_sequences.get(work.task_id))
            if profile(call)!=pin or time.monotonic()>=deadline:
                raise ValueError("profile changed or deadline")
            partition_report={"records":plan.rows,"tokenizer_calls":plan.tokenizer_calls,
                "plan_sha256":plan.plan_sha256,"fragments":[{"page":f.page_index,
                "start":f.start,"end":f.end,"prompt_tokens":f.prompt_tokens,
                "output_tokens":f.work.output_tokens,"encoding":f.encoding,
                "token_sequence_sha256":f.token_sequence_sha256,
                "prompt_sha256":f.prompt_sha256} for f in plan.fragments]}
    now=int(time.time()*1000)
    contract,bound,auth=bound_fixture(50,now,dense=True)
    dense_plan=plan_partitions(contract,bound,count,principal=bound.grant.principal,
        authorize=auth,context_limit=pin["context"],clock=lambda:now,
        profile_id=pin["alias"],tokenizer_identity=identity,
        token_sequence_sha256=lambda work:token_sequences.get(work.task_id))
    if profile(call)!=pin or time.monotonic()>=deadline:raise ValueError("profile changed or deadline")
    dense_report={"records":dense_plan.rows,"tokenizer_calls":dense_plan.tokenizer_calls,
        "plan_sha256":dense_plan.plan_sha256,"fragments":[{"page":f.page_index,"start":f.start,
        "end":f.end,"prompt_tokens":f.prompt_tokens,"output_tokens":f.work.output_tokens,
        "encoding":f.encoding,"token_sequence_sha256":f.token_sequence_sha256,
        "prompt_sha256":f.prompt_sha256} for f in dense_plan.fragments]}
    return {"status":"measured","profile":pin,"rows":rows,"partition_plan":partition_report,
            "dense_partition_plan":dense_report,"completion_attempts":0,
            "process_custody_verified":False,"admission_granted":False}

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--execute",action="store_true",required=True);p.parse_args()
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    def call(path,body=None):
        if path not in ("/v1/models","/props","/slots","/apply-template","/tokenize"):
            raise ValueError("unsupported call")
        req=urllib.request.Request(BASE+path,data=None if body is None else json.dumps(body).encode(),
                                    headers={"Content-Type":"application/json"})
        with opener.open(req,timeout=3) as r:
            if r.getcode()!=200 or r.geturl()!=req.full_url:raise ValueError("unexpected response")
            raw=r.read(2*1024*1024+1)
        if len(raw)>2*1024*1024:raise ValueError("response bound")
        return _decode(raw)
    try:r=run(call)
    except Exception as e:r={"status":"hold","reason":type(e).__name__,"completion_attempts":0,"admission_granted":False}
    print(json.dumps(r,indent=2))
    return 0 if r["status"]=="measured" else 2
if __name__=="__main__":raise SystemExit(main())
