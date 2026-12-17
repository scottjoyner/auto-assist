from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('runner',ROOT/'scripts/optiplex-replication-runner.py')
assert spec and spec.loader
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class Fake:
    def __init__(self, fail=None, duplicate=False):
        self.calls=[]
        self.fail=fail
        self.duplicate=duplicate

    def get(self,path,payload=None):
        c=m.cap
        if path=='/props':
            return {'model_alias':c.MODEL,'build_info':c.BUILD,'model_path':str(c.ARTIFACT),'total_slots':4}
        if path=='/v1/models':
            return {'data':[{'id':c.MODEL}]}
        if path=='/slots':
            return [{'id':i,'n_ctx':4096,'is_processing':False} for i in range(4)]
        assert path=='/v1/chat/completions'
        assert payload['max_tokens']==16 and payload['temperature']==0 and not payload['stream']
        self.calls.append(payload['messages'][0]['content'])
        if len(self.calls)==self.fail:
            raise TimeoutError('fixture')
        target=next(t for t,v in m.q.CASES if m.q.prompt(t,v)==self.calls[-1])
        return {'model':c.MODEL,'id':'same' if self.duplicate else str(len(self.calls)),'usage':{'completion_tokens':2},'choices':[{'message':{'content':target},'finish_reason':'stop'}]}


def execute(path,fake,guard=lambda _:None):
    return m.run(path,m.rep.plan()['plan_sha256'],get=fake.get,verify=lambda:None,guard=guard,synthetic=True)


def test_complete_simulated_pair(tmp_path):
    f=Fake()
    dest=tmp_path/'new'
    r=execute(dest,f)
    assert f.calls==[m.q.prompt(*case) for order in m.rep.ORDERS for case in order]
    assert r['status']=='COMPLETE_RESEARCH_WITNESS' and r['attempts']==12 and r['observed_completion_tokens']==24
    assert r['pair']['distinct_receipts']==2 and r['pair']['matched_pairs']==6 and r['pair']['synthetic_fixture']
    assert len(list(dest.glob('attempt-*.json')))==12 and len(list(dest.glob('observation-*.json')))==12
    assert not r['promotion_authorized']
    assert json.loads((dest/'result.json').read_bytes())==r


def test_failure_no_retry_preserves_partial(tmp_path):
    f=Fake(fail=8)
    dest=tmp_path/'new'
    r=execute(dest,f)
    assert r['status']=='INCOMPLETE_HOLD' and r['attempts']==8 and r['completed_blocks']==1
    assert len(f.calls)==8 and len(list(dest.glob('observation-*.json')))==7
    assert (dest/'block-0.json').exists() and not (dest/'block-1.json').exists()


def test_resource_guard_before_request(tmp_path):
    f=Fake()
    def guard(_):
        raise ValueError('resource_guard')
    r=execute(tmp_path/'new',f,guard)
    assert r['status']=='INCOMPLETE_HOLD' and r['attempts']==0 and not f.calls


def test_existing_directory_and_bad_plan(tmp_path):
    f=Fake()
    with pytest.raises(FileExistsError):
        execute(tmp_path,f)
    with pytest.raises(ValueError,match='plan_hash_mismatch'):
        m.run(tmp_path/'new','0'*64)
    assert not f.calls and not (tmp_path/'new').exists()


def test_no_live_dependency_override(tmp_path):
    with pytest.raises(ValueError,match='live_dependency_override'):
        m.run(tmp_path/'new',m.rep.plan()['plan_sha256'],get=Fake().get)
    assert not (tmp_path/'new').exists()


def test_duplicate_response_stops(tmp_path):
    f=Fake(duplicate=True)
    r=execute(tmp_path/'new',f)
    assert r['status']=='INCOMPLETE_HOLD' and r['attempts']<12
