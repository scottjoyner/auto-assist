"""Real loopback HTTP and kernel custody, synthetic server and test-only grant."""
from dataclasses import replace
import hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import mmap
import os
import sqlite3
from threading import RLock,Thread
import time
import pytest
from assistx.fleet_resource_slot_ledger import FencedSlotLedger
from assistx.heavy_agent_capacity import Profile
from assistx.heavy_agent_context import Assignment,Evidence
from assistx.heavy_agent_delivery import DeliveryStore,Review
from assistx.heavy_agent_native_transport import NativePin,NativeTransport,template_sha256
from assistx.heavy_agent_runtime_custody import inspect,OwnerAttest
from assistx.heavy_agent_slot_broker import HeavySlotBroker
from assistx.heavy_agent_task_contract import Contract,Requirement,Observation,EffectAudit
from assistx.heavy_agent_workflow import run_workflow
from assistx.lfm3_admitted_runner import RuntimePin,AdmittedTarget

@pytest.mark.parametrize("graph",[False,True])
def test_native_http_workflow_custody_and_terminal_fence(tmp_path,graph):
    root=tmp_path/"private";root.mkdir(mode=0o700)
    model=root/"synthetic.gguf";model.write_bytes(b"fixture"*1024)
    requests=[]
    fault=[False]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def reply(self,d):
            b=json.dumps(d).encode()
            self.send_response(200);self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(b)));self.end_headers()
            self.wfile.write(b)
        def do_GET(self):
            self.reply({
                "/v1/models":{"data":[{"id":"fixture"}]},
                "/props":{"model_alias":"fixture","chat_template":"fixture-template",
                          "total_slots":1,"endpoint_slots":True,"is_sleeping":False},
                "/slots":[{"id":0,"n_ctx":16384 if graph else 4096,"is_processing":False}]
            }[self.path])
        def do_POST(self):
            d=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path=="/apply-template":
                self.reply({"prompt":d["messages"][0]["content"]})
            elif self.path=="/tokenize":
                # Synthetic deterministic tokenizer. Not an actual model.
                self.reply({"tokens":list(d["content"].encode())})
            elif self.path=="/completion":
                requests.append(d)
                self.reply({"model":"fixture","id_slot":1 if fault[0] else d["id_slot"],
                    "stop":True,"stop_type":"eos","truncated":False,
                    "tokens_evaluated":len(d["prompt"]),"tokens_predicted":5,"content":"alpha"})
            else:self.send_error(404)
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with model.open("rb") as f,mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ):
            port=server.server_port
            p=Profile("fixture-profile","fixture",16384 if graph else 4096,16384 if graph else 4096,1,1024,10,10,5.,1.,True,True,True)
            now=int(time.time()*1000)
            target=AdmittedTarget(RuntimePin("test-node","test-runtime","test-model",
                "sha256:"+hashlib.sha256(model.read_bytes()).hexdigest()),"fixture",1,now+60000)
            pin=NativePin(port,template_sha256("fixture-template"))
            witness=inspect(os.getpid(),port,model)
            owner=OwnerAttest(target,p,pin,model,witness,lambda *_:True)
            native=NativeTransport(pin,target,p,owner)
            db=root/"slots.db"
            with sqlite3.connect(db) as c:
                c.execute("CREATE TABLE resource_grant (id INTEGER PRIMARY KEY,runtime_id TEXT,generation INTEGER,capacity INTEGER,owner_receipt_sha256 TEXT,expires_at_ms INTEGER,status TEXT,clock_highwater_ms INTEGER)")
                c.execute("CREATE TABLE resource_slot (slot INTEGER PRIMARY KEY,fence_epoch INTEGER,token_sha256 TEXT,task_id TEXT,claim_id TEXT,lease_expires_at_ms INTEGER)")
                c.execute("INSERT INTO resource_grant VALUES(1,'test-runtime',1,1,?,?,'active',?)",("a"*64,now+60000,now))
                c.execute("INSERT INTO resource_slot VALUES(0,0,NULL,NULL,NULL,0)")
            db.chmod(0o600)
            ledger=FencedSlotLedger(db,runtime_id="test-runtime",generation=1,capacity=1,owner_receipt_sha256="a"*64)
            broker=HeavySlotBroker(ledger,root,p,target,lambda t,q:owner(t,q,pin),native,
                                   resource_guard=lambda _target,_profile:True)
            contract=Contract("Inspect synthetic evidence",(Requirement("read","read","fixture","check","alpha"),),("deploy",))
            assignments=(Assignment("read","verification",("read",),("e",),256),)
            evidence=(Evidence("e","fixture","source-receipt",("read",),"alpha",hashlib.sha256(b"alpha").hexdigest(),now),)
            def review(c,r,a,answer,sha):
                return Review(c.fingerprint,r.requirement_id,a.task_id,sha,"review-receipt",answer=="alpha")
            def observe(c,d):
                t=int(time.time()*1000)
                return [Observation(c.fingerprint,"read","fixture","check","observation-receipt",t,"pass","alpha")],EffectAudit(c.fingerprint,"audit",t,(),True)
            store=DeliveryStore(root)
            read_principal,read_grant,read_binding="native-test","native-test","native-test"
            read_authority=lambda principal,grant,b,sha,read:read()
            if graph:
                from assistx.heavy_agent_graph_workflow import run_graph_workflow
                from assistx.heavy_agent_graph_context import ProjectionBinding
                from assistx.lfm3_sensorgraph_evidence import TraceEvidence,TraceGrant,PagePin,digest
                from test_lfm3_sensorgraph_evidence import page
                graph_page=page(0,1,False)
                g=TraceGrant("p","r","archive","trace-1",50,(PagePin("",digest(graph_page),1),),now-100,now+60000)
                contract=Contract("Read the historical projection and return alpha.",
                    (Requirement("read","read","archive","sensorgraph_pinned_projection",g.fingerprint),),("deploy",))
                assignments=(Assignment("read","verification",("read",),(),256),)
                binding=ProjectionBinding(contract.fingerprint,"read","read",g.fingerprint,now-200)
                def observe(c,d):
                    t=int(time.time()*1000)
                    return [Observation(c.fingerprint,"read","archive","sensorgraph_pinned_projection",
                        "observation-receipt",t,"pass",g.fingerprint)],EffectAudit(c.fingerprint,"audit",t,(),True)
                graph_source=TraceEvidence(authorize=lambda *_:True,read_slice=lambda *a,**kw:graph_page)
                graph_authority_lock=RLock()
                def graph_authorize(principal,grant,b):
                    with graph_authority_lock:
                        return (principal,grant,b)==("p",g,binding)
                def graph_publish(principal,grant,b,bundle,delivery_store):
                    with graph_authority_lock:
                        if graph_authorize(principal,grant,b) is not True:
                            raise PermissionError("graph delivery grant unavailable")
                        return delivery_store.put(bundle)
                def graph_read(principal,grant,b,sha,read):
                    with graph_authority_lock:
                        if graph_authorize(principal,grant,b) is not True:
                            raise PermissionError("graph delivery grant unavailable")
                        return read()
                read_principal,read_grant,read_binding="p",g,binding
                read_authority=graph_read
            def workflow():
                if graph:
                    return run_graph_workflow(contract,assignments[0],"p",g,binding,
                        authorize=graph_authorize,publish_if_authorized=graph_publish,
                        retrieve=graph_source.retrieve,profiles=[p],count_tokens=native.count_tokens,
                        broker=broker,review=review,observe=observe,store=store,
                        vram_bytes=4096,reserve_bytes=1024,seconds=30)
                return run_workflow(contract,assignments,evidence,[p],native.count_tokens,broker,
                    review,observe,store,parallel=1,vram_bytes=4096,reserve_bytes=1024,seconds=30)
            r=workflow()
            assert r["status"]=="verified" and not r["admission_granted"]
            assert store.page(r["delivery"]["bundle_sha256"],contract.fingerprint,"read",
                principal=read_principal,grant=read_grant,binding=read_binding,
                read_if_authorized=read_authority)["text"]=="alpha"
            assert len(requests)==1 and not list(root.glob("*.inflight"))
            if graph:
                payload=json.loads(bytes(requests[0]["prompt"]).decode().split("\n",1)[1])
                assert len(payload["evidence_data"])==2
                assert all(e["evidence_kind"]=="recorded_graph_projection" for e in payload["evidence_data"])
            assert hashlib.sha256(bytes(requests[0]["prompt"])).hexdigest()==r["execution"]["contexts"][0]["prompt_sha256"]
            fault[0]=True
            assert workflow()["status"]=="hold"
            assert len(requests)==2 and len(list(root.glob("*.inflight")))==1
            assert workflow()["status"]=="hold" and len(requests)==2
    finally:
        server.shutdown();server.server_close();thread.join(timeout=5)
