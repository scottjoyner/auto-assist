import copy
import hashlib
import json
import pytest
from assistx.core_physical_completion import journal_json
from assistx.mobile_harness_delivery import terminal_delivery, _correlation
from assistx.mobile_harness_turns import observe_turn
from test_mobile_harness_turns import Store, fixture, submit, OWNER, SECRET, AGENT

class Graph(Store):
    def __init__(self):
        super().__init__()
        self.terminal = None
        self.reads = 0
    def run(self, query, params):
        if "AS runs" in query:
            self.reads += 1
            assert params["subject"] == OWNER["owner_subject"]
            assert params["issuer"] == OWNER["owner_issuer"]
            return [copy.deepcopy(self.terminal)] if self.terminal is not None else []
        return super().run(query,params)

def make_graph(rounds=2, unknown=False):
    p,w=fixture()
    graph=Graph(); submit(graph,p,w)
    task=next(iter(graph.rows.values()))
    task.update(id="1"*32, claim_id="2"*32, claimed_by=AGENT,completed_by=AGENT,
                status="DONE",execution_attempt=1,completed_at_ts=1000)
    b=json.loads(task["payload_json"])["native_harness_turn"]["binding"]
    content="The fleet is operational in this synthetic fixture."
    result={"content":content,"content_sha256":hashlib.sha256(content.encode()).hexdigest(),
            "exit_code":0,"model":b["alias"],"provider_model":"thinkingmachines/inkling-2-mini",
            "node_id":b["node_id"],"runtime_instance_id":b["runtime_id"],"model_instance_id":b["model_instance_id"],
            "artifact_fingerprint":b["artifact_fingerprint"],"harness_rounds":rounds,
            "execution_path":"claim_bound_core_harness","projection_generation":b["generation"],
            "projection_revision":"revision","claim_id":task["claim_id"]}
    task.update(result_json=json.dumps(result),result_summary=content)
    cid=_correlation(task["id"],task["claim_id"],AGENT,b["generation"])
    run={"id":"3"*32,"task_id":task["id"],"claim_id":task["claim_id"],"agent":AGENT,"status":"DONE",
         "completion_id":f"safe-fleet/complete/{task['id']}/{task['claim_id']}",
         "result_json":task["result_json"],"summary":content,"projection_generation":b["generation"],
         "projection_revision":"revision","owner_approval_receipt_sha256":"a"*64,"ended_at_ts":1000}
    outcome={"id":"4"*32,"kind":"outcome","source":AGENT,"text":content,
             "metadata_json":json.dumps({"result":result,"status":"DONE"})}
    group={"correlation_id":cid,"current_state":"completed","agent_loop_claim":task["claim_id"],
           "agent_loop_generation":b["generation"],"agent_loop_model":b["model_instance_id"],
           "agent_loop_profile":b["profile"],"agent_loop_nonce":"5"*32}
    events=[]
    def event(n,kind,stage,**kw):
        events.append({"event_id":f"trace:{cid}:{n}:{stage}","event_type":"agentloop."+kind,
                       "agent_round":n,"correlation_id":cid,"source":"model_specific_agent_loop",
                       "model_handle":b["model_instance_id"],"agent_profile":b["profile"],
                       "ts_ms":100+len(events),**kw})
    from assistx.model_specific_agent_loop import PROFILES
    tool=next(iter(PROFILES[b["profile"]].tools))
    for n in range(1,rounds+1):
        event(n,"inference.started","inference_start")
        usage=None if unknown and n==rounds else {"prompt_tokens":10,"completion_tokens":3,"total_tokens":13}
        ev={"schema_version":1,"source":"witnessed_physical_completion","hardware_attested":False,
            "physical_execution_id":str(n)*32,"correlation_id":cid,"round":n,"raw_response_sha256":"c"*64,
            "payload_sha256":"d"*64,"witness_generation":n,"witness_root_sha256":"e"*64,
            "usage":usage,"usage_source":"provider_reported" if usage is not None else None,
            **{k:result[k] for k in ("node_id","runtime_instance_id","model_instance_id","provider_model","artifact_fingerprint")}}
        event(n,"inference.received","inference_completed",agent_physical_execution_id=ev["physical_execution_id"],
              agent_physical_completion_json=journal_json(ev,correlation_id=cid,round_number=n,
                                                        model_handle=b["model_instance_id"],usage=usage),
              token_usage_source=ev["usage_source"],**(usage or {}))
        if n<rounds:
            event(n,"tool.started","tool_start",tool=tool)
            event(n,"tool.received","tool_completed",tool=tool)
    event(rounds,"run.completed","completed")
    graph.terminal={"t":copy.deepcopy(task),"runs":[run],"outcomes":[outcome],"groups":[group],"events":events}
    return graph,w

