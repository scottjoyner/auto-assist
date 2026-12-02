import time
from dataclasses import replace
from assistx.heavy_fleet_scheduler import FleetHeavyScheduler,FleetWorker
from assistx.heavy_capability import WorkerCapabilities
from assistx.heavy_task_plan import HeavyTaskPlans
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget
from test_heavy_task_queue import queue,ALLOW,evidence


def worker(name,group,context,seen,*,ready=lambda:True,labels=()):
    p=RuntimePin(name,name+'-runtime','model','sha256:'+'a'*64);t=AdmittedTarget(p,'model',1,int(time.time()*1000)+600000)
    def ex(owner,ident,q,remaining):seen.append((name,q));return evidence(ident,q)
    ex.capabilities=WorkerCapabilities(labels,context);ex.dependency_aware=True
    return FleetWorker(name,group,p,ex,lambda _:t,ready)

def test_conserves_long_context_and_enforces_shared_capacity(queue):
    seen=[];s=worker('small','cpu',32768,seen);b=worker('big','gpu',131072,seen,labels=('graph',));b2=worker('big2','gpu',131072,seen,labels=('graph',))
    queue.submit('a','ordinary','ordinary');p=HeavyTaskPlans(queue,authorize_owner=ALLOW)
    p.submit('a','heavy',[{'name':'large','query':'large','depends_on':[]}],ready=lambda:True,requirements={'large':WorkerCapabilities(('graph',),131072)})
    f=FleetHeavyScheduler(queue,[b,b2,s],group_capacity={'gpu':lambda:1,'cpu':lambda:1},group_limits={'gpu':1,'cpu':1},authorize_owner=ALLOW,authorize_worker=ALLOW)
    assert f.tick()['outcomes']=={'completed':2};assert ('small','ordinary') in seen and any(w.startswith('big') and q=='large' for w,q in seen)

def test_exact_claim_does_not_fall_back_or_take_revoked_owner(queue):
    seen=[];w=worker('w','cpu',32768,seen);a=queue.submit('a','one','one');b=queue.submit('b','two','two')
    assert queue.claim('w',authorize=ALLOW,task_id=a['task_id'],authorize_owner=lambda _:False) is None
    queue.cancel('a',a['task_id']);assert queue.claim('w',authorize=ALLOW,task_id=a['task_id'],authorize_owner=ALLOW) is None
    assert queue.get('b',b['task_id'])['status']=='queued'

def test_efficiency_tiebreak_and_bounded_exploration(queue):
    seen=[];a=worker('a','gpu',32768,seen);b=worker('b','gpu',32768,seen)
    def report():return {'window_end':time.time()-0.01,'scope':'instrumented_queue_broker_attempts_only','groups':[{'node':b.pin.node_id,'runtime':b.pin.runtime_instance_id,'model':'model','role':'primary','sample_status':'sufficient','completed_measured_tasks':5,'unconfirmed':0,'completed_output_tokens_per_broker_second':20}]}
    f=FleetHeavyScheduler(queue,[a,b],group_capacity={'gpu':lambda:1},group_limits={'gpu':1},authorize_owner=ALLOW,authorize_worker=ALLOW,efficiency=report)
    for i in range(4):queue.submit('a',str(i),'task');assert f.tick()['outcomes']=={'completed':1}
    assert [w for w,_ in seen]==['b','b','b','a']

def test_no_capacity_or_unadmitted_worker_no_claim(queue):
    seen=[];w=worker('w','gpu',32768,seen,ready=lambda:False);queue.submit('a','one','one')
    f=FleetHeavyScheduler(queue,[w],group_capacity={'gpu':lambda:1},group_limits={'gpu':1},authorize_owner=ALLOW,authorize_worker=ALLOW)
    assert f.tick()['assigned']==0 and not seen and queue.health()['states']=={'queued':1}


def test_exploration_persists_across_scheduler_restart(queue):
    seen=[];a=worker('a','gpu',32768,seen);b=worker('b','gpu',32768,seen)
    def report():return {'window_end':time.time()-0.01,'scope':'instrumented_queue_broker_attempts_only','groups':[{'node':b.pin.node_id,'runtime':b.pin.runtime_instance_id,'model':'model','role':'primary','sample_status':'sufficient','completed_measured_tasks':5,'unconfirmed':0,'completed_output_tokens_per_broker_second':20}]}
    for i in range(4):
        queue.submit('a',str(i),'task')
        f=FleetHeavyScheduler(queue,[a,b],group_capacity={'gpu':lambda:1},group_limits={'gpu':1},authorize_owner=ALLOW,authorize_worker=ALLOW,efficiency=report)
        assert f.tick()['outcomes']=={'completed':1}
    assert [w for w,_ in seen]==['b','b','b','a']
    state=queue.worker_scheduling_state(['a','b']);assert state['a']['selected']==1 and state['b']['selected']==3


def test_stale_target_does_not_increment_durable_exploration(queue):
    queue.register_resource_groups({'gpu':1},{'a':'gpu','b':'gpu'})
    t=queue.submit('a','x','task');queue.cancel('a',t['task_id'])
    assert queue.claim('a',authorize=ALLOW,task_id=t['task_id'],authorize_owner=ALLOW,resource_group='gpu',group_budget=1,exploration_candidates=['a','b']) is None
    assert all(r['selected']==0 and r['skipped']==0 for r in queue.worker_scheduling_state(['a','b']).values())
