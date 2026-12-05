import hashlib,json,threading,time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from types import SimpleNamespace
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from assistx.core_endpoint_harnesses import CORE_HARNESSES,resolve_projected_endpoint
from assistx.core_native_transport import NativeEndpointPin,CoreNativeTransport,canonical,_DOMAIN
from assistx.core_physical_broker import CoreBrokerHold
from test_core_physical_broker import rig,occupied

@pytest.fixture
def http_native(rig):
    requests=[]; state={"mode":"normal"}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            wire=self.rfile.read(int(self.headers["Content-Length"]))
            doc=json.loads(wire)
            requests.append((self.path,wire,self.headers.get("Authorization")))
            if state["mode"]=="redirect":
                self.send_response(307);self.send_header("Location","/different");self.end_headers();return
            response={"id":"chatcmpl-test","model":doc["model"],
                      "choices":[{"finish_reason":"stop","message":{"role":"assistant","content":'{"answer":"qualified synthetic result"}'}}],
                      "usage":{"prompt_tokens":100,"completion_tokens":9,"total_tokens":109,"completion_tokens_details":{"reasoning_tokens":3}}}
            if state["mode"]=="bad_usage":response["usage"]["total_tokens"]=112
            if state["mode"]=="wrong_model":response["model"]="other"
            raw=canonical(response)
            self.send_response(200);self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
    owner=Ed25519PrivateKey.generate()
    aliases=rig.claims["allowed_model_aliases"]
    pins={}
    for a in aliases:
        ep=resolve_projected_endpoint(rig.projection,a)
        pins[a]=NativeEndpointPin(a,ep.runtime_id,ep.model_instance_id,ep.artifact_fingerprint,
            f"http://127.0.0.1:{server.server_port}/v1",True)
    phases=[]
    def attest(pin,body,deadline):
        phases.append(body["phase"])
        if state["mode"]=="wrong_attestation" and body["phase"]=="terminal":
            body={**body,"execution_quiescent":False}
        if state["mode"]=="mutate_preflight" and body["phase"]=="before":
            body["exclusive_runtime"]=False
        if state["mode"]=="mutate_nested" and body["phase"]=="before":
            body["slot"]["epoch"]+=1
        if state["mode"]=="mutate_terminal" and body["phase"]=="terminal":
            body["execution_quiescent"]=False
        return body,owner.sign(_DOMAIN+canonical(body))
    transport=CoreNativeTransport(pins=pins,owner_key=owner.public_key(),attest=attest,
                                 credential=lambda _: "synthetic-test-token")
    rig.broker.upstream=transport
    try:yield SimpleNamespace(state=state,requests=requests,phases=phases,transport=transport,pins=pins)
    finally:server.shutdown();server.server_close();worker.join()

@pytest.mark.parametrize("rig",[(a,) for a in CORE_HARNESSES],indirect=True)
def test_all_core_endpoints_real_http_synthetic_owner(rig,http_native):
    alias=rig.claims["allowed_model_aliases"][0]
    result=rig.invoke(alias,max_tokens=min(512,CORE_HARNESSES[alias].output_ceiling))
    assert result["model"]==CORE_HARNESSES[alias].provider_model
    assert http_native.phases==["before","terminal"]
    assert len(http_native.requests)==1 and http_native.requests[0][0]=="/v1/chat/completions"
    assert http_native.requests[0][2]=="Bearer synthetic-test-token"
    assert not occupied(rig)

@pytest.mark.parametrize("mode",["redirect","bad_usage","wrong_model","wrong_attestation"])
def test_ambiguous_native_response_holds_slot(rig,http_native,mode):
    http_native.state["mode"]=mode
    with pytest.raises(Exception):rig.invoke()
    assert len(http_native.requests)==1
    assert occupied(rig)

def test_preflight_mismatch_never_sends(rig,http_native):
    http_native.transport.attest=lambda *args: ({},b"x"*64)
    with pytest.raises(CoreBrokerHold):rig.invoke()
    assert not http_native.requests

@pytest.mark.parametrize("url",["http://192.168.1.1:80/v1","http://127.0.0.1:1023/v1","http://8.8.8.8:1234/v1","http://localhost:1234/v1","http://user@127.0.0.1:1234/v1","http://127.0.0.1:1234/v1?x=y","http://127.0.0.1:1234/v1#fragment","http://127.0.0.1:1234/other"])
def test_invalid_endpoint_pin_rejected(http_native,url):
    pin=next(iter(http_native.pins.values()))
    with pytest.raises(CoreBrokerHold):replace(pin,base_url=url)

@pytest.mark.parametrize("mode,requests",[("mutate_preflight",0),("mutate_nested",0),("mutate_terminal",1)])
def test_signed_in_place_attestation_mutation_is_rejected(rig,http_native,mode,requests):
    http_native.state["mode"]=mode
    with pytest.raises(CoreBrokerHold,match="native owner evidence mismatch"):
        rig.invoke()
    assert len(http_native.requests)==requests
    assert occupied(rig)
