import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.tool_proposal_custody import Review, ToolCustodyHold, ToolProposal, ToolProposalCustody
from assistx.tool_specialist_execution import (
    WITNESSED_SCHEMA, Specialist, SpecialistExecutor, WitnessedToolCustody, custody_root,
)


@dataclass(frozen=True)
class Statement:
    authority_id: str
    generation: int
    root: str
    nonce: str
    signature: bytes = b''

    def message(self):
        return json.dumps(['assistx-attempt-witness-v1', self.authority_id, self.generation,
                           self.root, self.nonce], ensure_ascii=False, separators=(',', ':')).encode()


class Witness:
    def __init__(self, root):
        self.key = Ed25519PrivateKey.generate()
        self.root, self.generation, self.mode = root, 0, None

    def read(self, authority, nonce):
        if self.mode == 'offline':
            raise OSError('private')
        statement = Statement(authority, self.generation, self.root,
                              'stale' if self.mode == 'replay' else nonce)
        return replace(statement, signature=self.key.sign(statement.message()) if self.mode != 'forged' else b'x'*64)

    def advance(self, authority, generation, root, successor, nonce):
        assert (generation, root) == (self.generation, self.root)
        self.generation += 1
        self.root = successor
        if self.mode == 'lost':
            raise TimeoutError('private')
        return self.read(authority, nonce)


@pytest.fixture
def lab(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / 'custody.db'
    with sqlite3.connect(path) as conn:
        conn.executescript(WITNESSED_SCHEMA)
        conn.execute("INSERT INTO custody VALUES(1,'specialist-lab',0)")
        root = custody_root(conn)
    path.chmod(0o600)
    witness = Witness(root)
    reviewer = Ed25519PrivateKey.generate()
    custody = WitnessedToolCustody(path, 'specialist-lab', reviewer.public_key(),
                                   witness=witness, witness_key=witness.key.public_key())
    proposal = ToolProposal('r1','task','claim','issuer','owner',1,'a'*64,'b'*64,
                            'call1','calculate',b'{"value":12}','c'*64)
    review = Review('specialist-lab', proposal.digest, 'review1', int(time.time()*1000)+60000,b'')
    review = replace(review, signature=reviewer.sign(review.message()))
    custody.record(proposal)
    return custody, proposal, review, witness


def build(lab, *, reject_at=None, bad_result=None, schema='c'*64, bad_validator=False):
    events = []
    def validate(args):
        assert args == {'value':12}
        if bad_validator:
            args['value'] = 13
    def handler(args):
        events.append('handler')
        return {'answer':args['value']*8} if bad_result is None else bad_result
    class Lease:
        count = 0
        def assert_current(self, proposal, review, specialist):
            self.count += 1
            if self.count == reject_at:
                raise RuntimeError('private diagnostic')
    @contextmanager
    def authority(*_):
        yield Lease()
    return SpecialistExecutor(lab[0], specialists={'calculate':Specialist(schema,validate,handler)},
                              authority=authority), events


def state(lab):
    with sqlite3.connect(lab[0].path) as conn:
        return (conn.execute('SELECT review_key IS NOT NULL FROM proposals').fetchone()[0],
                conn.execute('SELECT result_digest,result_bytes FROM specialist_results').fetchall(),
                custody_root(conn))


def test_run_and_terminal_receipt(lab):
    executor, events = build(lab)
    result = executor.execute(lab[1],lab[2])
    assert result.result_bytes == b'{"answer":96}'
    assert result.proposal_sha256 == lab[1].digest
    assert events == ['handler']
    assert state(lab) == (1,[(result.result_sha256,13)],lab[3].root)
    assert lab[3].generation == 3
    with pytest.raises(ToolCustodyHold):
        executor.execute(lab[1],lab[2])
    assert events == ['handler']


@pytest.mark.parametrize('at',[1,2,3,4])
def test_revocation_at_each_boundary(lab, at):
    executor, events = build(lab,reject_at=at)
    with pytest.raises(ToolCustodyHold,match='^specialist_execution_unverified$'):
        executor.execute(lab[1],lab[2])
    assert events == (['handler'] if at >= 3 else [])
    reserved, results, _ = state(lab)
    assert reserved == int(at>=2) and len(results) == int(at==4)


@pytest.mark.parametrize('options',[{'schema':'d'*64},{'bad_validator':True}])
def test_bad_registry_or_arguments_never_reserve(lab,options):
    executor, events = build(lab,**options)
    with pytest.raises(ToolCustodyHold):
        executor.execute(lab[1],lab[2])
    assert events == [] and state(lab)[0] == 0


@pytest.mark.parametrize('mode',['offline','forged','replay','lost'])
def test_witness_failure_prevents_effect(lab,mode):
    executor, events = build(lab)
    lab[3].mode = mode
    with pytest.raises(ToolCustodyHold):
        executor.execute(lab[1],lab[2])
    assert events == [] and state(lab)[0] == 0
    if mode == 'lost':
        lab[3].mode = None
        with pytest.raises(ToolCustodyHold):
            executor.execute(lab[1],lab[2])
        assert events == []


def test_rollback_cannot_reenable_handler(lab):
    executor, events = build(lab)
    old = lab[0].path.read_bytes()
    executor.execute(lab[1],lab[2])
    lab[0].path.write_bytes(old)
    with pytest.raises(ToolCustodyHold):
        executor.execute(lab[1],lab[2])
    assert events == ['handler']


@pytest.mark.parametrize('result',[{'large':'x'*65536},{'bad':float('nan')},['bad']])
def test_bad_result_remains_consumed(lab,result):
    executor, events = build(lab,bad_result=result)
    with pytest.raises(ToolCustodyHold):
        executor.execute(lab[1],lab[2])
    assert events == ['handler'] and state(lab)[:2] == (1,[])
    with pytest.raises(ToolCustodyHold):
        executor.execute(lab[1],lab[2])
    assert events == ['handler']


def test_concurrent_review_exactly_one_handler(lab):
    executor, events = build(lab)
    def one(_):
        try:
            return executor.execute(lab[1],lab[2]).result_bytes
        except ToolCustodyHold:
            return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one,range(20)))
    assert results.count(b'{"answer":96}') == 1 and results.count(None) == 19
    assert events == ['handler'] and lab[3].generation == 3


def test_legacy_custody_cannot_execute(lab):
    old = ToolProposalCustody(lab[0].path,lab[0].authority_id,lab[0].review_key)
    with pytest.raises(ToolCustodyHold):
        SpecialistExecutor(old,specialists={'calculate':Specialist('c'*64,lambda _:None,lambda _: {})},
                           authority=lambda *_:None)


def test_review_signature_invalid_no_effect(lab):
    executor, events = build(lab)
    with pytest.raises(ToolCustodyHold):
        executor.execute(lab[1],replace(lab[2],signature=b'x'*64))
    assert events == [] and state(lab)[0] == 0


def test_terminal_witness_loss_holds_and_preserves_consumption(lab, monkeypatch):
    executor, events = build(lab)
    original = lab[3].advance
    def advance(authority,generation,root,successor,nonce):
        if generation == 2:
            lab[3].mode = 'lost'
        return original(authority,generation,root,successor,nonce)
    monkeypatch.setattr(lab[3],'advance',advance)
    with pytest.raises(ToolCustodyHold):
        executor.execute(lab[1],lab[2])
    assert events == ['handler'] and state(lab)[:2] == (1,[])
    lab[3].mode = None
    with pytest.raises(ToolCustodyHold):
        executor.execute(lab[1],lab[2])
    assert events == ['handler']
