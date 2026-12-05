import base64
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from assistx.tool_handoff_http import PATH, build_tool_handoff_router
from assistx.tool_proposal_custody import SCHEMA, ToolProposal, ToolProposalCustody, _json as canonical, _hash as digest
from assistx.tool_proposal_handoff import SignedProposalHandoff, ToolProposalHandoff

SECRET = 'synthetic-handoff-service-credential'
HEADERS = {'Authorization': 'Bearer ' + SECRET, 'Content-Type': 'application/json'}


@pytest.fixture
def lab(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / 'custody.db'
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO custody VALUES(1,'lab',0)")
    path.chmod(0o600)
    key, reviewer = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    claims = dict(task_id='task', claim_id='claim', agent_id='agent', owner_issuer='issuer',
        owner_subject='owner', projection_generation=1, scopes=['inference'],
        allowed_tools=['read_trace'], exp=int(time.time())+120)
    state = dict(claims, active=True, lease_expires_at_ts=claims['exp']*1000,
        projection_expires_at_ts=claims['exp']*1000)
    tool = {'type':'function','function':{'name':'read_trace','parameters':{'type':'object'}}}
    response = {'choices':[{'finish_reason':'tool_calls','message':{'role':'assistant','tool_calls':[
        {'id':'call1','type':'function','function':{'name':'read_trace','arguments':'{"limit":2}'}}]}}]}
    token = 'synthetic-executor-token'
    raw = canonical(response)
    proposal = ToolProposal('r1','task','claim','issuer','owner',1,'a'*64,digest(raw),
        'call1','read_trace',b'{"limit":2}',digest(canonical(tool)))
    now = int(time.time()*1000)
    handoff = SignedProposalHandoff('lab','gateway',proposal.digest,digest(token.encode()),now,now+30000,b'')
    signature = key.sign(handoff.message())
    proposal_fields = asdict(proposal)
    proposal_fields['arguments_json'] = proposal.arguments_json.decode()
    handoff_fields = asdict(handoff)
    del handoff_fields['signature']
    def b64(raw):
        return base64.b64encode(raw).decode('ascii')
    wire = dict(proposal_b64=b64(canonical(proposal_fields)), handoff_b64=b64(canonical(handoff_fields)),
        signature_b64=b64(signature), response_b64=b64(raw), executor_token=token)
    custody = ToolProposalCustody(path,'lab',reviewer.public_key())
    def consumed(proposal, verified):
        assert proposal.inference_request_id == 'r1' and verified == claims
    receiver = ToolProposalHandoff(custody, producer_id='gateway', producer_key=key.public_key(),
        approved_schema_digests={'read_trace':digest(canonical(tool))}, verify_executor=lambda _: claims,
        read_claim=lambda _: dict(state), assert_consumed=consumed)
    app = FastAPI()
    app.include_router(build_tool_handoff_router(receiver, service_token=SECRET))
    return TestClient(app), wire, path, state


def count(path):
    with sqlite3.connect(path) as conn:
        return conn.execute('SELECT COUNT(*) FROM proposals').fetchone()[0]


def test_real_signed_roundtrip_and_replay(lab):
    client, wire, path, _ = lab
    r = client.post(PATH, content=canonical(wire), headers=HEADERS)
    assert r.status_code == 200 and r.json()['execution_authorized'] is False
    assert r.json()['status'] == 'recorded'
    assert client.post(PATH, content=canonical(wire), headers=HEADERS).status_code == 503
    assert count(path) == 1


def test_auth_before_body_parse(lab):
    client, _, path, _ = lab
    r = client.post(PATH, content=b'bad private data', headers={'Content-Type':'application/json'})
    assert r.status_code == 401 and 'private' not in r.text and count(path) == 0


@pytest.mark.parametrize('change', [dict(signature_b64='!'), dict(extra=1), dict(executor_token='bad token'),
    dict(response_b64='YQ'), dict(handoff_b64='e30=')])
def test_invalid_wire_redacted(lab, change):
    client, wire, path, _ = lab
    r = client.post(PATH, content=canonical(wire|change), headers=HEADERS)
    assert r.status_code == 422 and r.json() == {'detail':'invalid_handoff_envelope'}
    assert count(path) == 0


def test_duplicate_json_key(lab):
    client, wire, path, _ = lab
    raw = canonical(wire)[:-1]+b',"executor_token":"duplicate"}'
    assert client.post(PATH, content=raw, headers=HEADERS).status_code == 422
    assert count(path) == 0


def test_encoding_and_size_limits(lab, monkeypatch):
    client, wire, path, _ = lab
    assert client.post(PATH, content=canonical(wire), headers=HEADERS|{'Content-Encoding':'gzip'}).status_code == 415
    monkeypatch.setattr('assistx.tool_handoff_http.MAX_WIRE', 16)
    assert client.post(PATH, content=canonical(wire), headers=HEADERS).status_code == 413
    assert count(path) == 0


def test_revoked_claim_holds(lab):
    client, wire, path, state = lab
    state['active'] = False
    assert client.post(PATH, content=canonical(wire), headers=HEADERS).status_code == 503
    assert count(path) == 0


def test_concurrent_http_deliveries(lab):
    client, wire, path, _ = lab
    def one(_):
        return client.post(PATH, content=canonical(wire), headers=HEADERS).status_code
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(one, range(12)))
    assert results.count(200) == 1 and results.count(503) == 11 and count(path) == 1
