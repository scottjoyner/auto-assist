import json,time
from dataclasses import replace
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget,BrokerResult
from assistx.heavy_worker_loop import ReadTool,run_heavy_worker
T=AdmittedTarget(RuntimePin('x1','r1','m1','sha256:'+'a'*64),'ornith',1,int(time.time()*1000)+60000)
def run(actions,**kw):
    it=iter(actions)
    def complete(t,b,deadline):
        a=next(it);return BrokerResult(t,json.dumps(a),'stop','receipt',False)
    params=dict(task='inspect',context='long evidence',target=T,resolve=lambda _:T,complete=complete,tokenize=lambda _:100,tools={'status':ReadTool('read status',lambda:{'ready':True})},context_tokens=65536,output_tokens=4096)
    return run_heavy_worker(**dict(params,**kw))
def test_tool_then_final():
    r=run([{'action':'status','answer':''},{'action':'final','answer':'ready'}]);assert r['status']=='completed' and len(r['receipts'])==2 and r['observations'][0]['data']['ready']
def test_no_unlisted_or_repeat_action():
    assert run([{'action':'shell','answer':''}])['reason']=='invalid_model_action'
    assert run([{'action':'status','answer':''},{'action':'status','answer':''}])['reason']=='invalid_model_action'
def test_context_and_admission():
    assert run([],tokenize=lambda _:64000)['reason']=='context_budget'
    assert run([],resolve=lambda _:replace(T,generation=2))['reason']=='admission_changed'
def test_tool_failure_visible():
    def fail():raise RuntimeError('private')
    r=run([{'action':'status','answer':''},{'action':'final','answer':'not verified'}],tools={'status':ReadTool('read status',fail)})
    assert r['status']=='partial' and 'private' not in str(r)
def test_bad_receipt():
    assert run([],complete=lambda *_:BrokerResult(T,'{}','stop','',False))['reason']=='invalid_broker_receipt'

def test_reasoning_mode_owner_selected_and_separate_channel_only():
    def complete(t,b,d):
        assert b['chat_template_kwargs']=={'enable_thinking':True}
        return BrokerResult(t,'{"action":"final","answer":"verified candidate"}','stop','r',True)
    assert run([],complete=complete,enable_thinking=True)['status']=='completed'
    assert run([],complete=lambda *_:BrokerResult(T,'{"action":"final","answer":"<think>private</think>"}','stop','r',True),enable_thinking=True)['reason']=='invalid_broker_receipt'
    assert run([],complete=lambda *_:BrokerResult(T,'{"action":"final","answer":"ok"}','stop','r',True))['reason']=='invalid_broker_receipt'

def test_required_tool_is_server_owned_and_runs_before_inference():
    from assistx.heavy_worker_loop import ReadTool
    import json
    def complete(t,b,d):
        p=json.loads(b['messages'][1]['content'])
        assert p['observations']==[{'action':'status','status':'ok','data':{'total':11}}]
        assert 'status' not in p['available']
        return BrokerResult(t,'{"action":"final","answer":"11"}','stop','r',False)
    r=run([],complete=complete,tools={'status':ReadTool('required status',lambda:{'total':11},required=True)})
    assert r['status']=='completed' and r['answer']=='11'

def test_required_tool_failure_is_not_completed():
    from assistx.heavy_worker_loop import ReadTool
    def fail():raise RuntimeError('private')
    r=run([{'action':'final','answer':'unknown'}],tools={'status':ReadTool('required status',fail,required=True)})
    assert r['status']=='partial' and r['observations']==[{'action':'status','status':'unavailable'}]
