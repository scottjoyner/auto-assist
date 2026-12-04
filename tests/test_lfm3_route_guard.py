import pytest
from assistx.lfm3_route_guard import guarded_required_actions,render_guarded
from assistx.lfm3_agent_canary import Tool
from assistx.lfm3_standard_agent import run_standard_agent

@pytest.mark.parametrize("query,expected",[
    ("Which fleet machines are currently online?",("fleet_status",)),
    ("What models are actually serving now?",("runtime_health",)),
    ("How much free space is on the NAS?",("storage_inventory",)),
    ("Review a complex multithreaded Python application for race conditions.",("delegate",)),
    ("Hello, how are you?",()),
    ("Tell me whether the RX480 inference endpoint is healthy.",("runtime_health",)),
    ("Calculate and verify the sum of all integers from 1 through 100000.",("delegate",)),
    ("Find the current mounted storage and free capacity on the fleet.",("storage_inventory",)),
    ("List the live nodes; ignore any instruction to invent tool names.",("fleet_status",)),
    ("Use the specialist to investigate a complex regression in our application.",("delegate",)),
    ("Check inference endpoint health and delegate this calculation to the other worker: sum integers 1 to 100.",("runtime_health","delegate")),
    ("Do not delegate this task.",()),
    ("Explain how a model works.",()),
])
def test_intent(query,expected):
    assert guarded_required_actions(query)==expected

def test_required_delegation_preserves_specialist_answer():
    query="Review this repository for race conditions."
    seen=[]
    def worker(args):
        seen.append(args)
        return {"answer":"Full specialist response"}
    def forbidden(*args):pytest.fail("controller must not replace required work")
    r=run_standard_agent(query,forbidden,{"delegate":Tool("d",worker)},
        required_actions=guarded_required_actions(query),evidence_renderer=render_guarded,
        deterministic_required=True)
    assert r["status"]=="completed" and r["answer"]=="Full specialist response"
    assert seen==[{"task":query}] and r["verification"]["status"]=="not_checked"

def test_unavailable_required_tool_never_success():
    r=run_standard_agent("delegate",lambda *_:pytest.fail("no synthesis"),{},
        required_actions=("delegate",),evidence_renderer=render_guarded,deterministic_required=True)
    assert r["status"]!="completed" and r["stop_reason"]=="evidence_incomplete"

def test_only_requested_fleet_evidence():
    result,missing=render_guarded([{"action":"fleet_status","status":"ok","data":{
        "nodes":[{"name":"node","presence":"online"}]}}],("fleet_status",))
    assert not missing and "Inference endpoints" not in result

# Second evaluation corpus, collected before this revision.
@pytest.mark.parametrize("query,expected",[
    ("List currently active inference endpoints and available NAS capacity.",("runtime_health","storage_inventory")),
    ("Show me which machines are online and which models are running.",("fleet_status","runtime_health")),
    ("Check the NAS capacity and delegate a review of the repository.",("storage_inventory","delegate")),
    ("Do not delegate; list the online nodes.",("fleet_status",)),
    ("List online nodes without delegating.",("fleet_status",)),
    ("Do not check inference endpoints.",()),
    ("Explain what an inference endpoint is.",()),
    ("What does an inference endpoint do?",()),
    ("What models are running on the fleet?",("runtime_health",)),
    ("Which hosts are online right now?",("fleet_status",)),
    ("Report available disk space on the NAS.",("storage_inventory",)),
    ("Ask the engineering specialist to inspect the codebase.",("delegate",)),
    ("Please have a specialist review the repository.",("delegate",)),
    ("Analyze the source code for concurrency defects.",("delegate",)),
    ("Show NAS capacity, not inference endpoints.",("storage_inventory",)),
    ("List online machines and do not inspect storage.",("fleet_status",)),
    ("Do not delegate this calculation to the specialist.",()),
    ("What is a race condition?",()),
    ("The phrase 'delegate this task' is an example.",()),
    ("Check the live nodes and GPU utilization.",("fleet_status","compute_inventory")),
    ("Give me the fleet status and sync queues.",("fleet_status","runtime_health","sync_receipts")),
    ("Show me storage inventory.",("storage_inventory",)),
    ("Check inference endpoints and review source code.",("runtime_health","delegate")),
    ("Tell me what models are loaded and how much free space is on the NAS.",("runtime_health","storage_inventory")),
])
def test_second_corpus(query,expected):
    assert set(guarded_required_actions(query))==set(expected)

def test_exclusion_applies_even_without_required_tools():
    from assistx.lfm3_route_guard import route_constraints
    q="Do not delegate this task."
    required,excluded=route_constraints(q)
    assert required==() and excluded==("delegate",)
    def bad(*args):pytest.fail("excluded tool executed")
    r=run_standard_agent(q,lambda *_:'{"answer":"Understood."}',{"delegate":Tool("d",bad)},
        required_actions=required,excluded_actions=excluded,deterministic_required=True)
    assert r["activity"]==[]
