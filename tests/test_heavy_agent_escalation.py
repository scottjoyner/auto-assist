from dataclasses import replace
import time
import pytest
from assistx.heavy_agent_escalation import Candidate,Proposal,AdaptiveChooser,EscalationHold

C=(Candidate("small","lfm3"),Candidate("large","ornith"))
P={"request":"inspect","actions":{"inspect":{"description":"read only"}}}
def run(outputs,**kw):
    calls=[]
    def broker(c,p,d,b):
        calls.append((c,p))
        x=next(outputs)
        if isinstance(x,Exception):raise x
        r=Proposal(c.profile_id,c.model,x,True,"stop",str(len(calls)),100,10)
        return r if not isinstance(x,dict) else replace(r,**x)
    return AdaptiveChooser(C,broker,**kw),calls
def deadline():return time.monotonic()+10
def test_correct_then_escalate():
    a,calls=run(iter(['{"action":"final"}','oops','{"action":"inspect"}']))
    assert a(P,deadline())=='{"action":"inspect"}'
    assert [c.model for c,_ in calls]==["lfm3","lfm3","ornith"]
    assert calls[1][1]["correction"]=="unapproved_action"
    assert calls[2][1]["correction"]=="invalid_json"
def test_ambiguous_transport_never_retries():
    a,calls=run(iter([TimeoutError()]))
    with pytest.raises(EscalationHold):a(P,deadline())
    with pytest.raises(EscalationHold):a(P,deadline())
    assert len(calls)==1
@pytest.mark.parametrize("change",[{"terminal":False},{"model":"other"},{"receipt_id":""}])
def test_bad_identity_fences(change):
    a,calls=run(iter([change]))
    with pytest.raises(EscalationHold):a(P,deadline())
    assert len(calls)==1
def test_token_budget():
    a,calls=run(iter(["bad"]),token_budget=100)
    with pytest.raises(EscalationHold):a(P,deadline())
    assert len(calls)==1
def test_invalid_extra_arguments():
    a,calls=run(iter(['{"action":"inspect","args":{}}','{"action":"inspect"}']))
    assert a(P,deadline())=='{"action":"inspect"}'
    assert a.trace[0]["reason"]=="invalid_schema"
def test_progress_stops_on_escalation_hold(tmp_path):
    from assistx.heavy_agent_continuity import DurableRecovery
    from assistx.heavy_agent_task_contract import Contract,Requirement
    from assistx.heavy_agent_recovery import Step
    from assistx.heavy_agent_progress import Action,run as progress
    root=tmp_path/"state";root.mkdir(mode=0o700)
    c=Contract("inspect",(Requirement("i","read","node","health","ok"),))
    a,calls=run(iter([TimeoutError()]))
    def forbidden(*args):pytest.fail("must not execute")
    with DurableRecovery(root,c,(Step("i"),)) as j:
        result=progress(j,(Action("inspect","i","read","inspect"),),a,forbidden,forbidden)
    assert result["reason"]=="model_escalation_hold" and len(calls)==1
    assert result["ledger"]["attempts"]==0
