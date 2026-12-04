"""Synthetic cross-node controller-to-specialist acceptance, never admission.

Only generated records are sent. The caller supplies fixed trusted endpoints,
quiet test windows and bounded transports. A controller proposal cannot alter
the worker's task, endpoint or generation budget.
"""
import json
import time

from .heavy_agent_benchmark import extraction_task, run_native_extraction
from .lfm3_agent_canary import Tool, ToolUnavailable, parse_json
from .lfm3_route_guard import route_constraints, render_guarded
from .lfm3_standard_agent import Limits, Verification, run_standard_agent

CONTROLLER = "deathstar-lfm3-1.7b-rx480"
SPECIALIST = "bonsai2-27b-r9700"

def run(controller_call, worker_call, *, records=150, seconds=90):
    if type(records) is not int or not 30<=records<=150 or type(seconds) is not int or not 10<=seconds<=120:
        raise ValueError("invalid canary limits")
    began=time.monotonic()
    deadline=began+seconds
    task=extraction_task(0,records)
    expected=sum(r["units"] for r in task.expected["records"])
    query=f"Delegate a specialist review of {records} synthetic records and return the verified selected-record total."
    required,excluded=route_constraints(query)
    if required!=("delegate",) or excluded:
        raise ValueError("unexpected canary intent")
    controller_trace={}
    worker_trace={}
    def bounded(call,path,body=None):
        if time.monotonic()>=deadline:raise TimeoutError("canary deadline")
        result=call(path,body)
        if time.monotonic()>=deadline:raise TimeoutError("canary deadline")
        return result
    def inspect_controller():
        models=bounded(controller_call,"/v1/models")["data"]
        slots=bounded(controller_call,"/slots")
        if (len(models)!=1 or models[0]["id"]!=CONTROLLER or len(slots)!=1
                or type(slots[0].get("id")) is not int or slots[0]["id"]!=0
                or slots[0].get("is_processing") is not False
                or type(slots[0].get("n_ctx")) is not int or slots[0]["n_ctx"]<1024):
            raise ToolUnavailable("identity_mismatch")
        return slots[0]["n_ctx"]
    def model(system,payload):
        if controller_trace:raise ToolUnavailable("invalid_response")
        ctx=inspect_controller()
        body={"model":CONTROLLER,"messages":[{"role":"system","content":system},
            {"role":"user","content":payload}],"temperature":0,"max_tokens":96,"stream":False,
            "chat_template_kwargs":{"enable_thinking":False},
            "response_format":{"type":"json_schema","json_schema":{"name":"route","strict":True,
                "schema":{"type":"object","properties":{"action":{"type":"string","enum":["delegate","final"]}},
                          "required":["action"],"additionalProperties":False}}}}
        start=time.monotonic()
        r=bounded(controller_call,"/v1/chat/completions",body)
        choice=r["choices"][0];msg=choice["message"];usage=r["usage"]
        n,out=usage["prompt_tokens"],usage["completion_tokens"]
        if (r.get("model")!=CONTROLLER or len(r["choices"])!=1 or choice["finish_reason"]!="stop"
                or msg.get("reasoning_content") or msg.get("reasoning")
                or (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
                or type(n) is not int or type(out) is not int or not 0<n<=ctx-96 or not 0<out<=96
                or inspect_controller()!=ctx):
            raise ToolUnavailable("invalid_response")
        parsed=parse_json(msg["content"])
        if set(parsed)!={"action"} or parsed["action"] not in ("delegate","final"):
            raise ToolUnavailable("invalid_response")
        controller_trace.update(proposed=parsed["action"],prompt_tokens=n,completion_tokens=out,
                                seconds=round(time.monotonic()-start,3))
        return msg["content"]
    def delegate(args):
        if args!={"task":query} or worker_trace:
            raise ToolUnavailable("invalid_response")
        report=run_native_extraction(lambda p,b=None:bounded(worker_call,p,b),
             model=SPECIALIST,records=records,jobs=1,concurrency=1)
        worker_trace.update(report)
        if (report["passes"]!=1 or report["jobs_attempted"]!=1
                or not report["terminal_idle_same_profile"]
                or report["results"][0]["verified_total"]!=expected):
            raise ToolUnavailable("invalid_response")
        return {"integer_result":report["results"][0]["verified_total"],"model":SPECIALIST}
    def verify(q,observations,answer):
        if (q!=query or len(observations)!=1 or observations[0].get("action")!="delegate"
                or observations[0].get("status")!="ok"
                or observations[0].get("data")!={"integer_result":expected,"model":SPECIALIST}
                or worker_trace.get("passes")!=1):
            return Verification("failed",reason="canary_evidence_mismatch")
        return Verification("verified",scope="synthetic_selected_record_total",
                            replacement=f"Verified synthetic selected-record total: {expected}.")
    result=run_standard_agent(query,model,{"delegate":Tool("Extract evidence using the specialist",delegate)},
        required_actions=required,excluded_actions=excluded,evidence_renderer=render_guarded,
        verifier=verify,limits=Limits(max_tools=1,soft_seconds=seconds))
    # Standard loop may force a required action if the controller selects final.
    # Preserve that distinction, rather than crediting a wrong model decision.
    verified=result["status"]=="completed" and result["verification"]["status"]=="verified"
    return {"status":"verified" if verified else "hold","controller":controller_trace,
            "specialist":worker_trace,"controller_route_correct":controller_trace.get("proposed")=="delegate",
            "required_action_override":controller_trace.get("proposed")=="final" and bool(worker_trace),
            "response":result,"wall_seconds":round(time.monotonic()-began,3),
            "admission_granted":False}
