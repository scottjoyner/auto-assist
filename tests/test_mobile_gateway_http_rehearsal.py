"""Real HTTP/Unix integration; synthetic identities and task store only."""
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time

import uvicorn
from fastapi import APIRouter, FastAPI
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from assistx import mobile_agent_routes as mobile
from assistx import neo4j_client as module
from assistx import mobile_unix_gateway_signer as signer_module
from assistx.mobile_gateway_owner import MobileGatewayOwnerMiddleware
from assistx.mobile_unix_gateway_listener import PrivateUnixGatewayListener
from assistx.mobile_unix_gateway_signer import MobileUnixGatewaySigner, UnixIngressPeer
from assistx.neo4j_client import Neo4jClient
from test_owner_authority_contract import MemoryStore
from test_mobile_runtime_catalog import _projection

LOGIN = 'fixture@example.invalid'
RID = 'kmr:' + 'a'*32
PATH = '/api/v1/model/requests'


def test_listener_to_real_http_to_owner_scoped_staging(monkeypatch, tmp_path):
    root = tmp_path/'private'; root.mkdir(mode=0o700)
    key = Ed25519PrivateKey.generate(); pub = key.public_key()
    pem = root/'public.pem'
    pem.write_bytes(pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    pem.chmod(0o600)
    config = dict(KIPNERTER_OWNER_ASSERTION_PUBLIC_KEY_FILE=str(pem),
        KIPNERTER_OWNER_ASSERTION_ISSUER='fixture',KIPNERTER_OWNER_ASSERTION_AUDIENCE='fixture-api',
        KIPNERTER_MOBILE_STAGING_ENABLED='true',ASSISTX_REQUIRE_OWNER_BINDING='true',
        TRUSTED_AUTH_HEADER='Tailscale-User-Login',KIPNERTER_TAILNET_ALLOWED_LOGINS=LOGIN,
        KIPNERTER_EVIDENCE_PROXY_PEERS='127.0.0.1',KIPNERTER_MOBILE_MODEL_HANDLE_SECRET='synthetic-only')
    # Generated public-key fingerprint, not a credential literal.
    config["KIPNERTER_OWNER_ASSERTION_PUBLIC_KEY_SHA256"] = hashlib.sha256(
        pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).hexdigest()
    for k,v in config.items(): monkeypatch.setenv(k,v)
    projection = _projection(); projection['expires_at_ms'] = 9_999_999_999_999
    monkeypatch.setattr(mobile,'_current_runtime_projection',lambda:projection)
    notices=[]; monkeypatch.setattr(module,'notify_task_created',lambda **kw:notices.append(kw))
    store=MemoryStore(); neo=Neo4jClient.__new__(Neo4jClient); neo._session=store.session
    app=FastAPI(); router=APIRouter()
    mobile.register_mobile_agent_routes(router,lambda *_:LOGIN,fleet_evidence_factory=lambda:neo)
    app.include_router(router); app.add_middleware(MobileGatewayOwnerMiddleware)
    # A real isolated loopback socket, never production port 8000.
    backend_socket=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
    backend_socket.bind(('127.0.0.1',0));backend_socket.listen(8)
    port=backend_socket.getsockname()[1]
    real_connection=http.client.HTTPConnection
    def isolated_connection(host,requested_port,timeout):
        assert (host,requested_port,timeout)==('127.0.0.1',8000,5)
        return real_connection(host,port,timeout=timeout)
    monkeypatch.setattr(signer_module.http.client,'HTTPConnection',isolated_connection)
    server=uvicorn.Server(uvicorn.Config(app,access_log=False,log_level='error',proxy_headers=False))
    thread=threading.Thread(target=lambda:server.run(sockets=[backend_socket]),daemon=True); thread.start()
    child=None; listener=None
    try:
        deadline=time.monotonic()+5
        while not server.started and time.monotonic()<deadline:time.sleep(.02)
        assert server.started
        payload=json.dumps({'request_id':RID,'model_handle':mobile._mobile_model_handle(projection['providers'][0]['models'][0]),'messages':[{'role':'user','content':'synthetic isolated rehearsal'}],'max_tokens':32,'stream':False}).encode()
        client_code=r'''import socket,sys,time,os,json
addr=sys.argv[1];body=sys.stdin.buffer.read();path='/api/v1/model/requests';rid=json.loads(body)['request_id']
for _ in range(100):
 if os.path.exists(addr):break
 time.sleep(.05)
for method,target,data in [('POST',path,body),('POST',path,body),('GET',path+'/'+rid,b'')]:
 with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
  s.settimeout(8);s.connect(addr);s.sendall((f'{method} {target} HTTP/1.1\r\nHost: fixture\r\nTailscale-User-Login: fixture@example.invalid\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n').encode()+data);s.shutdown(socket.SHUT_WR);chunks=[]
  while True:
   x=s.recv(4096)
   if not x:break
   chunks.append(x)
  hdr,raw=b''.join(chunks).split(b'\r\n\r\n',1);code=int(hdr.split()[1]);result=json.loads(raw);assert code==(202 if method=='POST' else 200),code;assert result['state']=='staged' and result['request_id']==rid and result['execution_authorized'] is False;print(method,code,'staged',flush=True)
'''
        sock=root/'gateway.sock';child=subprocess.Popen([sys.executable,'-c',client_code,str(sock)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        child.stdin.write(payload);child.stdin.close();child.stdin=None
        signer=MobileUnixGatewaySigner(key=key,ingress=UnixIngressPeer(child.pid,os.getuid(),os.getgid()),allowed_logins=frozenset({LOGIN}),issuer='fixture',audience='fixture-api')
        listener=PrivateUnixGatewayListener(path=sock,signer=signer)
        for _ in range(3):listener.serve_once(accept_timeout=8)
        out,err=child.communicate(timeout=8)
        assert child.returncode==0,err.decode()[:300]
        assert out.decode().splitlines()==['POST 202 staged','POST 202 staged','GET 200 staged']
        assert store.writes==1 and notices==[]
    finally:
        if listener:listener.close()
        if child and child.poll() is None:child.kill();child.wait(timeout=5)
        server.should_exit=True;thread.join(timeout=5);backend_socket.close()
