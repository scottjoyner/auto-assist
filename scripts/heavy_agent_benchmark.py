#!/usr/bin/env python3
"""Operator-invoked loopback-only synthetic probe; never starts/stops a server."""
import argparse
import json
import urllib.request
from assistx.heavy_agent_benchmark import run, run_native_extraction
from assistx.heavy_agent_native_transport import NoRedirect, _decode, MAX_RESPONSE

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--port",type=int,required=True,choices=range(8100,8110))
    p.add_argument("--model",required=True)
    p.add_argument("--records",type=int,default=60)
    p.add_argument("--min-prompt-tokens",type=int,default=500)
    p.add_argument("--jobs",type=int,default=3)
    p.add_argument("--concurrency",type=int,default=1)
    p.add_argument("--timeout",type=int,default=30,choices=range(5,121))
    p.add_argument("--native",action="store_true",help="Explicit-slot synthetic extraction probe; requires owner quiet window")
    p.add_argument("--execute",action="store_true",required=True)
    a=p.parse_args()
    base=f"http://127.0.0.1:{a.port}"
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    def call(path,body=None):
        req=urllib.request.Request(base+path,data=None if body is None else json.dumps(body).encode(),
                                    headers={"Content-Type":"application/json"})
        with opener.open(req,timeout=a.timeout) as r:
            if r.getcode()!=200 or r.geturl()!=req.full_url:raise RuntimeError("unexpected response")
            raw=r.read(MAX_RESPONSE+1)
        if len(raw)>MAX_RESPONSE:raise RuntimeError("response too large")
        return _decode(raw)
    if a.native:
        report=run_native_extraction(call,model=a.model,records=a.records,jobs=a.jobs,
            concurrency=a.concurrency,min_prompt_tokens=a.min_prompt_tokens)
        print(json.dumps(report,indent=2))
        return 0 if report["passes"]==a.jobs and report["terminal_idle_same_profile"] else 2
    def inspect():
        models=call("/v1/models")["data"]
        if len(models)!=1 or models[0]["id"]!=a.model: raise RuntimeError("model identity mismatch")
        slots=call("/slots")
        if len(slots)<a.concurrency or any(s.get("is_processing") is not False for s in slots):
            raise RuntimeError("slots busy or unavailable")
        return min(s["n_ctx"] for s in slots),len(slots)
    ctx,slots=inspect()
    def complete(prompt,budget):
        return call("/v1/chat/completions",{"model":a.model,"messages":[{"role":"user","content":prompt}],
            "temperature":0,"max_tokens":budget,"stream":False,
            "chat_template_kwargs":{"enable_thinking":False},
            "response_format":{"type":"json_schema","json_schema":{"name":"evidence","strict":True,
                "schema":{"type":"object","properties":{"total":{"type":"integer"},"record_ids":{"type":"array","items":{"type":"integer"}}},
                "required":["total","record_ids"],"additionalProperties":False}}}})
    report=run(complete,model=a.model,records=a.records,jobs=a.jobs,concurrency=a.concurrency,
               context_limit=ctx,min_prompt_tokens=a.min_prompt_tokens)
    report["reported_slots"]=slots
    try: report["terminal_idle_same_profile"]=inspect()==(ctx,slots)
    except Exception: report["terminal_idle_same_profile"]=False
    print(json.dumps(report,indent=2))
    return 0 if report["passes"]==a.jobs and report["terminal_idle_same_profile"] else 2
if __name__=="__main__": raise SystemExit(main())
