import json,threading,time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import pytest
from assistx.heavy_native_transport import NativeLoopbackTransport
from assistx.lfm3_agent_canary import ToolUnavailable

@pytest.fixture
def server():
    state={'mode':'ok','calls':[]}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_):pass
        def do_GET(self):self.handle_request()
        def do_POST(self):self.handle_request()
        def handle_request(self):
            raw=self.rfile.read(int(self.headers.get('Content-Length','0')))
            state['calls'].append((self.command,self.path,raw,self.headers.get('Authorization')))
            mode=state['mode']
            if mode=='redirect':
                self.send_response(302);self.send_header('Location','/unapproved');self.end_headers();return
            if mode=='slow':time.sleep(.3)
            payload={'ok':True} if self.command=='POST' else [{'id':0}]
            data=json.dumps(payload).encode()
            if mode=='duplicate':data=b'{"a":1,"a":2}'
            if mode=='large':data=b' '*2048
            if mode=='nonfinite':data=b'{"a":NaN}'
            self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers()
            try:self.wfile.write(data)
            except OSError:pass
    httpd=ThreadingHTTPServer(('127.0.0.1',0),Handler);t=threading.Thread(target=httpd.serve_forever,daemon=True);t.start()
    try:yield httpd.server_port,state
    finally:httpd.shutdown();httpd.server_close();t.join()

def test_fixed_routes_identity_and_no_proxy(server,monkeypatch):
    port,state=server;monkeypatch.setenv('HTTP_PROXY','http://127.0.0.1:1');monkeypatch.setenv('NO_PROXY','')
    t=NativeLoopbackTransport(port=port,owner_ready=lambda:True,api_key='test-owner-key')
    assert t('GET','/slots',None,2)==[{'id':0}]
    assert t('POST','/v1/chat/completions/input_tokens',{'model':'ornith'},2)=={'ok':True}
    assert state['calls'][-1][3]=='Bearer test-owner-key'
    with pytest.raises(ToolUnavailable):t('GET','/slots?anything=1',None,2)
    with pytest.raises(ToolUnavailable):t('POST','http://localhost:9',{},2)
    assert len(state['calls'])==2

@pytest.mark.parametrize('mode',['redirect','duplicate','large','nonfinite'])
def test_rejects_untrusted_response_without_retry(server,mode):
    port,state=server;state['mode']=mode;t=NativeLoopbackTransport(port=port,owner_ready=lambda:True,max_response_bytes=1024)
    with pytest.raises(ToolUnavailable):t('POST','/v1/chat/completions',{},2)
    assert len(state['calls'])==1

def test_total_deadline_and_owner_revocation(server):
    port,state=server;state['mode']='slow';t=NativeLoopbackTransport(port=port,owner_ready=lambda:True)
    with pytest.raises(ToolUnavailable,match='timeout'):t('GET','/slots',None,.12)
    state['mode']='ok';checks=iter([True,False]);t=NativeLoopbackTransport(port=port,owner_ready=lambda:next(checks))
    with pytest.raises(ToolUnavailable,match='identity_mismatch'):t('GET','/slots',None,2)
    t=NativeLoopbackTransport(port=port,owner_ready=lambda:False)
    count=len(state['calls'])
    with pytest.raises(ToolUnavailable,match='identity_mismatch'):t('GET','/slots',None,2)
    assert len(state['calls'])==count
