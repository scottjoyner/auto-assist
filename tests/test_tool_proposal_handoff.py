import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.tool_proposal_custody import SCHEMA, ToolCustodyHold, ToolProposal, ToolProposalCustody, _hash, _json
from assistx.tool_proposal_handoff import SignedProposalHandoff, ToolProposalHandoff


@pytest.fixture
def lab(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / 'custody.db'
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO custody VALUES(1,'lab',0)")
    path.chmod(0o600)
    reviewer, producer = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    custody = ToolProposalCustody(path, 'lab', reviewer.public_key())
    response = _json({'choices': [{'finish_reason': 'tool_calls', 'message': {'role': 'assistant',
        'tool_calls': [{'id': 'call1', 'type': 'function', 'function': {'name': 'read_trace',
        'arguments': '{"limit":2}'}}]}}]})
    proposal = ToolProposal('inference1', 'task', 'claim', 'issuer', 'owner', 4, 'a'*64,
                            _hash(response), 'call1', 'read_trace', b'{"limit":2}', 'b'*64)
    now = int(time.time()*1000)
    token = 'synthetic-executor-token'
    claims = dict(task_id='task', claim_id='claim', agent_id='agent', owner_issuer='issuer',
                  owner_subject='owner', projection_generation=4, allowed_tools=['read_trace'],
                  scopes=['inference'], exp=now//1000+120)
    state = {**claims, 'active': True, 'lease_expires_at_ts': claims['exp']*1000,
             'projection_expires_at_ts': claims['exp']*1000}
    handoff = SignedProposalHandoff('lab', 'gateway', proposal.digest, _hash(token.encode()),
                                    now, now+30000, b'')
    def sign(value):
        return replace(value, signature=producer.sign(value.message()))
    handoff = sign(handoff)
    def verifier(raw):
        assert raw == token
        return dict(claims)
    def reader(task):
        assert task == 'task'
        return dict(state)
    def consumed(p, c):
        assert p == proposal and c == claims
    def service(**changes):
        return ToolProposalHandoff(custody, **(dict(producer_id='gateway', producer_key=producer.public_key(),
            approved_schema_digests={'read_trace': 'b'*64}, verify_executor=verifier,
            read_claim=reader, assert_consumed=consumed) | changes))
    return custody, proposal, handoff, token, response, claims, state, service, sign


def count(lab):
    with sqlite3.connect(lab[0].path) as conn:
        return conn.execute('SELECT COUNT(*) FROM proposals').fetchone()[0]


def record(lab, **changes):
    _, proposal, handoff, token, response, _, _, service, _ = lab
    return changes.pop('service', service()).record(**(dict(proposal=proposal, handoff=handoff,
        executor_token=token, response_bytes=response) | changes))


def test_signed_handoff_and_replay(lab):
    receipt = record(lab)
    assert receipt.proposal_sha256 == lab[1].digest and receipt.execution_authorized is False
    assert count(lab) == 1
    with pytest.raises(ToolCustodyHold):
        record(lab)
    assert count(lab) == 1


@pytest.mark.parametrize('change', [dict(producer_id='other'), dict(authority_id='other'),
    dict(executor_sha256='f'*64), dict(proposal_sha256='f'*64), dict(signature=b'x'*64),
    dict(expires_at_ms=1)])
def test_modified_handoff_denied(lab, change):
    with pytest.raises(ToolCustodyHold):
        record(lab, handoff=replace(lab[2], **change))
    assert count(lab) == 0


@pytest.mark.parametrize('change', [dict(owner_subject='other'), dict(agent_id='other'),
    dict(projection_generation=5), dict(active=False), dict(lease_expires_at_ts=1)])
def test_changed_live_authority(lab, change):
    lab[6].update(change)
    with pytest.raises(ToolCustodyHold):
        record(lab)
    assert count(lab) == 0


def test_missing_tool_scope(lab):
    lab[5]['allowed_tools'] = []
    with pytest.raises(ToolCustodyHold):
        record(lab)
    assert count(lab) == 0


def test_response_tamper(lab):
    with pytest.raises(ToolCustodyHold):
        record(lab, response_bytes=lab[4]+b' ')
    assert count(lab) == 0


def test_signed_but_wrong_call(lab):
    raw = lab[4].replace(b'read_trace', b'other_tool')
    proposal = replace(lab[1], response_sha256=_hash(raw))
    handoff = lab[8](replace(lab[2], proposal_sha256=proposal.digest))
    with pytest.raises(ToolCustodyHold, match='handoff_tool_response_invalid'):
        record(lab, proposal=proposal, handoff=handoff, response_bytes=raw)
    assert count(lab) == 0


def test_missing_consumed_evidence(lab):
    def deny(*args):
        raise RuntimeError('synthetic private diagnostic')
    with pytest.raises(ToolCustodyHold, match='^handoff_not_verified$'):
        record(lab, service=lab[7](assert_consumed=deny))
    assert count(lab) == 0


def test_post_record_revocation_no_receipt(lab):
    calls = 0
    def reader(task):
        nonlocal calls
        calls += 1
        return {**lab[6], 'active': calls == 1}
    with pytest.raises(ToolCustodyHold, match='handoff_claim_inactive'):
        record(lab, service=lab[7](read_claim=reader))
    assert count(lab) == 1
    with pytest.raises(ToolCustodyHold):
        record(lab)


def test_concurrent_handoffs(lab):
    def one(_):
        try:
            return record(lab).status
        except ToolCustodyHold:
            return 'hold'
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(one, range(16)))
    assert results.count('recorded') == 1 and results.count('hold') == 15
    assert count(lab) == 1


def test_review_key_cannot_be_producer_key(lab):
    with pytest.raises(ToolCustodyHold, match='handoff_configuration_invalid'):
        lab[7](producer_key=lab[0].review_key)
