"""Synthetic independently held signing key; no production credentials."""
import base64
import hashlib
import json
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, APIRouter
from fastapi.testclient import TestClient
from assistx import mobile_agent_routes as mobile
from assistx.mobile_gateway_owner import MobileGatewayOwnerMiddleware, _DOMAIN
from assistx.neo4j_client import Neo4jClient
from test_owner_authority_contract import MemoryStore
from test_mobile_runtime_catalog import _projection

LOGIN = 'fixture@example.invalid'
OTHER = 'other@example.invalid'
RID = 'kmr:' + 'a'*32
PATH = '/api/v1/model/requests'


def encode(b):
    return base64.urlsafe_b64encode(b).rstrip(b'=').decode()


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    import assistx.neo4j_client as module
    key = Ed25519PrivateKey.generate()
    pub = key.public_key()
    path = tmp_path/'gateway-public.pem'
    path.write_bytes(pub.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    path.chmod(0o600)
    for k,v in {
        'KIPNERTER_OWNER_ASSERTION_PUBLIC_KEY_FILE':str(path),
        'KIPNERTER_OWNER_ASSERTION_PUBLIC_KEY_SHA256':hashlib.sha256(pub.public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)).hexdigest(),
        'KIPNERTER_OWNER_ASSERTION_ISSUER':'fixture-gateway',
        'KIPNERTER_OWNER_ASSERTION_AUDIENCE':'fixture-api',
        'KIPNERTER_MOBILE_STAGING_ENABLED':'true',
        'ASSISTX_REQUIRE_OWNER_BINDING':'true',
        'TRUSTED_AUTH_HEADER':'Tailscale-User-Login',
        'KIPNERTER_TAILNET_ALLOWED_LOGINS':LOGIN+','+OTHER,
        'KIPNERTER_EVIDENCE_PROXY_PEERS':'127.0.0.1',
        'KIPNERTER_MOBILE_MODEL_HANDLE_SECRET':'synthetic-test-only',
    }.items(): monkeypatch.setenv(k,v)
    p=_projection();p['expires_at_ms']=9_999_999_999_999
    monkeypatch.setattr(mobile,'_current_runtime_projection',lambda:p)
    notes=[];monkeypatch.setattr(module,'notify_task_created',lambda **kw:notes.append(kw))
    store=MemoryStore();neo=Neo4jClient.__new__(Neo4jClient);neo._session=store.session
    app=FastAPI();r=APIRouter()
    mobile.register_mobile_agent_routes(r,lambda *_:LOGIN,fleet_evidence_factory=lambda:neo)
    app.include_router(r);app.add_middleware(MobileGatewayOwnerMiddleware)
    @app.get('/unrelated')
    def unrelated():return {'ok':True}
    def client(peer='127.0.0.1'):
        async def wrapper(scope,receive,send):
            if scope['type']=='http':
                # Even a preexisting state marker must not bypass verification.
                scope={**scope,'client':(peer,50000),'state':{'verified_owner':{'authenticated':True,'owner_issuer':'fixture-gateway','owner_subject':LOGIN}}}
            await app(scope,receive,send)
        return TestClient(wrapper)
    body=json.dumps({'request_id':RID,'model_handle':mobile._mobile_model_handle(p['providers'][0]['models'][0]),'messages':[{'role':'user','content':'synthetic'}],'stream':False}).encode()
    def signed(method,target,data,*,changes=None,signer=key,login=LOGIN):
        now=int(time.time());c={'aud':'fixture-api','owner_issuer':'fixture-gateway','owner_subject':login,'method':method,'path':target,'body_sha256':hashlib.sha256(data).hexdigest(),'iat':now,'exp':now+20}
        c.update(changes or {})
        raw=json.dumps(c,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()
        return {'Tailscale-User-Login':login,'X-Kipnerter-Owner-Assertion':encode(raw)+'.'+encode(signer.sign(_DOMAIN+raw)),'Content-Type':'application/json'}
    return client,body,signed,store,notes,path


def test_signed_gateway_stages_and_reads_exact_request(gateway):
    client,body,signed,store,notes,_=gateway;c=client()
    h=signed('POST',PATH,body)
    r=c.post(PATH,content=body,headers=h);assert r.status_code==202,r.text
    assert r.json()['state']=='staged' and r.json()['execution_authorized'] is False
    assert c.post(PATH,content=body,headers=h).status_code==202
    assert store.writes==1 and notes==[]
    target=PATH+'/'+RID
    assert c.get(target,headers=signed('GET',target,b'')).status_code==200
    assert c.get(target,headers=signed('GET',target,b'',login=OTHER)).status_code==404
    assert c.get('/unrelated').json()=={'ok':True}


@pytest.mark.parametrize('case',['missing','wrong_key','changed_body','wrong_method','wrong_path','wrong_owner','wrong_issuer','wrong_audience','expired','future','long_lived','wrong_peer','query','duplicate','bad_pin','writable_key','symlink_key','disabled','strict_disabled','oversized'])
def test_gateway_assertion_fails_closed(gateway,monkeypatch,case):
    client,body,signed,store,notes,path=gateway;c=client();target=PATH
    changes={};now=int(time.time());signer=None
    if case=='wrong_key':signer=Ed25519PrivateKey.generate()
    if case=='wrong_method':changes['method']='GET'
    if case=='wrong_path':changes['path']=PATH+'/other'
    if case=='wrong_owner':changes['owner_subject']=OTHER
    if case=='wrong_issuer':changes['owner_issuer']='other'
    if case=='wrong_audience':changes['aud']='other'
    if case=='expired':changes.update(iat=now-20,exp=now-1)
    if case=='future':changes.update(iat=now+10,exp=now+20)
    if case=='long_lived':changes.update(exp=now+300)
    if case=='wrong_peer':c=client('127.0.0.2')
    if case=='query':target+='?extra=true'
    if case=='bad_pin':monkeypatch.setenv('KIPNERTER_OWNER_ASSERTION_PUBLIC_KEY_SHA256','0'*64)
    if case=='writable_key':path.chmod(0o666)
    if case=='symlink_key':
        link=path.with_suffix('.link');link.symlink_to(path);monkeypatch.setenv('KIPNERTER_OWNER_ASSERTION_PUBLIC_KEY_FILE',str(link))
    if case=='disabled':monkeypatch.delenv('KIPNERTER_MOBILE_STAGING_ENABLED')
    if case=='strict_disabled':monkeypatch.setenv('ASSISTX_REQUIRE_OWNER_BINDING','false')
    if case=='oversized':body=b'x'*(2*1024*1024+1)
    h=signed('POST',PATH,body,changes=changes,**({'signer':signer} if signer else {}))
    if case=='missing':h.pop('X-Kipnerter-Owner-Assertion')
    if case=='changed_body':body+=b' '
    if case=='duplicate':h=list(h.items())+[('X-Kipnerter-Owner-Assertion','duplicate')]
    r=c.post(target,headers=h,content=body)
    assert r.status_code==(503 if case in {'disabled','strict_disabled'} else 403),r.text
    assert store.writes==0 and notes==[]
    assert 'synthetic' not in r.text
