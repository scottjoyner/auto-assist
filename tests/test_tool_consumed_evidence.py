import sqlite3
import time
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.executor_security import ExecutorTokenCodec
from assistx.inference_attempt_ledger import SCHEMA, ClaimGrant, DispatchBinding, DurableAttemptLedger
from assistx.inference_attempt_witness import WitnessStatement, WitnessedAttemptLedger, state_root
from assistx.tool_consumed_evidence import WitnessedConsumedEvidence, build_witnessed_tool_handoff
from assistx.tool_proposal_custody import (SCHEMA as CUSTODY_SCHEMA, ToolCustodyHold, ToolProposal,
                                          ToolProposalCustody, _hash, _json)
from assistx.tool_proposal_handoff import SignedProposalHandoff


class Witness:
    def __init__(self, root):
        self.key = Ed25519PrivateKey.generate()
        self.generation, self.root = 0, root
        self.mode = None

    def read(self, authority, nonce):
        if self.mode == 'offline':
            raise OSError('private diagnostic')
        statement = WitnessStatement(authority, self.generation, self.root,
                                     'old' if self.mode == 'replay' else nonce, b'')
        return replace(statement, signature=self.key.sign(statement.message()) if self.mode != 'forged' else b'x'*64)

    def advance(self, authority, generation, root, successor, nonce):
        assert (generation, root) == (self.generation, self.root)
        self.generation += 1
        self.root = successor
        if self.mode == 'lost':
            raise TimeoutError('lost acknowledgement')
        return self.read(authority, nonce)


