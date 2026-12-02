from fastapi import APIRouter,FastAPI,HTTPException
from fastapi.testclient import TestClient
import pytest
from assistx.mobile_agent_routes import register_mobile_agent_routes
from assistx.heavy_task_queue import HeavyTaskQueue
P='/api/v1/agent/heavy/tasks';H={'Tailscale-User-Login':'a@example.test'};OTHER={'Tailscale-User-Login':'b@example.test'}
@pytest.fixture
def setup(tmp_path,monkeypatch):
    monkeypatch.setenv('TRUSTED_AUTH_HEADER','Tailscale-User-Login');monkeypatch.setenv('KIPNERTER_TAILNET_ALLOWED_LOGINS','a@example.test,b@example.test');monkeypatch.setenv('KIPNERTER_STANDARD_AGENT_ALLOWED_LOGINS','a@example.test,b@example.test');monkeypatch.setenv('KIPNERTER_HEAVY_AGENT_CANARY','1')
    d=tmp_path/'private';d.mkdir(mode=0o700);q=HeavyTaskQueue(d/'q.sqlite');return q

def client(q=None,ready=None):
    a=FastAPI();r=APIRouter()
    def auth(request,credentials):raise HTTPException(401)
    register_mobile_agent_routes(r,auth,heavy_queue=q,heavy_ready=ready);a.include_router(r);return TestClient(a)

def test_submit_poll_cancel_and_owner_isolation(setup):
    c=client(setup,lambda:True);body={'query':'investigate','idempotency_key':'abc'}
    r=c.post(P,headers=H,json=body);assert r.status_code==202;ident=r.json()['task_id'];assert r.json()['status']=='queued'
    assert c.post(P,headers=H,json=body).json()['task_id']==ident
    assert c.get(P+'/'+ident,headers=OTHER).status_code==404
    assert c.post(P,headers=H,json={**body,'query':'other'}).status_code==409
    assert c.post(P+'/'+ident+'/cancel',headers=H).json()['status']=='cancelled'
    assert c.get(P+'/'+ident,headers=H).json()['status']=='cancelled'

def test_default_disabled_unready_and_untrusted_fields(setup):
    b={'query':'test','idempotency_key':'abc'}
    assert client().post(P,headers=H,json=b).status_code==503
    assert client(setup,lambda:False).post(P,headers=H,json=b).status_code==503
    c=client(setup,lambda:True)
    assert c.post(P,json=b).status_code==401
    assert c.post(P,headers=H,json={**b,'endpoint':'untrusted'}).status_code==422

def test_running_cancel_does_not_fake_termination(setup):
    c=client(setup,lambda:True);r=c.post(P,headers=H,json={'query':'test','idempotency_key':'x'}).json();setup.claim('worker',authorize=lambda _:True)
    assert c.post(P+'/'+r['task_id']+'/cancel',headers=H).status_code==409
    assert c.get(P+'/'+r['task_id'],headers=H).json()['status']=='running'


def test_retry_recovers_original_task_when_worker_unready(setup):
    ready=client(setup,lambda:True);b={'query':'inspect','idempotency_key':'stable'}
    a=ready.post(P,headers=H,json=b).json()
    down=client(setup,lambda:False)
    assert down.post(P,headers=H,json=b).json()['task_id']==a['task_id']
    assert down.post(P,headers=H,json={**b,'idempotency_key':'new'}).status_code==503
