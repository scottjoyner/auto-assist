import json
from dataclasses import replace
import pytest
from assistx.core_numeric_answer import HistoricalNumericContract, NumericAnswerDenied, sha
from assistx.model_specific_chat_adapter import InvalidCompletion
from test_core_physical_broker import rig, occupied
from test_core_witnessed_terminal import terminal_store


def canonical(doc):
    return json.dumps(doc,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()


def test_witnessed_direct_numeric_recovery(rig, terminal_store):
    t=terminal_store;captured=[]
    evidence=canonical(dict(classification='HISTORICAL_ONLY',evidence_kind='NATIVE_COMPUTATION',
        graph_output_sha256='a'*64,provenance_sha256='b'*64,probability_qualified=False,
        production_admission=False,statistics={'total':59,'strict':0}))
    messages=[{'role':'system','content':'Return exact numerical JSON.'},
              {'role':'user','content':'Historical counts.\nEvidence: '+evidence.decode()}]
    def numeric(*args):
        n,raw=rig.upstream(*args);doc=json.loads(raw)
        doc['choices'][0]['message']['content']='{"total":59,"strict":0}'
        doc['usage']={'prompt_tokens':100,'completion_tokens':8,'total_tokens':108}
        raw=canonical(doc);n=replace(n,response_sha256=sha(raw));captured.append((args[1],args[2],n,raw));return n,raw
    rig.broker.upstream=numeric
    # Ordinary agent decoder must reject a non-agent decision even after
    # the exact response is durably witnessed and the slot released.
    with pytest.raises(InvalidCompletion):rig.invoke(messages=messages)
    a,wire,n,raw=captured[0];c=HistoricalNumericContract(wire,sha(wire),sha(evidence))
    assert not occupied(rig) and len(t.records)==1
    before=t.authority.path.read_bytes();slots=rig.path.read_bytes();gen=t.witness.generation;events=list(rig.events)
    result=c.recover(t.store,a,n)
    assert json.loads(result['answer'])=={'total':59,'strict':0} and result['answer']=='{"total":59,"strict":0}'
    assert result['response_sha256']==sha(raw) and not result['publication_authorized'] and not result['production_admission']
    assert c.recover(t.store,a,n)==result
    for bad in (replace(c,request_sha256='0'*64),replace(c,evidence_sha256='0'*64)):
        with pytest.raises(NumericAnswerDenied):bad.recover(t.store,a,n)
    with pytest.raises(NumericAnswerDenied):c.recover(t.store,replace(a,round=2),n)
    with pytest.raises(NumericAnswerDenied):c.validate(raw,response_sha256='0'*64)
    for answer in ['{"total":58,"strict":0}','{"total":59,"strict":false}','{"total":59.0,"strict":0}',
                   '{"total":59}','{"total":59,"strict":0,"extra":1}','{"total":0,"total":59,"strict":0}']:
        doc=json.loads(raw);doc['choices'][0]['message']['content']=answer;bad=canonical(doc)
        with pytest.raises(NumericAnswerDenied):c.validate(bad,response_sha256=sha(bad))
    assert t.authority.path.read_bytes()==before and rig.path.read_bytes()==slots and t.witness.generation==gen and rig.events==events


def test_historical_publication_receipt():
    from assistx.core_numeric_answer import HistoricalNumericPublication,canonical_archive
    evidence=canonical_archive(dict(classification='HISTORICAL_ONLY',evidence_kind='NATIVE_COMPUTATION',
        graph_output_sha256='a'*64,provenance_sha256='b'*64,probability_qualified=False,
        production_admission=False,statistics={'total':59,'strict':0}))
    original={'model':'planned','stream':False,'messages':[{'role':'system','content':'Return counts'},
          {'role':'user','content':'Counts.\nEvidence: '+evidence.decode()}]}
    planned=sha(canonical_archive(original));case='fixture-case';provider='fixture-model'
    wire=canonical_archive(dict(original,model=provider));usage={'prompt_tokens':100,'completion_tokens':8,'total_tokens':108}
    raw=canonical_archive(dict(model=provider,choices=[dict(finish_reason='stop',message=dict(role='assistant',content='{"total":59,"strict":0}'))],usage=usage))
    plan=canonical_archive(dict(schema='eapr.native-pair-plan.v1',classification='HISTORICAL_ONLY',production_admission=False,
        cases=[dict(id=case,expected={'total':59,'strict':0},requests=[dict(arm='integrated',request=original,request_sha256=planned,evidence_bytes=len(evidence))])]))
    receipt=dict(case=case,plan_sha256=sha(plan),request_sha256=planned,submitted_request_sha256=sha(wire),origin='MODEL_WITH_EXACT_NUMERIC_GATE',
        status='PASS',historical_only=True,production_admission=False,model_invocations=1,evidence_sha256=sha(evidence),response_sha256=sha(raw),
        answer={'total':59,'strict':0},usage=usage,contract_sha256=sha(canonical_archive(dict(case=case,request_sha256=planned,evidence_sha256=sha(evidence)))))
    rb=canonical_archive(receipt);contract=HistoricalNumericPublication(plan,sha(plan),case,provider,rb,sha(rb))
    result=contract.build(wire,raw)
    assert contract.verify(wire,raw,result) and contract.build(wire,raw)==result
    assert result['historical_only'] and not result['production_admission'] and not result['publication_authorized']
    for k,v in [('production_admission',True),('publication_authorized',True),('response_sha256','0'*64),('publication_id','0'*64),('case','other')]:
        assert not contract.verify(wire,raw,{**result,k:v})
    for changed in (replace(contract,plan_sha256='0'*64),replace(contract,receipt_sha256='0'*64),replace(contract,provider_model='other'),replace(contract,case_id='other')):
        with pytest.raises(NumericAnswerDenied):changed.build(wire,raw)
    for k,v in [('model_invocations',True),('historical_only',1),('production_admission',True),('answer',{'total':59,'strict':False}),('usage',{'prompt_tokens':0,'completion_tokens':8,'total_tokens':8})]:
        bad=canonical_archive({**receipt,k:v});changed=replace(contract,receipt_bytes=bad,receipt_sha256=sha(bad))
        with pytest.raises(NumericAnswerDenied):changed.build(wire,raw)
    assert not contract.verify(wire+b' ',raw,result) and not contract.verify(wire,raw+b' ',result)
