import hashlib,json,time
from dataclasses import replace
import pytest
from threading import RLock,Event,Thread
from assistx.heavy_agent_graph_workflow import run_graph_workflow
from assistx.heavy_agent_graph_context import ProjectionBinding
from assistx.heavy_agent_context import Assignment
from assistx.heavy_agent_capacity import Profile
from assistx.heavy_agent_supervisor import Completion,PlanRejected
from assistx.heavy_agent_task_contract import Contract,Requirement,Observation,EffectAudit
from assistx.heavy_agent_delivery import DeliveryStore,DeliveryHold,Review
from assistx.lfm3_sensorgraph_evidence import TraceEvidence,TraceGrant,PagePin,digest
from test_lfm3_sensorgraph_evidence import page

def setup(tmp_path):
    now=int(time.time()*1000);p=page(0,2,False)
    g=TraceGrant("p","request","archive","trace-1",50,(PagePin("",digest(p),2),),now-100,now+60000)
    c=Contract("Count the nodes in this recorded projection and return only the integer.",
        (Requirement("graph","read","archive","sensorgraph_pinned_projection",g.fingerprint),),
        ("graph_write",))
    a=Assignment("worker","verification",("graph",),(),256)
    b=ProjectionBinding(c.fingerprint,a.task_id,"graph",g.fingerprint,now-200)
    profile=Profile("test","fixture",32768,32768,1,1024,10,10,1.,1.,True,True,True)
    flags={"allow":True,"revocation_epoch":0};calls=[];authority_lock=RLock()
    tmp_path.chmod(0o700)
    store=DeliveryStore(tmp_path)
    def auth(principal,grant,binding):
        with authority_lock:
            return (flags["allow"] and flags["revocation_epoch"]==0
                    and (principal,grant,binding)==("p",g,b))
    def revoke():
        with authority_lock:
            flags["allow"]=False
            flags["revocation_epoch"]+=1
    def restore():
        with authority_lock:
            flags["allow"]=True
    def publish_if_authorized(principal,grant,binding,bundle,store):
        # The authority lock is shared with revoke(); the check and durable
        # publication therefore have one linearization order.
        with authority_lock:
            if auth(principal,grant,binding) is not True:
                raise PlanRejected("publication grant revoked")
            calls.append("publish")
            return store.put(bundle)
    def read_if_authorized(principal,grant,binding,sha,read):
        # Keep the same owner lock held across authorization and actual read.
        with authority_lock:
            if auth(principal,grant,binding) is not True:
                raise PermissionError("delivery grant revoked")
            calls.append("read")
            return read()
    flags["revoke"]=revoke
    flags["restore"]=restore
    flags["read_if_authorized"]=read_if_authorized
    def retrieve(principal,grant):
        calls.append("retrieve")
        return TraceEvidence(authorize=lambda *_:True,read_slice=lambda *a,**kw:p).retrieve(principal,grant)
    def count(profile,work):
        calls.append("count")
        return len(work.prompt.encode())
    def broker(profile,t,deadline):
        calls.append("dispatch")
        payload=json.loads(t.work.prompt.split("\n",1)[1])
        blocks=[json.loads(x["content"]) for x in payload["evidence_data"]]
        assert len(blocks)==2
        assert sum(len(x["projection"]["results"]) for x in blocks if "projection" in x)==2
        return Completion(t.work.task_id,profile.profile_id,profile.model,"2",t.prompt_tokens,1,True,"stop","slot")
    def review(c,r,a,answer,sha):
        calls.append("review")
        return Review(c.fingerprint,r.requirement_id,a.task_id,sha,"review",answer=="2")
    def observe(c,d):
        calls.append("observe")
        now=int(time.time()*1000)
        return [Observation(c.fingerprint,"graph","archive","sensorgraph_pinned_projection","observation",
                            now,"pass",g.fingerprint)],EffectAudit(c.fingerprint,"audit",now,(),True)
    args=dict(contract=c,assignment=a,principal="p",grant=g,binding=b,authorize=auth,retrieve=retrieve,
              profiles=[profile],count_tokens=count,broker=broker,review=review,observe=observe,
              store=store,publish_if_authorized=publish_if_authorized,
              vram_bytes=4096,reserve_bytes=1024,seconds=30)
    return args,flags,calls

def test_graph_workflow_requires_owner_atomic_publication_authority(tmp_path):
    args,flags,calls=setup(tmp_path)
    args["publish_if_authorized"]=None
    with pytest.raises(PlanRejected,match="owner-mediated delivery publication required"):
        run_graph_workflow(**args)
    assert calls==[] and not list(tmp_path.glob("*.json"))

def test_graph_workflow_durable_independent_delivery(tmp_path):
    args,flags,calls=setup(tmp_path)
    r=run_graph_workflow(**args)
    assert r["status"]=="verified" and calls.count("dispatch")==calls.count("retrieve")==1
    assert args["store"].page(r["delivery"]["bundle_sha256"],args["contract"].fingerprint,"worker",
        principal=args["principal"],grant=args["grant"],binding=args["binding"],
        read_if_authorized=flags["read_if_authorized"])["text"]=="2"

