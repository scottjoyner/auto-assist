import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from assistx.mobile_gateway_owner import _verify
from assistx.mobile_unix_gateway_signer import MobileUnixGatewaySigner, UnixIngressPeer, GatewayDenied
from assistx.mobile_unix_gateway_listener import PrivateUnixGatewayListener

LOGIN='fixture@example.invalid'
PATH='/api/v1/model/requests'
BODY=b'{"request_id":"kmr:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}'

@pytest.fixture
def listener(tmp_path,monkeypatch):
    root=tmp_path/'private';root.mkdir(mode=0o700)
    key=Ed25519PrivateKey.generate()
    monkeypatch.setenv('KIPNERTER_OWNER_ASSERTION_ISSUER','fixture')
    monkeypatch.setenv('KIPNERTER_OWNER_ASSERTION_AUDIENCE','fixture-api')
    signer=MobileUnixGatewaySigner(key=key,ingress=UnixIngressPeer(os.getpid(),os.getuid(),os.getgid()),allowed_logins=frozenset({LOGIN}),issuer='fixture',audience='fixture-api')
    calls=[]
    def forward(connection,*,method,path,headers,body):
        out=signer.forward_headers(connection,method=method,path=path,headers=headers,body=body)
        assert _verify(out['X-Kipnerter-Owner-Assertion'],key=key.public_key(),login=LOGIN,method=method,path=path,body=body,now=int(time.time()))['authenticated']
        calls.append((method,path,hashlib.sha256(body).hexdigest()))
        return 202,b'{"fixture":true}'
    monkeypatch.setattr(signer,'forward',forward)
    instance=PrivateUnixGatewayListener(path=root/'gateway.sock',signer=signer)
    try:yield instance,calls
    finally:instance.close()


def raw_request(extra=b'',target=PATH.encode(),body=BODY,length=None):
    size=str(len(body) if length is None else length).encode()
    return b'POST '+target+b' HTTP/1.1\r\nHost: fixture\r\nTailscale-User-Login: '+LOGIN.encode()+b'\r\nContent-Type: application/json\r\nContent-Length: '+size+b'\r\n'+extra+b'\r\n'+body


def exchange(instance,request):
    worker=threading.Thread(target=instance.serve_once);worker.start()
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as c:
        c.settimeout(8);c.connect(str(instance.path));c.sendall(request);c.shutdown(socket.SHUT_WR)
        result=b''
        while True:
            try:chunk=c.recv(4096)
            except ConnectionResetError:break
            if not chunk:break
            result+=chunk
    worker.join(timeout=9);assert not worker.is_alive()
    return result


def test_real_http_unix_exchange(listener):
    instance,calls=listener
    assert exchange(instance,raw_request()).startswith(b'HTTP/1.1 202')
    assert calls==[('POST',PATH,hashlib.sha256(BODY).hexdigest())]
    assert instance.path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('kind',['duplicate','chunked','expect','upgrade','query','encoded','large','pipeline','truncated','folded'])
def test_http_ambiguity_rejected(listener,kind):
    instance,calls=listener
    extra={'duplicate':b'Content-Length: 1\r\n','chunked':b'Transfer-Encoding: chunked\r\n','expect':b'Expect: 100-continue\r\n','upgrade':b'Upgrade: websocket\r\n','folded':b' bad: value\r\n'}.get(kind,b'')
    target=PATH.encode()+({'query':b'?x=1','encoded':b'%2f'}.get(kind,b''))
    body=BODY+(b'GET / HTTP/1.1\r\n\r\n' if kind=='pipeline' else b'')
    length=2097153 if kind=='large' else len(BODY)+1 if kind=='truncated' else len(BODY)
    assert exchange(instance,raw_request(extra,target,body,length)).startswith(b'HTTP/1.1 403')
    assert calls==[]


def test_distinct_process_cannot_reach_signer(listener):
    instance,calls=listener;worker=threading.Thread(target=instance.serve_once);worker.start()
    code='import socket,sys; s=socket.socket(socket.AF_UNIX);s.connect(sys.argv[1]); print(s.recv(4096).split(b"\\r\\n")[0].decode())'
    result=subprocess.run([sys.executable,'-c',code,str(instance.path)],capture_output=True,text=True,timeout=8)
    worker.join(timeout=8);assert not worker.is_alive()
    assert '403' in result.stdout and calls==[]


def test_existing_socket_never_replaced(listener):
    instance,_=listener
    inode=instance.path.stat().st_ino
    with pytest.raises(OSError):PrivateUnixGatewayListener(path=instance.path,signer=instance.signer)
    assert instance.path.stat().st_ino==inode


def test_exited_ingress_fails_closed_before_request_read(tmp_path):
    root=tmp_path/'private';root.mkdir(mode=0o700)
    child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])
    signer=MobileUnixGatewaySigner(key=Ed25519PrivateKey.generate(),ingress=UnixIngressPeer(child.pid,os.getuid(),os.getgid()),allowed_logins=frozenset({LOGIN}),issuer='fixture',audience='fixture-api')
    try:
        instance=PrivateUnixGatewayListener(path=root/'gateway.sock',signer=signer)
        try:
            child.terminate();child.wait(timeout=5)
            a,b=socket.socketpair(socket.AF_UNIX,socket.SOCK_STREAM)
            with a,b:
                with pytest.raises(GatewayDenied,match='pinned ingress process exited'):
                    instance._verify_live_peer(a)
        finally:instance.close()
    finally:
        if child.poll() is None:child.kill();child.wait(timeout=5)


def test_nonprivate_parent_rejected(tmp_path,listener):
    instance,_=listener
    parent=tmp_path/'public';parent.mkdir(mode=0o755)
    with pytest.raises(GatewayDenied):PrivateUnixGatewayListener(path=parent/'gateway.sock',signer=instance.signer)
    assert not (parent/'gateway.sock').exists()
