#!/usr/bin/env python3
"""Operator-run, single-shot, pinned read-only canary. No dispatch or server."""
import json, os, re, subprocess, time, urllib.request, urllib.error
from assistx.lfm3_agent_canary import Tool, run_agent, AgentError, ToolUnavailable, final_answer
CONTROLLER = (os.environ["LFM3_CANARY_CONTROLLER_URL"], os.environ["LFM3_CANARY_CONTROLLER_MODEL"])
WORKER = (os.environ["LFM3_CANARY_WORKER_URL"], os.environ["LFM3_CANARY_WORKER_MODEL"])

def complete(endpoint, system, query, *, integer_result=False):
    url, alias = endpoint
    body = {"model": alias, "messages": [{"role":"system","content":system},{"role":"user","content":query}],
            "chat_template_kwargs":{"enable_thinking":False}, "temperature":0, "max_tokens":256}
    from assistx.lfm3_agent_canary import ROUTE
    from assistx.lfm3_standard_agent import NEXT
    actions = list(json.loads(query)["available"]) if system == NEXT else ["final","fleet_status","delegate"]
    is_route = system in (ROUTE, NEXT)
    schema = {"type":"object","properties":({"action":{"type":"string","enum":actions}} if is_route else {"answer":{"type":"string"}}),"required":(["action"] if is_route else ["answer"]),"additionalProperties":False}
    if integer_result:
        schema = {"type":"object","properties":{"integer_result":{"type":"integer"}},
                  "required":["integer_result"],"additionalProperties":False}
    body["response_format"] = {"type":"json_schema","json_schema":{"name":"agent_contract","strict":True,"schema":schema}}
    req = urllib.request.Request(url+"/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            raw = res.read(65537)
        if len(raw) > 65536:
            raise ToolUnavailable("invalid_response")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ToolUnavailable("invalid_response")
        if result.get("model") != alias:
            raise ToolUnavailable("identity_mismatch")
        choices = result.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise ToolUnavailable("invalid_response")
        choice = choices[0]
    except TimeoutError as exc:
        raise ToolUnavailable("timeout") from exc
    except urllib.error.URLError as exc:
        raise ToolUnavailable("transport") from exc
    except (ValueError, TypeError) as exc:
        if isinstance(exc, ToolUnavailable):
            raise
        raise ToolUnavailable("invalid_response") from exc
    if choice.get("finish_reason") != "stop":
        raise ToolUnavailable("incomplete")
    message=choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant" or not isinstance(message.get("content"), str):
        raise ToolUnavailable("invalid_response")
    if any(message.get(key) for key in ("reasoning_content", "reasoning", "thinking", "tool_calls", "function_call")):
        raise ToolUnavailable("reasoning_rejected")
    content = message["content"]
    if re.search(r"<\s*/?\s*(think|analysis|reasoning)\b", content, re.I):
        raise ToolUnavailable("reasoning_rejected")
    return content

def fleet_status(_):
    # Fixed command, no user/model-supplied arguments. No private addresses.
    data=json.loads(subprocess.check_output(["tailscale","status","--json"],timeout=5))
    return {"source":"tailnet presence (not inference health)","online_nodes":[p["HostName"] for p in data.get("Peer",{}).values() if p.get("Online")]}

def delegate(args):
    return {"node":os.environ.get("LFM3_CANARY_WORKER_NODE","configured-worker"),"model":WORKER[1],
            "answer":final_answer(complete(WORKER,"Answer the supplied task directly and concisely in JSON with one answer string. No reasoning or tools.",args["task"]))}

if __name__=="__main__":
    tools={"fleet_status":Tool("Read current online fleet node names",fleet_status),
           "delegate":Tool("Ask pinned X1-370 worker for a multi-step reasoning answer",delegate)}
    for query in ["Hello!", "Which fleet nodes are online right now?",
                  "Delegate this multi-step calculation to the other fleet worker: find the sum of integers from 1 to 100 and explain the formula.",
                  "Give me the equation for the mass of a nonrotating black hole in terms of Schwarzschild radius."]:
        started=time.monotonic()
        try:
            result=run_agent(query,lambda s,q:complete(CONTROLLER,s,q),tools)
            print(json.dumps({"query":query,"seconds":round(time.monotonic()-started,2),**result}),flush=True)
        except Exception as e:
            print(json.dumps({"query":query,"seconds":round(time.monotonic()-started,2),"error":str(e)}),flush=True)