@pytest.mark.parametrize("stage",["count_tokens","broker","review","observe"])
def test_revocation_never_publishes_or_retries(tmp_path,stage):
    args,flags,calls=setup(tmp_path)
    original=args[stage]
    def revoked(*a):
        r=original(*a);flags["revoke"]();return r
    args[stage]=revoked
    with pytest.raises(PlanRejected):run_graph_workflow(**args)
    assert calls.count("dispatch")<=1
    assert not list(tmp_path.glob("*.json"))

def test_revocation_epoch_survives_later_grant_restoration(tmp_path):
    args,flags,calls=setup(tmp_path)
    flags["revoke"]()
    flags["restore"]()
    assert flags["allow"] is True and flags["revocation_epoch"]==1
    with pytest.raises(PlanRejected):
        run_graph_workflow(**args)
    assert calls==[] and not list(tmp_path.glob("*.json"))

def test_revocation_during_publication_is_serialized_and_receipt_withheld(tmp_path):
    args,flags,calls=setup(tmp_path)
    original=args["store"].put
    entered=Event();attempting=Event();revoker_done=Event()
    revoker=[]
    def revoke_worker():
        attempting.set()
        flags["revoke"]()
        revoker_done.set()
    def slow_put(bundle):
        entered.set()
        t=Thread(target=revoke_worker)
        revoker.append(t);t.start()
        assert attempting.wait(2)
        # The owner transaction still holds authority_lock, so revocation
        # cannot become effective until the durable commit has linearized.
        assert flags["allow"] is True
        return original(bundle)
    args["store"].put=slow_put
    publisher=args["publish_if_authorized"]
    def publish_then_wait(principal,grant,binding,bundle,store):
        receipt=publisher(principal,grant,binding,bundle,store)
        for t in revoker:t.join(2)
        assert revoker_done.is_set()
        return receipt
    args["publish_if_authorized"]=publish_then_wait
    with pytest.raises(PlanRejected):
        run_graph_workflow(**args)
    assert entered.is_set() and revoker_done.is_set()
    assert calls.count("dispatch")==1 and calls.count("publish")==1
    assert len(list(tmp_path.glob("*.json")))==1
    # The committed object is not a delivery capability: after revocation,
    # the owner-authorized read path must refuse it.
    assert args["authorize"](args["principal"],args["grant"],args["binding"]) is False
    flags["restore"]()
    assert flags["allow"] is True and flags["revocation_epoch"]==1
    assert args["authorize"](args["principal"],args["grant"],args["binding"]) is False
    with pytest.raises(DeliveryHold,match="owner-mediated delivery read unavailable"):
        args["store"].page(next(tmp_path.glob("*.json")).stem,args["contract"].fingerprint,
            "worker",principal=args["principal"],grant=args["grant"],binding=args["binding"],
            read_if_authorized=flags["read_if_authorized"])

def test_graph_workflow_rejects_malformed_owner_publication_receipt(tmp_path):
    args,flags,calls=setup(tmp_path)
    args["publish_if_authorized"]=lambda *a:{"bundle_sha256":"0"*64,"bytes":True,"status":"verified"}
    with pytest.raises(PlanRejected,match="invalid owner-mediated delivery receipt"):
        run_graph_workflow(**args)
    assert calls.count("dispatch")==1
    assert not list(tmp_path.glob("*.json"))

def test_wrong_answer_never_verified(tmp_path):
    args,flags,calls=setup(tmp_path)
    original=args["broker"]
    args["broker"]=lambda *a:replace(original(*a),answer="999")
    r=run_graph_workflow(**args)
    assert r["status"]=="hold"

def test_transient_revocation_latches_no_publication(tmp_path):
    args,flags,calls=setup(tmp_path)
    original=args["broker"]
    auth=args["authorize"]
    pending=[False]
    def broker(*a):
        r=original(*a);pending[0]=True;return r
    def once(*a):
        if pending[0]:
            pending[0]=False
            return False
        return auth(*a)
    args.update(broker=broker,authorize=once)
    with pytest.raises(PlanRejected):run_graph_workflow(**args)
    assert calls.count("dispatch")==1 and not list(tmp_path.glob("*.json"))


def test_columnar_workflow_preserves_source_and_delivery(tmp_path):
    from assistx.heavy_agent_graph_codec import decode_page
    args,flags,calls=setup(tmp_path)
    def broker(profile,t,deadline):
        calls.append("dispatch")
        payload=json.loads(t.work.prompt.split("\n",1)[1])
        blocks=payload["evidence_data"]
        assert len(blocks)==2
        page_block=next(x for x in blocks if x["content_encoding"]=="graph-columnar.v1")
        raw=decode_page(page_block["content"])
        assert hashlib.sha256(raw.encode()).hexdigest()==page_block["content_sha256"]
        assert len(json.loads(raw)["projection"]["results"])==2
        return Completion(t.work.task_id,profile.profile_id,profile.model,"2",t.prompt_tokens,1,True,"stop","slot")
    args.update(broker=broker,graph_encoding=True)
    r=run_graph_workflow(**args)
    assert r["status"]=="verified" and r["execution"]["graph_encoding"]=="graph-columnar.v1"
    assert calls.count("dispatch")==1
    assert args["store"].page(r["delivery"]["bundle_sha256"],args["contract"].fingerprint,"worker",
        principal=args["principal"],grant=args["grant"],binding=args["binding"],
        read_if_authorized=flags["read_if_authorized"])["text"]=="2"
