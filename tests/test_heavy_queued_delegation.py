import json
from fastapi import APIRouter,FastAPI,HTTPException
from fastapi.testclient import TestClient
from assistx.heavy_queued_delegation import OwnerQueuedRunner
from assistx.lfm3_admitted_runner import AdmittedRunner,BrokerResult,resolve_target
from assistx.mobile_agent_routes import register_mobile_agent_routes
from test_lfm3_admitted_runner import CONTROLLER,WORKER,snapshot,policy
from test_heavy_task_queue import queue
from test_mobile_standard_agent import PATH,HEADER


def test_authenticated_lfm3_route_queues_once_and_never_synthesizes_receipt(queue,monkeypatch):
    doc=snapshot();calls=[];ready=[True]
    def broker(target,body):
        assert target.pin==CONTROLLER;calls.append(target.pin)
        payload=json.loads(body['messages'][1]['content']);assert 'available' in payload
        return BrokerResult(target,'{"action":"delegate"}','stop','controller-receipt',False)
    runner=AdmittedRunner(controller=CONTROLLER,worker=WORKER,projection=lambda:doc,policy=policy,broker=broker,evidence_tools={})
    adapter=OwnerQueuedRunner(runner,queue,authorize_owner=lambda o:o=='operator@example.test',resolve=lambda p:resolve_target(doc,policy(),p),ready=lambda:ready[0])
    a=FastAPI();r=APIRouter()
    def auth(request,credentials):raise HTTPException(401)
    register_mobile_agent_routes(r,auth,standard_owner_runner=adapter,standard_ready=runner.ready);a.include_router(r);c=TestClient(a)
    monkeypatch.setenv('KIPNERTER_STANDARD_AGENT_CANARY','1');monkeypatch.setenv('KIPNERTER_TAILNET_ALLOWED_LOGINS','operator@example.test,other@example.test');monkeypatch.setenv('KIPNERTER_STANDARD_AGENT_ALLOWED_LOGINS','operator@example.test');monkeypatch.setenv('TRUSTED_AUTH_HEADER','Tailscale-User-Login')
    body={'query':'Delegate a complex design investigation.'};h={**HEADER,'Idempotency-Key':'stable'}
    assert c.post(PATH,headers=HEADER,json=body).status_code==422
    response=c.post(PATH,headers=h,json=body);assert response.status_code==200
    result=response.json();assert result['status']=='partial' and result['metrics']['model_calls']==1
    ident=result['answer'].split('Task ID: `')[1].split('`')[0]
    assert queue.get('operator@example.test',ident)['status']=='queued'
    assert result['delegated_task']==queue.get('operator@example.test',ident)
    assert queue.get('other@example.test',ident) is None
    retry=c.post(PATH,headers=h,json=body).json();assert ident in retry['answer']
    assert retry['metrics']['model_calls']==0
    assert retry['delegated_task']==result['delegated_task']
    assert queue.health()['states']=={'queued':1};assert len(calls)==1
    assert c.post(PATH,headers=h,json={'query':'different request'}).status_code==409
    assert c.post(PATH,headers={**h,'Tailscale-User-Login':'other@example.test'},json=body).status_code==403
    ready[0]=False
    failed=c.post(PATH,headers={**h,'Idempotency-Key':'new'},json=body).json()
    assert failed['status']=='blocked' and failed['metrics']['model_calls']==1
    assert 'delegated_task' not in failed
    assert queue.health()['states']=={'queued':1}
