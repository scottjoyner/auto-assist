import os
import socket
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from assistx.mobile_unix_gateway_signer import GatewayDenied, MobileUnixGatewaySigner, UnixIngressPeer, load_private_key
from assistx.mobile_gateway_owner import _verify

LOGIN = 'fixture@example.invalid'
PATH = '/api/v1/model/requests'

@pytest.fixture
def signer(monkeypatch):
    monkeypatch.setenv('KIPNERTER_OWNER_ASSERTION_ISSUER','test-gateway')
    monkeypatch.setenv('KIPNERTER_OWNER_ASSERTION_AUDIENCE','test-api')
    key=Ed25519PrivateKey.generate()
    gateway=MobileUnixGatewaySigner(key=key,ingress=UnixIngressPeer(os.getpid(),os.getuid(),os.getgid()),allowed_logins=frozenset({LOGIN}),issuer='test-gateway',audience='test-api')
    return gateway,key


def test_real_unix_peer_produces_verifiable_assertion(signer):
    gateway,key=signer
    a,b=socket.socketpair(socket.AF_UNIX,socket.SOCK_STREAM)
    with a,b:
        body=b'{"synthetic":true}'
        headers=gateway.forward_headers(a,method='POST',path=PATH,headers=[('Tailscale-User-Login',LOGIN),('X-Forwarded-For','untrusted')],body=body)
        assert 'X-Forwarded-For' not in headers
        result=_verify(headers['X-Kipnerter-Owner-Assertion'],key=key.public_key(),login=LOGIN,method='POST',path=PATH,body=body,now=int(time.time()))
        assert result=={'owner_issuer':'test-gateway','owner_subject':LOGIN,'authenticated':True}
        with pytest.raises(Exception):_verify(headers['X-Kipnerter-Owner-Assertion'],key=key.public_key(),login=LOGIN,method='POST',path=PATH,body=b'other',now=int(time.time()))

@pytest.mark.parametrize('case',['wrong_process','tcp','wrong_login','duplicate','auth','assertion','internal','query','method','get_body','large'])
def test_signer_denies_untrusted_request(signer,case):
    gateway,key=signer
    a,b=socket.socketpair(socket.AF_UNIX,socket.SOCK_STREAM)
    with a,b:
        headers=[('Tailscale-User-Login',LOGIN)];method='POST';path=PATH;body=b'{}';conn=a
        if case=='wrong_process':gateway._ingress=UnixIngressPeer(os.getpid()+1,os.getuid(),os.getgid())
        if case=='wrong_login':headers=[('Tailscale-User-Login','other@example.invalid')]
        if case=='duplicate':headers+=headers
        if case=='auth':headers.append(('Authorization','synthetic'))
        if case=='assertion':headers.append(('X-Kipnerter-Owner-Assertion','synthetic'))
        if case=='internal':headers.append(('X-AssistX-Executor-Identity','synthetic'))
        if case=='query':path+='?x=1'
        if case=='method':method='PUT'
        if case=='get_body':method='GET';path+='/kmr:'+'a'*32
        if case=='large':body=b'x'*(2*1024*1024+1)
        if case=='tcp':
            with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as tcp:
                with pytest.raises(GatewayDenied):gateway.forward_headers(tcp,method=method,path=path,headers=headers,body=body)
        else:
            with pytest.raises(GatewayDenied):gateway.forward_headers(conn,method=method,path=path,headers=headers,body=body)


def test_private_key_custody(tmp_path):
    key=Ed25519PrivateKey.generate();p=tmp_path/'synthetic.pem'
    p.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()));p.chmod(0o600)
    assert isinstance(load_private_key(p),Ed25519PrivateKey)
    p.chmod(0o644)
    with pytest.raises(GatewayDenied):load_private_key(p)
    p.chmod(0o600);link=tmp_path/'link';link.symlink_to(p)
    with pytest.raises(OSError):load_private_key(link)


def test_distinct_same_uid_process_cannot_mint_assertion(signer,tmp_path):
    import subprocess,sys
    gateway,_=signer
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as server:
        address=str(tmp_path/'peer.sock');server.bind(address);server.listen(1);server.settimeout(5)
        child=subprocess.Popen([sys.executable,'-c','import socket,sys; s=socket.socket(socket.AF_UNIX);s.connect(sys.argv[1]);s.recv(1)',address])
        try:
            connection,_=server.accept()
            with connection:
                with pytest.raises(GatewayDenied):gateway.forward_headers(connection,method='POST',path=PATH,headers=[('Tailscale-User-Login',LOGIN)],body=b'{}')
        finally:
            child.wait(timeout=5)


@pytest.mark.parametrize('code',[200,202,422,302])
def test_fixed_backend_forwarding_redacts_and_never_redirects(signer,monkeypatch,code):
    import json
    import assistx.mobile_unix_gateway_signer as module
    gateway,_=signer;rid='kmr:'+'a'*32
    safe={'schema_version':1,'request_id':rid,'state':'staged','completion_verified':False,'execution_authorized':False}
    class Response:
        status=code
        def read(self,n):return json.dumps({**safe,'private':'raw secret diagnostic'}).encode()
    class Backend:
        def __init__(self,host,port,timeout):assert (host,port,timeout)==('127.0.0.1',8000,5)
        def request(self,method,path,body,headers):assert method=='POST' and path==PATH and 'X-Kipnerter-Owner-Assertion' in headers
        def getresponse(self):return Response()
        def close(self):pass
    monkeypatch.setattr(module.http.client,'HTTPConnection',Backend)
    a,b=socket.socketpair(socket.AF_UNIX,socket.SOCK_STREAM)
    with a,b:
        kwargs={'method':'POST','path':PATH,'headers':[('Tailscale-User-Login',LOGIN)],'body':json.dumps({'request_id':rid}).encode()}
        if code==302:
            with pytest.raises(GatewayDenied):gateway.forward(a,**kwargs)
        else:
            status,data=gateway.forward(a,**kwargs);assert status==code and b'raw secret' not in data
            if code in (200,202):assert json.loads(data)==safe
