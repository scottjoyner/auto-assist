import json,threading
from assistx.heavy_native_lane import NativeHeavyLane
from assistx.heavy_runtime_profile import NativeProfile
from assistx.heavy_worker_loop import ReadTool
from assistx.heavy_task_queue import HeavyTaskQueue
from test_heavy_fenced_broker import setup
from test_mobile_heavy_tasks import H,OTHER,P,client
from test_heavy_task_queue import ALLOW


def test_native_lane_mobile_to_two_physical_slots(setup,monkeypatch):
    ledger,root,target,_=setup;queue=HeavyTaskQueue(root/'queue.db');barrier=threading.Barrier(2,timeout=3);seen=[]
    monkeypatch.setenv('TRUSTED_AUTH_HEADER','Tailscale-User-Login');monkeypatch.setenv('KIPNERTER_TAILNET_ALLOWED_LOGINS','a@example.test,b@example.test');monkeypatch.setenv('KIPNERTER_STANDARD_AGENT_ALLOWED_LOGINS','a@example.test,b@example.test');monkeypatch.setenv('KIPNERTER_HEAVY_AGENT_CANARY','1')
    def request(method,path,body,seconds):
        if path=='/slots':return [{'id':i,'n_ctx':131072,'is_processing':False} for i in range(2)]
        if path.endswith('/input_tokens'):return {'input_tokens':81074}
        assert method=='POST' and path=='/v1/chat/completions' and body['verbose'] is True
        slot=body['id_slot'];seen.append(slot);barrier.wait()
        p=json.loads(body['messages'][1]['content']);assert p['observations'][0]['data']['source']==p['task']
        return {'model':target.provider_model,'__verbose':{'id_slot':slot,'stop':True,'truncated':False,'prompt':'private verbose data'},'choices':[{'finish_reason':'stop','message':{'role':'assistant','content':json.dumps({'action':'final','answer':p['task']+' result'}),'reasoning_content':'private reasoning'}}]}
    argv=['llama-server','-c','262144','-np','2','-ctk','q4_0','-ctv','q4_0']
    lane=NativeHeavyLane(queue=queue,ledger=ledger,marker_dir=root,pin=target.pin,resolve=lambda _:target,authorize_runtime=ALLOW,runtime_identity=ALLOW,request=request,launch_argv=lambda:list(argv),memory_ready=lambda:True,profile=NativeProfile(2,131072,'q4_0','q4_0'),context_provider=lambda owner,q:('context',{'check':ReadTool('required',lambda:{'source':q},required=True)}),authorize_owner=ALLOW,authorize_worker=ALLOW,worker_ids=['w0','w1'])
    c=client(lane.mobile_options()['heavy_queue'],lane.mobile_options()['heavy_ready']);a=c.post(P,headers=H,json={'query':'first','idempotency_key':'a'}).json();b=c.post(P,headers=OTHER,json={'query':'second','idempotency_key':'b'}).json()
    assert lane.tick()['outcomes']=={'completed':2};assert sorted(seen)==[0,1]
    for owner,h,task,q in [('a@example.test',H,a,'first'),('b@example.test',OTHER,b,'second')]:
        view=c.get(P+'/'+task['task_id'],headers=h).json();artifact=queue.artifact(owner,task['task_id']);assert view['result']['answer']==q+' result';assert artifact['artifact_ref']==view['result']['artifact_ref'];assert 'private verbose data' not in str(artifact) and 'private reasoning' not in str(artifact)
    assert c.get(P+'/'+a['task_id'],headers=OTHER).status_code==404
    assert not list(root.glob('*.inflight'))
    argv[2]='131072'
    assert not lane.ready();assert c.post(P,headers=H,json={'query':'new','idempotency_key':'c'}).status_code==503
    assert c.get(P+'/'+a['task_id'],headers=H).json()['status']=='completed'
