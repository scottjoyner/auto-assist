"""Non-admitting LM Studio concurrency and isolated-reasoning witness.

Reported configuration is NOT measured per-slot context. Concurrent HTTP
requests are NOT proof of concurrent GPU decoding or physical slot custody.
Only synthetic tasks are sent; no hidden reasoning or raw model output is
retained. The caller supplies an operator-owned test window and transport.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import random
import time
from threading import Barrier

from .heavy_agent_benchmark import Task, grade_isolated_extraction

class CanaryHold(ValueError):
    pass

@dataclass(frozen=True)
class Config:
    model: str
    fingerprint: str
    context_reported: int
    parallel_configured: int
    mtp_enabled: bool
    kv_gpu_offload: bool
    flash_attention: bool

def config_snapshot(response,model):
    try:
        rows=[(m,i) for m in response["models"] for i in m.get("loaded_instances",[])]
        if len(rows)!=1:raise CanaryHold("expected one loaded instance")
        m,i=rows[0]
        if m["key"]!=model or i["id"]!=model or m["type"]!="llm":
            raise CanaryHold("loaded instance identity mismatch")
        c=i["config"]
        ctx,parallel=c["context_length"],c["parallel"]
        flags=[c[k] for k in ("speculative_draft_mtp","offload_kv_cache_to_gpu","flash_attention")]
        if (type(ctx) is not int or not 1024<=ctx<=2**22
            or type(parallel) is not int or not 1<=parallel<=64
            or any(type(v) is not bool for v in flags)
            or type(m["max_context_length"]) is not int or ctx>m["max_context_length"]):
            raise CanaryHold("invalid runtime configuration")
        # Entire config is bound; only safe scalar fields and digest are reported.
        raw=json.dumps({"key":m["key"],"instance":i["id"],"config":c,
                        "max_context_length":m["max_context_length"]},
                        sort_keys=True,separators=(",",":"),allow_nan=False)
        return Config(model,hashlib.sha256(raw.encode()).hexdigest(),ctx,parallel,*flags)
    except (KeyError,TypeError,AttributeError,ValueError) as exc:
        raise CanaryHold("configuration unavailable or invalid") from exc

def distinct_task(seed,records):
    """Distinct needles and distractors per job; avoid same-prefix cache tests."""
    if type(seed) is not int or not 0<=seed<2**63 or type(records) is not int or not 30<=records<=20000:
        raise CanaryHold("invalid synthetic task")
    rng=random.Random(seed)
    positions=sorted(rng.sample(range(records),3))
    target=f"TARGET-{seed:x}"
    selected={j:rng.randrange(100,10000) for j in positions}
    lines=[f"record_id={j}; batch={target if j in selected else 'OTHER-'+str(rng.randrange(100,999))}; units={selected.get(j,rng.randrange(100,10000))}"
           for j in range(records)]
    prompt=(f"Extract every record whose batch equals {target}. Return only a JSON object with records, "
            "each having integer id and units, in ascending id order. Do not calculate a total.\n"+"\n".join(lines))
    return Task(prompt,{"records":[{"id":j,"units":selected[j]} for j in positions]})

def run(call,*,model,seed,records,concurrency=2,jobs=None,min_prompt_tokens=1,
        output_budget=512,seconds=120,before_wave=None):
    jobs=concurrency if jobs is None else jobs
    if (type(concurrency) is not int or not 1<=concurrency<=4
        or type(jobs) is not int or not concurrency<=jobs<=16
        or type(min_prompt_tokens) is not int or min_prompt_tokens<1
        or type(output_budget) is not int or not 128<=output_budget<=1024
        or type(seconds) is not int or not 10<=seconds<=300):
        raise CanaryHold("invalid canary bounds")
    start=time.monotonic()
    deadline=start+seconds
    def bounded(path,body=None):
        if time.monotonic()>=deadline:raise TimeoutError("canary deadline")
        result=call(path,body,deadline)
        if time.monotonic()>=deadline:raise TimeoutError("canary deadline")
        return result
    initial=config_snapshot(bounded("/api/v1/models"),model)
    if initial.parallel_configured<concurrency or min_prompt_tokens+output_budget+1024>initial.context_reported:
        raise CanaryHold("reported configuration cannot support requested test")
    tasks=[distinct_task(seed+i,records) for i in range(jobs)]
    case_digests=[hashlib.sha256(t.prompt.encode()).hexdigest() for t in tasks]
    suite=hashlib.sha256(json.dumps({"case_digests":case_digests,
        "output_budget":output_budget,"min_prompt_tokens":min_prompt_tokens,
        "schema":"isolated-extraction.v1","temperature":0},sort_keys=True,
        separators=(",",":")).encode()).hexdigest()
    # No exact tokenizer available: conservative byte-length ceiling prior to dispatch.
    if any(len(t.prompt.encode())+output_budget+1024>initial.context_reported for t in tasks):
        raise CanaryHold("conservative pre-dispatch context bound exceeded")
    schema={"type":"object","properties":{"records":{"type":"array","items":{
        "type":"object","properties":{"id":{"type":"integer"},"units":{"type":"integer"}},
        "required":["id","units"],"additionalProperties":False}}},
        "required":["records"],"additionalProperties":False}
    def one(item,barrier):
        i,t=item
        begin=end=time.monotonic()
        row={"case":i,"case_sha256":case_digests[i],"isolated_pass":False}
        try:
            barrier.wait(timeout=min(5,max(0,deadline-time.monotonic())))
            begin=time.monotonic()
            r=bounded("/v1/chat/completions",{"model":model,"messages":[{"role":"user","content":t.prompt}],
                 "temperature":0,"max_tokens":output_budget,"stream":False,
                 "response_format":{"type":"json_schema","json_schema":{"name":"records","strict":True,"schema":schema}}})
            end=time.monotonic()
            grade=grade_isolated_extraction(r,t.expected,model=model,min_prompt_tokens=min_prompt_tokens,
                           context_limit=initial.context_reported,output_budget=output_budget)
            row.update(grade,prompt_tokens=r.get("usage",{}).get("prompt_tokens"),
                       completion_tokens=r.get("usage",{}).get("completion_tokens"))
        except Exception:
            end=time.monotonic()
            row["isolated_reason"]="transport_or_envelope_unavailable"
        row["seconds"]=round(end-begin,3)
        return row,begin,end
    runs=[]
    overlaps=[]
    stable=True
    stop_reason=None
    for offset in range(0,jobs,concurrency):
        if before_wave is not None and before_wave() is not True:
            stop_reason="resource_wave_hold"
            break
        wave=list(enumerate(tasks))[offset:offset+concurrency]
        barrier=Barrier(len(wave))
        with ThreadPoolExecutor(max_workers=len(wave)) as pool:
            batch=list(pool.map(lambda item:one(item,barrier),wave))
        runs.extend(batch)
        overlaps.append(max(0,min(r[2] for r in batch)-max(r[1] for r in batch))
                        if len(batch)>1 else 0)
        try:stable=config_snapshot(bounded("/api/v1/models"),model)==initial
        except Exception:stable=False
        if not stable or not all(r[0]["isolated_pass"] for r in batch):
            stop_reason="configuration_drift" if not stable else "wave_failed"
            break
    rows=[r[0] for r in runs]
    overlap=max(overlaps,default=0)
    passed=sum(r["isolated_pass"] for r in rows)
    elapsed=max(time.monotonic()-start,1e-9)
    return {"status":"verified_canary" if stable and passed==jobs and stop_reason is None else "hold",
        "model":model,"config_sha256":initial.fingerprint,
        "suite_sha256":suite,"case_sha256":case_digests,"jobs_requested":jobs,
        "jobs_attempted":len(rows),"stop_reason":stop_reason,
        "output_budget":output_budget,"records":records,
        "context_reported":initial.context_reported,"parallel_configured":initial.parallel_configured,
        "mtp_enabled":initial.mtp_enabled,"kv_gpu_offload":initial.kv_gpu_offload,
        "flash_attention":initial.flash_attention,"concurrency_requested":concurrency,
        "client_request_overlap_seconds":round(overlap,3),"physical_slots_verified":False,
        "exact_prompt_tokenizer_verified":False,"config_unchanged":stable,
        "passes":passed,"wall_seconds":round(elapsed,3),
        "verified_tasks_per_minute":round(passed*60/elapsed,3),"results":rows,
        "admission_granted":False}
