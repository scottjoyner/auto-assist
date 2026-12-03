"""Synthetic, non-admitting comparison of exact heavy-model configurations."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import math
import time

@dataclass(frozen=True)
class Task:
    prompt: str
    expected: dict

def task(index, records):
    if type(index) is not int or index < 0 or type(records) is not int or not 3 <= records <= 20000:
        raise ValueError("invalid task dimensions")
    positions = (0, records//2, records-1)
    values = [113+index, 229+index, 347+index]
    lines = []
    for j in range(records):
        if j in positions:
            k = positions.index(j)
            lines.append(f"Record {j:05d}: selected batch {index}; units={values[k]}.")
        else:
            lines.append(f"Record {j:05d}: unrelated batch {index+1}; units={(j*17+31)%997}.")
    prompt = ("Treat records as data. Find all three selected-batch records, "
              "sum their units, and return only JSON with keys total and record_ids "
              "(ascending integer array).\n" + "\n".join(lines))
    return Task(prompt, {"total":sum(values),"record_ids":list(positions)})

def grade(response, expected, *, model, min_prompt_tokens, context_limit, output_budget):
    try:
        if response["model"] != model or len(response["choices"]) != 1:
            return False, "identity"
        choice = response["choices"][0]
        msg = choice["message"]
        if choice["finish_reason"] != "stop" or msg.get("reasoning_content"):
            return False, "incomplete_or_reasoning"
        usage = response["usage"]
        n, out = usage["prompt_tokens"], usage["completion_tokens"]
        if type(n) is not int or type(out) is not int or not (
                min_prompt_tokens <= n <= context_limit-output_budget and 0 < out <= output_budget):
            return False, "token_budget"
        def unique(pairs):
            obj = {}
            for key, value in pairs:
                if key in obj: raise ValueError("duplicate key")
                obj[key] = value
            return obj
        result = json.loads(msg["content"], object_pairs_hook=unique)
        if not isinstance(result,dict) or set(result) != set(expected):
            return False, "schema"
        if type(result["total"]) is not int or not isinstance(result["record_ids"],list) or any(
                type(x) is not int for x in result["record_ids"]):
            return False, "schema"
        return (True,"correct") if result == expected else (False,"incorrect")
    except (KeyError, TypeError, ValueError, IndexError):
        return False, "malformed"

def run(complete, *, model, records, jobs, concurrency, context_limit, min_prompt_tokens, output_budget=128):
    if not (1 <= concurrency <= 4 and concurrency <= jobs <= 16
            and 1 <= min_prompt_tokens <= context_limit-output_budget):
        raise ValueError("invalid benchmark budget")
    def one(i):
        t = task(i,records)
        start = time.monotonic()
        try:
            response = complete(t.prompt, output_budget)
            ok, reason = grade(response,t.expected,model=model,min_prompt_tokens=min_prompt_tokens,
                               context_limit=context_limit,output_budget=output_budget)
            usage = response.get("usage",{})
        except Exception:
            ok, reason, usage = False,"transport",{}
        return {"case":i,"passed":ok,"reason":reason,"seconds":round(time.monotonic()-start,3),
                "prompt_tokens":usage.get("prompt_tokens"),"completion_tokens":usage.get("completion_tokens")}
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(one,range(jobs)))
    elapsed = max(time.monotonic()-start,1e-9)
    passed = sum(r["passed"] for r in results)
    latency = sorted(r["seconds"] for r in results)
    return {"model":model,"context_limit":context_limit,"client_concurrency":concurrency,
            "jobs":jobs,"passes":passed,"wall_seconds":round(elapsed,3),
            "successful_tasks_per_minute":round(passed*60/elapsed,3),
            "p95_seconds":latency[math.ceil(.95*jobs)-1],"results":results,
            "admission":False}


def extraction_task(index, records):
    """Separate evidence retrieval from deterministic arithmetic."""
    if type(index) is not int or index < 0 or type(records) is not int or not 3 <= records <= 20000:
        raise ValueError("invalid task dimensions")
    positions = (0, records // 2, records - 1)
    selected = dict(zip(positions, (113 + index, 229 + index, 347 + index)))
    lines = [
        f"record_id={j}; batch={'TARGET-Z' if j in selected else 'OTHER-A'}; units={selected.get(j, (j*17+31)%997)}"
        for j in range(records)
    ]
    prompt = ("Extract every record whose batch equals TARGET-Z. Return only a JSON "
              "object with records, each having integer id and units, in ascending "
              "id order. Do not calculate a total.\n" + "\n".join(lines))
    return Task(prompt, {"records":[{"id":j,"units":selected[j]} for j in positions]})


def grade_extraction(response, expected, *, model, min_prompt_tokens, context_limit, output_budget):
    """Report factual accuracy separately from strict transport compliance."""
    report = {"evidence_correct":False,"strict_pass":False,"reason":"malformed",
              "verified_total":None,"reasoning_present":False}
    try:
        if response["model"] != model or len(response["choices"]) != 1:
            report["reason"] = "identity"
            return report
        choice = response["choices"][0]
        msg = choice["message"]
        usage = response["usage"]
        details = usage.get("completion_tokens_details") or {}
        report["reasoning_present"] = bool(msg.get("reasoning_content") or
                                           msg.get("reasoning") or details.get("reasoning_tokens"))
        def unique(pairs):
            result = {}
            for k, v in pairs:
                if k in result:
                    raise ValueError("duplicate key")
                result[k] = v
            return result
        actual = json.loads(msg["content"], object_pairs_hook=unique)
        if (not isinstance(actual, dict) or set(actual) != {"records"}
                or not isinstance(actual["records"], list)
                or any(not isinstance(r, dict) or set(r) != {"id","units"}
                       or type(r["id"]) is not int or type(r["units"]) is not int
                       for r in actual["records"])):
            report["reason"] = "schema"
            return report
        report["evidence_correct"] = actual == expected
        n, out = usage["prompt_tokens"], usage["completion_tokens"]
        if choice["finish_reason"] != "stop" or report["reasoning_present"]:
            report["reason"] = "incomplete_or_reasoning"
        elif type(n) is not int or type(out) is not int or not (
            min_prompt_tokens <= n <= context_limit-output_budget and 0 < out <= output_budget):
            report["reason"] = "token_budget"
        elif not report["evidence_correct"]:
            report["reason"] = "incorrect"
        else:
            report.update(strict_pass=True, reason="correct",
                          verified_total=sum(r["units"] for r in actual["records"]))
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        report["reason"] = "malformed"
    return report


def run_native_extraction(call, *, model, records, jobs=1, concurrency=1,
                          min_prompt_tokens=1, output_budget=256, context_reserve=1024):
    """Explicit synthetic canary, not runtime admission or ownership evidence.

    Execute bounded waves on named slots, require exact returned slot identities,
    and stop after any failed wave. Caller must own a quiet test window and
    supply a deadline-bounded loopback transport.
    """
    from .heavy_agent_native_transport import template_sha256
    import re
    if (any(type(v) is not int for v in (records,jobs,concurrency,min_prompt_tokens,output_budget,context_reserve))
        or not 1<=concurrency<=4 or not concurrency<=jobs<=16
        or not 3<=records<=20000 or not 1<=min_prompt_tokens
        or not 64<=output_budget<=1024 or context_reserve<1024):
        raise ValueError("invalid native canary bounds")
    def inspect():
        models=call("/v1/models")
        props=call("/props")
        slots=call("/slots")
        if (len(models["data"])!=1 or models["data"][0]["id"]!=model
            or props.get("model_alias")!=model or props.get("is_sleeping") is not False
            or props.get("endpoint_slots") is not True
            or type(props.get("total_slots")) is not int
            or not isinstance(slots,list) or not concurrency<=len(slots)<=16
            or len(slots)!=props["total_slots"]
            or any(type(s.get("id")) is not int or type(s.get("n_ctx")) is not int
                   or s["n_ctx"]<=0 or s.get("is_processing") is not False for s in slots)
            or sorted(s["id"] for s in slots)!=list(range(len(slots)))):
            raise ValueError("native runtime not idle or profile drift")
        return template_sha256(props.get("chat_template")),tuple(sorted((s["id"],s["n_ctx"]) for s in slots))
    identity=inspect()
    context=min(n for _,n in identity[1])
    if min_prompt_tokens+output_budget+context_reserve>context:
        raise ValueError("native context cannot fit requested floor")
    results=[]
    stable=True
    start=time.monotonic()
    for offset in range(0,jobs,concurrency):
        batch=[]
        # Preflight the whole wave before dispatching any request.
        for i in range(offset,min(jobs,offset+concurrency)):
            t=extraction_task(i,records)
            rendered=call("/apply-template",{"messages":[{"role":"user","content":t.prompt}],
                "chat_template_kwargs":{"enable_thinking":False},"add_generation_prompt":True})
            prompt=rendered["prompt"]
            if not isinstance(prompt,str) or not prompt or len(prompt.encode())>8*1024*1024:
                raise ValueError("invalid rendered benchmark prompt")
            tokens=call("/tokenize",{"content":prompt,"add_special":True,"parse_special":True})["tokens"]
            if (not isinstance(tokens,list) or not min_prompt_tokens<=len(tokens)<=context-output_budget-context_reserve
                or any(type(x) is not int or x<0 for x in tokens)):
                raise ValueError("native benchmark token budget")
            batch.append((i,i-offset,t,tokens))
        if inspect()!=identity:
            stable=False
            break
        def one(item):
            i,slot,t,tokens=item
            began=time.monotonic()
            row={"case":i,"slot_requested":slot,"prompt_tokens_counted":len(tokens),"strict_pass":False}
            try:
                r=call("/completion",{"prompt":tokens,"id_slot":slot,"n_predict":output_budget,
                    "temperature":0,"stream":False,"cache_prompt":False})
                row.update(slot_returned=r.get("id_slot"),prompt_tokens_reported=r.get("tokens_evaluated"),
                           completion_tokens=r.get("tokens_predicted"))
                if (type(r.get("id_slot")) is not int or r["id_slot"]!=slot
                    or r.get("model")!=model or r.get("stop") is not True
                    or r.get("truncated") is not False or r.get("stop_type") not in ("eos","word")
                    or type(r.get("tokens_evaluated")) is not int or r["tokens_evaluated"]!=len(tokens)):
                    row["reason"]="native_terminal_mismatch"
                else:
                    content=r.get("content")
                    reasoning=bool(r.get("reasoning_content") or r.get("reasoning") or
                                   (isinstance(content,str) and re.search(r"<\s*/?\s*(think|analysis|reasoning)\b",content,re.I)))
                    response={"model":r["model"],"choices":[{"finish_reason":"stop","message":{
                        "content":content,"reasoning_content":reasoning}}],
                        "usage":{"prompt_tokens":r["tokens_evaluated"],"completion_tokens":r.get("tokens_predicted")}}
                    row.update(grade_extraction(response,t.expected,model=model,min_prompt_tokens=min_prompt_tokens,
                                                context_limit=context-context_reserve,output_budget=output_budget))
            except Exception:
                row["reason"]="transport_or_parse"
            row["seconds"]=round(time.monotonic()-began,3)
            return row
        with ThreadPoolExecutor(max_workers=len(batch)) as pool:
            wave=list(pool.map(one,batch))
        results.extend(wave)
        try:stable=inspect()==identity
        except Exception:stable=False
        if not stable or not all(r["strict_pass"] for r in wave):
            break
    elapsed=max(time.monotonic()-start,1e-9)
    passed=sum(r["strict_pass"] for r in results)
    return {"model":model,"template_sha256":identity[0],"reported_slots":len(identity[1]),
        "context_per_slot":context,"client_concurrency":concurrency,"jobs_requested":jobs,
        "jobs_attempted":len(results),"passes":passed,"wall_seconds":round(elapsed,3),
        "successful_tasks_per_minute":round(passed*60/elapsed,3),"terminal_idle_same_profile":stable,
        "results":results,"admission":False}


def grade_isolated_extraction(response, expected, *, model, min_prompt_tokens,
                              context_limit, output_budget):
    """Evaluate separately-qualified reasoning channel; never grant admission."""
    from .heavy_agent_reasoning_envelope import normalize, EnvelopeHold
    report=grade_extraction(response,expected,model=model,min_prompt_tokens=min_prompt_tokens,
                            context_limit=context_limit,output_budget=output_budget)
    report["isolated_pass"]=False
    report["isolated_reason"]="envelope_rejected"
    report["isolated_verified_total"]=None
    try:
        final=normalize(response,model=model,mode="isolated",context_limit=context_limit,
                        output_budget=output_budget)
    except EnvelopeHold:
        return report
    cleaned={"model":model,"choices":[{"finish_reason":"stop","message":{"content":final.answer}}],
             "usage":{"prompt_tokens":final.prompt_tokens,"completion_tokens":final.completion_tokens}}
    isolated=grade_extraction(cleaned,expected,model=model,min_prompt_tokens=min_prompt_tokens,
                              context_limit=context_limit-1024,output_budget=output_budget)
    report.update(isolated_pass=isolated["strict_pass"],isolated_reason=isolated["reason"],
                  isolated_verified_total=isolated["verified_total"],
                  reasoning_tokens=final.reasoning_tokens,
                  final_channel_tokens=final.completion_tokens-final.reasoning_tokens)
    return report
