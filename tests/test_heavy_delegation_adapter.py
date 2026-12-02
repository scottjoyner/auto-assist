import json,time
import pytest
from assistx.heavy_delegation_adapter import HeavyDelegation
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget,BrokerResult,AdmittedRunner
from assistx.lfm3_agent_canary import ToolUnavailable
from assistx.heavy_worker_loop import ReadTool
from test_lfm3_admitted_runner import CONTROLLER,WORKER,snapshot,policy

def test_lfm3_delegation_reaches_heavy_tool_loop_and_returns_custody():
    doc=snapshot();calls=[];artifacts=[]
    def resolve(pin):
        from assistx.lfm3_admitted_runner import resolve_target
        return resolve_target(doc,policy(),pin)
    def heavy_complete(t,b,seconds):
        calls.append(('heavy',t.pin,b['max_tokens']))
        payload=json.loads(b['messages'][1]['content'])
        assert payload['context']=='retrieved context'
        answer={'action':'read_status','answer':''} if 'read_status' in payload['available'] else {'action':'final','answer':'Validated result from live tool evidence.'}
        return BrokerResult(t,json.dumps(answer),'stop','trusted-receipt',True)
    def persist(t,task,result):artifacts.append(result);return 'artifact-123'
    adapter=HeavyDelegation(resolve=resolve,complete=heavy_complete,tokenize=lambda _:100,
        context_provider=lambda _:('retrieved context',{'read_status':ReadTool('read',lambda:{'status':'ready'})}),
        persist=persist,context_tokens=131072)
    def broker(t,b):
        calls.append(('controller',t.pin,b['max_tokens']))
        payload=json.loads(b['messages'][1]['content'])
        if 'available' in payload:answer={'action':'delegate' if 'delegate' in payload['available'] else 'final'}
        else:
            assert payload['observations'][0]['data']['artifact_ref']=='artifact-123'
            answer={'answer':payload['observations'][0]['data']['answer']}
        return BrokerResult(t,json.dumps(answer),'stop','trusted-controller',False)
    runner=AdmittedRunner(controller=CONTROLLER,worker=WORKER,projection=lambda:doc,policy=policy,
        broker=broker,evidence_tools={},heavy_delegate=adapter)
    r=runner('Delegate a detailed technical design to the heavy worker.')
    assert r['status']=='completed' and 'Validated result' in r['answer']
    assert [x[0] for x in calls]==['controller','heavy','heavy']
    assert 'artifact-123' in r['answer'] and 'not independently verified' in r['answer']
    assert artifacts[0]['observations'][0]['data']['status']=='ready'

def test_partial_is_preserved_but_not_claimed_complete():
    from assistx.lfm3_admitted_runner import resolve_target
    doc=snapshot();t=resolve_target(doc,policy(),WORKER);saved=[]
    a=HeavyDelegation(resolve=lambda _:t,complete=lambda *_:None,tokenize=lambda _:100,
        context_provider=lambda _:('',{}),persist=lambda t,q,r:saved.append(r) or 'ref',context_tokens=131072)
    with pytest.raises(ToolUnavailable):a(t,'task')
    assert saved[0]['status']=='partial'


def test_live_canary_regression_preserves_verified_values_without_model_rewrite():
    from assistx.heavy_delegation_adapter import render_delegated_result
    from assistx.lfm3_standard_agent import run_standard_agent
    from assistx.lfm3_agent_canary import Tool
    expected='Dispatch: HOLD (R-14). Total jobs: 11 (R-25).'
    def controller(system, payload):
        if 'available' in json.loads(payload):return '{"action":"delegate"}'
        pytest.fail('controller must not rewrite heavy results')
    result=run_standard_agent('Analyze two records',controller,{'delegate':Tool('delegate',lambda _:{'answer':expected,'model':'ornith','artifact_ref':'canary-1','worker_receipt_count':2})},delegated_renderer=render_delegated_result)
    assert expected in result['answer'] and result['verification']['status']=='not_checked'