@pytest.fixture
def lab(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / 'attempts.db'
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO authority VALUES(1,'lab',0)")
    path.chmod(0o600)
    signer = ExecutorTokenCodec(private_key=Ed25519PrivateKey.generate(), key_id='lab')
    verifier = ExecutorTokenCodec(public_key=signer.public_key, key_id='lab')
    now = int(time.time())
    grant = ClaimGrant('task','claim','agent','issuer','owner',4,(now+300)*1000,3)
    base = DurableAttemptLedger(path,'lab',verifier)
    base.provision(grant)
    with sqlite3.connect(path) as conn:
        witness = Witness(state_root(conn))
    ledger = WitnessedAttemptLedger(path,'lab',verifier,witness=witness,witness_key=witness.key.public_key())
    claims = dict(iss='assistx', aud=['auto-router'], iat=now, exp=now+120, jti='first',
        task_id='task', claim_id='claim', agent_id='agent', owner_issuer='issuer', owner_subject='owner',
        projection_generation=4, scopes=['inference'], allowed_tools=['read_trace'],
        allowed_model_aliases=['local/model'], max_input_tokens=100, max_output_tokens=20, max_attempts=2)
    token = signer.encode(claims)
    binding = DispatchBinding('runtime','model.gguf','a'*64,'b'*64,'chat_completions')
    args = dict(request_id='r1', model='local/model', input_tokens=10, output_tokens=10, dispatch=binding)
    response = _json({'choices':[{'finish_reason':'tool_calls','message':{'role':'assistant','tool_calls':[
        {'id':'call1','type':'function','function':{'name':'read_trace','arguments':'{"limit":2}'}}]}}]})
    proposal = ToolProposal('r1','task','claim','issuer','owner',4,binding.digest,_hash(response),
                            'call1','read_trace',b'{"limit":2}','c'*64)
    return ledger, signer, claims, token, grant, witness, args, proposal, response


def spent(lab):
    ledger, _, _, token, _, _, args, _, _ = lab
    ledger.reserve(token, **args)
    ledger.consume_dispatch(token, **args)


def check(lab, **updates):
    ledger, _, claims, token, _, _, _, proposal, _ = lab
    fields = dict(proposal=proposal, claims=claims, token=token) | updates
    WitnessedConsumedEvidence(ledger)(**fields)


def test_consumed_read_is_nonmutating(lab):
    spent(lab)
    ledger, _, _, _, _, witness, _, _, _ = lab
    snapshot = ledger.path.read_bytes()
    for _ in range(3):
        check(lab)
    assert witness.generation == 2 and ledger.path.read_bytes() == snapshot


@pytest.mark.parametrize('mode',['missing','reserved','legacy'])
def test_unconsumed_or_unbound_denied(lab, mode):
    ledger, _, _, token, _, _, args, _, _ = lab
    if mode != 'missing':
        ledger.reserve(token, **(args if mode == 'reserved' else args | {'dispatch':None}))
    with pytest.raises(ToolCustodyHold):
        check(lab)


@pytest.mark.parametrize('change',[dict(inference_request_id='r2'),dict(binding_sha256='e'*64),
    dict(owner_subject='other'),dict(projection_generation=5),dict(tool_name='other')])
def test_proposal_substitution(lab, change):
    spent(lab)
    with pytest.raises(ToolCustodyHold):
        check(lab, proposal=replace(lab[7], **change))


@pytest.mark.parametrize('change',[dict(jti='renewed'),dict(exp=2**31),dict(agent_id='other'),dict(unrelated='changed')])
def test_even_valid_resigned_token_denied(lab, change):
    spent(lab)
    claims = lab[2] | change
    with pytest.raises(ToolCustodyHold):
        check(lab, claims=claims, token=lab[1].encode(claims))


def test_revoked_grant_denied(lab):
    spent(lab)
    lab[0].revoke(lab[4])
    with pytest.raises(ToolCustodyHold):
        check(lab)


@pytest.mark.parametrize('mode',['offline','forged','replay'])
def test_witness_failure(lab, mode):
    spent(lab)
    lab[5].mode = mode
    with pytest.raises(ToolCustodyHold):
        check(lab)


def test_rollback_after_revocation_denied(lab):
    spent(lab)
    snapshot = lab[0].path.read_bytes()
    lab[0].revoke(lab[4])
    lab[0].path.write_bytes(snapshot)
    with pytest.raises(ToolCustodyHold,match='consumed_evidence_root_mismatch'):
        check(lab)


def test_lost_witness_advance_denied(lab):
    ledger, _, _, token, _, witness, args, _, _ = lab
    ledger.reserve(token, **args)
    witness.mode = 'lost'
    with pytest.raises(Exception):
        ledger.consume_dispatch(token, **args)
    witness.mode = None
    with pytest.raises(ToolCustodyHold,match='consumed_evidence_root_mismatch'):
        check(lab)


def test_legacy_ledger_denied(lab):
    ledger = lab[0]
    with pytest.raises(ToolCustodyHold,match='witnessed_inference_ledger_required'):
        WitnessedConsumedEvidence(DurableAttemptLedger(ledger.path,ledger.authority_id,ledger.verifier))


@pytest.mark.parametrize('mode',['consumed','unconsumed','revoked_after_record'])
def test_receiver_uses_real_witnessed_evidence(lab,tmp_path,mode):
    ledger, _, claims, token, grant, witness, args, proposal, response = lab
    if mode != 'unconsumed':
        spent(lab)
    path = tmp_path / 'custody.db'
    with sqlite3.connect(path) as conn:
        conn.executescript(CUSTODY_SCHEMA)
        conn.execute("INSERT INTO custody VALUES(1,'custody',0)")
    path.chmod(0o600)
    producer, reviewer = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    custody = ToolProposalCustody(path,'custody',reviewer.public_key())
    calls = 0
    def read(_):
        nonlocal calls
        calls += 1
        if mode == 'revoked_after_record' and calls == 2:
            ledger.revoke(grant)
        return dict(claims,active=True,lease_expires_at_ts=claims['exp']*1000,
                    projection_expires_at_ts=claims['exp']*1000)
    receiver = build_witnessed_tool_handoff(custody,ledger=ledger,producer_id='gateway',
        producer_key=producer.public_key(),approved_schema_digests={'read_trace':'c'*64},read_claim=read)
    now = int(time.time()*1000)
    handoff = SignedProposalHandoff('custody','gateway',proposal.digest,_hash(token.encode()),now,now+30000,b'')
    handoff = replace(handoff,signature=producer.sign(handoff.message()))
    if mode == 'consumed':
        assert receiver.record(proposal,handoff,executor_token=token,response_bytes=response).execution_authorized is False
    else:
        with pytest.raises(ToolCustodyHold):
            receiver.record(proposal,handoff,executor_token=token,response_bytes=response)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM proposals').fetchone() == (int(mode != 'unconsumed'),)
    assert witness.generation == {'consumed':2,'unconsumed':0,'revoked_after_record':3}[mode]


def test_witness_changes_during_read(lab, monkeypatch):
    spent(lab)
    witness = lab[5]
    original = witness.read
    calls = 0
    def changed(authority, nonce):
        nonlocal calls
        calls += 1
        if calls == 2:
            witness.generation += 1
        return original(authority, nonce)
    monkeypatch.setattr(witness, 'read', changed)
    with pytest.raises(ToolCustodyHold,match='consumed_evidence_witness_changed'):
        check(lab)
