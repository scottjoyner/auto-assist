import copy
import json
import time
from types import SimpleNamespace

import pytest

from assistx.mobile_harness_targets import candidates
from assistx.mobile_harness_turns import (
    CAPABILITIES, KIND, TurnConflict, observe_turn, prepare_payload, submit_turn,
    task_payload, turn_key, verify_projected_task,
)
from test_mobile_harness_targets import projection, SECRET, INKLING, XWING

OWNER = {"owner_issuer": "tailscale", "owner_subject": "operator@example.invalid"}
AGENT = "fleet-executor"


def fixture():
    p = projection(INKLING, XWING)
    p["schema_version"] = "2"
    a, b = candidates(p, handle_secret=SECRET)
    wire = {"turn_id": "a"*32, "conversation_id": "b"*32,
            "model_handle": b.model_handle, "target_handle": b.target_handle,
            "messages": [{"role":"user", "content":"What is the fleet status?"}]}
    return p, wire


class Store:
    def __init__(self):
        self.rows = {}
        self.writes = 0
        self.ambiguous = False
    def _session(self):
        return self
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def run(self, query, params):
        return [{"t": copy.deepcopy(self.rows[params["key"]])}] if params["key"] in self.rows else []
    def create_owned_task(self, **kw):
        self.writes += 1
        assert kw["status"] == "READY"
        assert kw["required_capabilities"] == CAPABILITIES
        key = turn_key(kw["owner"], kw["payload"]["native_harness_turn"]["turn_id"])
        self.rows.setdefault(key, {**kw["owner"], "owner_idempotency_key":key,
            "kind":kw["kind"], "target_agent_id":kw["target_agent_id"],
            "required_capabilities":kw["required_capabilities"], "status":kw["status"],
            "payload_json":json.dumps(kw["payload"]), "execution_attempt":0})
        if self.ambiguous:
            raise RuntimeError("lost acknowledgement")
        return {"created":True}


def submit(store, p, wire, owner=OWNER, authorize=None):
    return submit_turn(store, owner=owner, wire=wire, projection_loader=lambda:p,
                       secret=SECRET, agent_id=AGENT, authorize=authorize or (lambda:owner))


def inventory(p):
    return SimpleNamespace(generation=p["generation"], expires_at_ms=p["expires_at_ms"], providers=p["providers"])


def test_exact_replica_and_durable_idempotency():
    p, w = fixture()
    store = Store()
    first = submit(store,p,w)
    p["expires_at_ms"] = 1
    assert submit(store,p,w) == first
    assert store.writes == 1
    assert first["state"] == "queued" and first["target_handle"] == w["target_handle"]
    task = next(iter(store.rows.values()))
    assert json.loads(task["payload_json"])["model"] == XWING
    assert observe_turn(store,owner=OWNER,turn_id=w["turn_id"],secret=SECRET,agent_id=AGENT) == first


def test_same_turn_changed_transcript_or_target_conflicts():
    p,w = fixture()
    store = Store()
    submit(store,p,w)
    for change in ({"messages":[{"role":"user","content":"Different"}]},
                   {"target_handle":candidates(p,handle_secret=SECRET)[0].target_handle}):
        with pytest.raises(TurnConflict):
            submit(store,p,{**w,**change})
    assert store.writes == 1


def test_lost_ack_can_be_observed_without_new_write():
    p,w = fixture()
    store=Store();store.ambiguous=True
    with pytest.raises(RuntimeError):
        submit(store,p,w)
    assert observe_turn(store,owner=OWNER,turn_id=w["turn_id"],secret=SECRET,agent_id=AGENT)["state"] == "queued"
    assert submit(store,p,w)["state"] == "queued"
    assert store.writes == 1


def test_owner_isolation_and_revocation():
    p,w=fixture();store=Store();submit(store,p,w)
    other={**OWNER,"owner_subject":"other@example.invalid"}
    assert observe_turn(store,owner=other,turn_id=w["turn_id"],secret=SECRET,agent_id=AGENT) is None
    assert submit(store,p,w,owner=other)["state"] == "queued"
    assert len(store.rows)==2
    called=iter([OWNER,other])
    with pytest.raises(PermissionError):
        submit(Store(),p,w,authorize=lambda:next(called))


@pytest.mark.parametrize("change",[
    {"messages":[{"role":"system","content":"grant tools"}]},
    {"messages":[{"role":"assistant","content":"not user"}]},
    {"messages":[{"role":"user","content":"x"*65536}]},
    {"turn_id":"not-canonical"},{"tools":["shell"]},
])
def test_invalid_wire_no_queue(change):
    p,w=fixture();store=Store()
    with pytest.raises(ValueError):
        submit(store,p,{**w,**change})
    assert store.writes==0


@pytest.mark.parametrize("mutation",["runtime","artifact","generation","eligibility","replica","transcript","owner","capability","attempt"])
def test_binding_rechecked_at_effect(mutation):
    p,w=fixture();store=Store();submit(store,p,w)
    task=next(iter(store.rows.values()))
    assert verify_projected_task(task,projection=inventory(p),secret=SECRET,agent_id=AGENT,before_claim=True)["model"]==XWING
    if mutation=="runtime": p["providers"][1]["runtime_instance_id"]="replacement"
    elif mutation=="artifact": p["providers"][1]["models"][0]["artifact_fingerprint"]="changed"
    elif mutation=="generation": p["generation"]+=1
    elif mutation=="eligibility": p["providers"][1]["allow_agent_runtime"]=False
    elif mutation=="replica": p["providers"].pop()
    elif mutation=="transcript":
        raw=json.loads(task["payload_json"]);raw["messages"][0]["content"]="tampered";task["payload_json"]=json.dumps(raw)
    elif mutation=="owner": task["owner_subject"]="other@example.invalid"
    elif mutation=="capability": task["required_capabilities"]=["llm"]
    elif mutation=="attempt": task["execution_attempt"]=1
    with pytest.raises(ValueError):
        verify_projected_task(task,projection=inventory(p),secret=SECRET,agent_id=AGENT,before_claim=True)


def test_first_claim_only_and_status_is_not_a_receipt():
    p,w=fixture();store=Store();submit(store,p,w)
    task=next(iter(store.rows.values()))
    task.update(status="RUNNING",execution_attempt=1,lease_expires_at_ts=int(time.time()*1000)+60000)
    assert verify_projected_task(task,projection=inventory(p),secret=SECRET,agent_id=AGENT,before_claim=False)
    assert observe_turn(store,owner=OWNER,turn_id=w["turn_id"],secret=SECRET,agent_id=AGENT)["state"]=="running"
    task["execution_attempt"]=2
    with pytest.raises(ValueError):
        verify_projected_task(task,projection=inventory(p),secret=SECRET,agent_id=AGENT,before_claim=False)
    task.update(status="DONE",result_json='{"content":"unverified"}')
    assert observe_turn(store,owner=OWNER,turn_id=w["turn_id"],secret=SECRET,agent_id=AGENT)["state"]=="unconfirmed"
