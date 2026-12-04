import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.tool_proposal_custody import SCHEMA, Review, ToolCustodyHold, ToolProposal, ToolProposalCustody


@pytest.fixture
def lab(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / 'custody.db'
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO custody VALUES(1,'lab',0)")
    path.chmod(0o600)
    key = Ed25519PrivateKey.generate()
    custody = ToolProposalCustody(path, 'lab', key.public_key())
    proposal = ToolProposal('inference-1', 'task', 'claim', 'issuer', 'owner', 4,
                            'a'*64, 'b'*64, 'call1', 'read_trace', b'{"limit":2}', 'c'*64)
    review = Review('lab', proposal.digest, 'review1', int(time.time()*1000)+60000, b'')
    review = replace(review, signature=key.sign(review.message()))
    return custody, proposal, review, key


def test_reopen_and_single_use(lab):
    custody, proposal, review, key = lab
    assert custody.record(proposal) == proposal.digest
    reopened = ToolProposalCustody(custody.path, 'lab', key.public_key())
    assert reopened.reserve(proposal, review) == proposal.digest
    with pytest.raises(ToolCustodyHold):
        custody.reserve(proposal, review)


@pytest.mark.parametrize('change', [dict(owner_subject='other'), dict(claim_id='other'),
    dict(projection_generation=5), dict(binding_sha256='d'*64), dict(response_sha256='e'*64),
    dict(tool_name='other'), dict(arguments_json=b'{"limit":3}'), dict(schema_sha256='f'*64)])
def test_changed_proposal_denied(lab, change):
    custody, proposal, review, _ = lab
    custody.record(proposal)
    with pytest.raises(ToolCustodyHold):
        custody.reserve(replace(proposal, **change), review)
    assert custody.reserve(proposal, review) == proposal.digest


def test_wrong_key_and_expiry(lab):
    custody, proposal, review, key = lab
    custody.record(proposal)
    with pytest.raises(ToolCustodyHold):
        custody.reserve(proposal, replace(review, signature=b'x'*64))
    expired = replace(review, expires_at_ms=1, signature=b'')
    expired = replace(expired, signature=key.sign(expired.message()))
    with pytest.raises(ToolCustodyHold, match='review_expired'):
        custody.reserve(proposal, expired)
    assert custody.reserve(proposal, review) == proposal.digest


def test_unrecorded_and_conflicting_proposals(lab):
    custody, proposal, review, _ = lab
    with pytest.raises(ToolCustodyHold):
        custody.reserve(proposal, review)
    custody.record(proposal)
    with pytest.raises(ToolCustodyHold):
        custody.record(replace(proposal, tool_call_id='other'))


def test_concurrent_consumers(lab):
    custody, proposal, review, key = lab
    custody.record(proposal)
    def one(_):
        try:
            return ToolProposalCustody(custody.path, 'lab', key.public_key()).reserve(proposal, review)
        except ToolCustodyHold:
            return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one, range(20)))
    assert results.count(proposal.digest) == 1 and results.count(None) == 19


@pytest.mark.parametrize('raw', [b'{"limit":2,"limit":3}', b'{"limit":NaN}', b'[]', b'{ "limit":2 }'])
def test_noncanonical_arguments(lab, raw):
    with pytest.raises(ToolCustodyHold):
        replace(lab[1], arguments_json=raw)


def test_review_id_cannot_be_reused(lab):
    custody, proposal, review, key = lab
    custody.record(proposal)
    custody.reserve(proposal, review)
    other = replace(proposal, inference_request_id='inference-2')
    custody.record(other)
    new = replace(review, proposal_sha256=other.digest, signature=b'')
    new = replace(new, signature=key.sign(new.message()))
    with pytest.raises(ToolCustodyHold):
        custody.reserve(other, new)


def test_insecure_database_denied(lab):
    custody, proposal, _, _ = lab
    custody.path.chmod(0o644)
    with pytest.raises(ToolCustodyHold, match='tool_custody_path_invalid'):
        custody.record(proposal)