def observe(graph,w):
    return observe_turn(graph,owner=OWNER,turn_id=w["turn_id"],secret=SECRET,agent_id=AGENT)

@pytest.mark.parametrize("rounds",[1,2,4])
def test_reconciled_terminal_answer(rounds):
    g,w=make_graph(rounds)
    response=observe(g,w)
    assert response["state"]=="completed"
    d=response["delivery"]
    assert d["rounds"]==rounds and d["usage"]["total_tokens"]==13*rounds
    assert d["hardware_attested"] is False
    assert d["receipt_source"]=="graph_reconciled_witness_metadata"
    assert d["answer"].startswith("The fleet")
    assert d["content_sha256"]==hashlib.sha256(d["answer"].encode()).hexdigest()
    assert g.writes==1 and observe(g,w)==response

def test_unknown_usage_is_not_zero_or_partial_sum():
    g,w=make_graph(2,unknown=True)
    d=observe(g,w)["delivery"]
    assert d["usage"] is None and d["usage_source"] is None

@pytest.mark.parametrize("mutation",["missing","duplicate_run","wrong_claim","wrong_generation","wrong_content",
    "wrong_memory","wrong_owner","wrong_group","missing_round","duplicate_event","wrong_event_id","wrong_usage",
    "wrong_physical","duplicate_physical","wrong_order","wrong_tool","legacy_receipt","wrong_target","wrong_attempt"])
def test_withhold_incoherent_terminal(mutation):
    g,w=make_graph()
    r=g.terminal
    if mutation=="missing":g.terminal=None
    elif mutation=="duplicate_run":r["runs"].append(copy.deepcopy(r["runs"][0]))
    elif mutation=="wrong_claim":r["runs"][0]["claim_id"]="f"*32
    elif mutation=="wrong_generation":r["runs"][0]["projection_generation"]+=1
    elif mutation=="wrong_content":r["t"]["result_json"]=r["t"]["result_json"].replace("The fleet","Bad fleet")
    elif mutation=="wrong_memory":r["outcomes"][0]["text"]="different"
    elif mutation=="wrong_owner":r["t"]["owner_subject"]="foreign@example.invalid"
    elif mutation=="wrong_group":r["groups"][0]["current_state"]="unconfirmed"
    elif mutation=="missing_round":r["events"].pop(1)
    elif mutation=="duplicate_event":r["events"][1]=copy.deepcopy(r["events"][0])
    elif mutation=="wrong_event_id":r["events"][1]["event_id"]="wrong"
    elif mutation=="wrong_usage":r["events"][1]["total_tokens"]=99
    elif mutation=="wrong_physical":r["events"][1]["agent_physical_execution_id"]="f"*32
    elif mutation=="duplicate_physical":
        a,b=r["events"][1],r["events"][5]
        ev=json.loads(b["agent_physical_completion_json"]);ev["physical_execution_id"]=a["agent_physical_execution_id"]
        b["agent_physical_execution_id"]=ev["physical_execution_id"]
        b["agent_physical_completion_json"]=json.dumps(ev,sort_keys=True,separators=(",",":"))
    elif mutation=="wrong_order":r["events"][1]["ts_ms"]=1
    elif mutation=="wrong_tool":r["events"][2]["tool"]="shell"
    elif mutation=="legacy_receipt":r["events"][1].pop("agent_physical_completion_json")
    elif mutation=="wrong_target":
        ev=json.loads(r["events"][1]["agent_physical_completion_json"]);ev["node_id"]="wrong"
        r["events"][1]["agent_physical_completion_json"]=json.dumps(ev,sort_keys=True,separators=(",",":"))
    elif mutation=="wrong_attempt":r["t"]["execution_attempt"]=2
    state=observe(g,w)
    assert state["state"]=="unconfirmed" and "delivery" not in state
    assert g.writes==1
