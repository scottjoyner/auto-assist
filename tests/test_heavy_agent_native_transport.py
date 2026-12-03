from dataclasses import replace
import json
import time
import pytest
from assistx.heavy_agent_capacity import Profile
from assistx.heavy_agent_supervisor import Work,Planned
from assistx.heavy_agent_native_transport import NativePin,NativeTransport,template_sha256
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget,AdmissionUnavailable

P=Profile("native","model",65536,4096,2,1000,99,100,5.,10.,True,True,True)
T=AdmittedTarget(RuntimePin("node","runtime","model-instance","sha256:"+"a"*64),
                 "model",1,int(time.time()*1000)+3600000)
PIN=NativePin(8100,template_sha256("template"))
W=Work("work","engineering","test prompt",256)

class Response:
    def __init__(self,req,obj):self.req=req;self.obj=obj
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def getcode(self):return 200
    def geturl(self):return self.req.full_url
    def read(self,n):return json.dumps(self.obj).encode()[:n]

class Server:
    def __init__(self):
        self.calls=[]
        self.tokens=[1,2,3]
        self.model="model";self.template="template";self.busy=False
        self.terminal={"id_slot":1,"model":"model","stop":True,"truncated":False,
                       "stop_type":"eos","tokens_evaluated":3,"tokens_predicted":2,"content":"ok"}
    def open(self,req,timeout):
        path=req.full_url.split(":8100",1)[1]
        data=json.loads(req.data) if req.data else None
        self.calls.append((path,data))
        if path=="/v1/models":obj={"data":[{"id":self.model}]}
        elif path=="/props":obj={"model_alias":self.model,"chat_template":self.template,
            "total_slots":2,"endpoint_slots":True,"is_sleeping":False}
        elif path=="/slots":obj=[{"id":i,"n_ctx":4096,"is_processing":self.busy if i==1 else False} for i in range(2)]
        elif path=="/apply-template":obj={"prompt":"rendered"}
        elif path=="/tokenize":obj={"tokens":self.tokens}
        elif path=="/completion":obj=self.terminal
        else:raise AssertionError(path)
        return Response(req,obj)

def transport(server,auth=lambda *_:True,profile=P):
    return NativeTransport(PIN,T,profile,auth,opener=server)
def invoke(s,**kw):
    args=dict(target=T,call="call",slot=1,epoch=4,planned=Planned(W,3),deadline=time.monotonic()+10)
    args.update(kw)
    t=transport(s)
    t.count_tokens(P,W)
    return t(**args)

def test_actual_token_ids_and_returned_slot():
    s=Server()
    assert transport(s).count_tokens(P,W)==3
    r=invoke(s)
    assert r.slot==1 and r.prompt_tokens==3 and r.content=="ok" and r.terminal
    assert [(p,b) for p,b in s.calls if p=="/completion"]==[("/completion",{
        "prompt":[1,2,3],"id_slot":1,"n_predict":256,"temperature":0,"stream":False,"cache_prompt":False})]
@pytest.mark.parametrize("key,value",[("id_slot",0),("model","other"),("stop",False),
                                      ("truncated",None),("stop_type","unknown")])
def test_wrong_terminal_identity_holds(key,value):
    s=Server();s.terminal[key]=value
    with pytest.raises(AdmissionUnavailable):invoke(s)
@pytest.mark.parametrize("kind",["template","model","busy","tokens"])
def test_preflight_never_dispatches(kind):
    s=Server()
    if kind=="template":s.template="changed"
    if kind=="model":s.model="other"
    if kind=="busy":s.busy=True
    with pytest.raises(AdmissionUnavailable):invoke(s,planned=Planned(W,2 if kind=="tokens" else 3))
    assert not any(p=="/completion" for p,_ in s.calls)
def test_owner_and_reasoning_policy():
    s=Server()
    with pytest.raises(AdmissionUnavailable):transport(s,lambda *_:False).count_tokens(P,W)
    with pytest.raises(AdmissionUnavailable):transport(s,profile=replace(P,reasoning_mode="isolated"))
    assert not s.calls
def test_truncation_is_terminal_but_not_accepted():
    s=Server();s.terminal["stop_type"]="limit"
    assert invoke(s).finish_reason=="length"
def test_inline_reasoning_flag():
    s=Server();s.terminal["content"]="<think>private</think> ok"
    assert invoke(s).reasoning_present


def test_same_count_different_tokens_rejected_before_dispatch():
    s=Server();t=transport(s)
    assert t.count_tokens(P,W)==3
    s.tokens=[1,2,4]
    with pytest.raises(AdmissionUnavailable,match="sequence drift"):
        t.count_tokens(P,W)
    with pytest.raises(AdmissionUnavailable,match="sequence drift"):
        t(T,"call",1,4,Planned(W,3),time.monotonic()+10)
    assert not any(p=="/completion" for p,_ in s.calls)

def test_missing_token_pin_never_dispatches():
    s=Server()
    with pytest.raises(AdmissionUnavailable,match="not pinned"):
        transport(s)(T,"call",1,4,Planned(W,3),time.monotonic()+10)
    assert not any(p=="/completion" for p,_ in s.calls)

def test_unrequested_word_stop_not_accepted_as_complete():
    s=Server();s.terminal["stop_type"]="word"
    assert invoke(s).finish_reason=="unexpected_stop"

def test_planning_can_measure_overflow_but_never_pin_or_dispatch_it():
    s=Server();s.tokens=[1]*5000
    t=transport(s)
    assert t.count_tokens(P,W)==5000
    assert not t._token_pins
    with pytest.raises(AdmissionUnavailable):
        t(T,"call",1,4,Planned(W,5000),time.monotonic()+10)
    assert not any(p=="/completion" for p,_ in s.calls)


def test_token_sequence_receipt_is_available_only_after_exact_native_count():
    import hashlib
    s=Server();t=transport(s)
    assert t.token_sequence_sha256(W) is None
    assert t.count_tokens(P,W)==3
    expected=hashlib.sha256(json.dumps(s.tokens,separators=(",",":")).encode()).hexdigest()
    assert t.token_sequence_sha256(W)==expected
    s.tokens=[1,2,4]
    with pytest.raises(AdmissionUnavailable,match="sequence drift"):
        t.count_tokens(P,W)
    assert t.token_sequence_sha256(W)==expected
