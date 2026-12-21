"""Exact historical numerical decisions, separate from executable agent decisions.

Pins must come from independently qualified evidence, not the model response.
This module never authenticates a source by hashing it alone, admits a claim,
or grants publication, inference or physical-slot release authority.
"""
from dataclasses import dataclass
import hashlib
import json
import re

from .core_physical_broker import CoreAttempt, unique_fields
from .mobile_physical_execution import MobileTerminalObservation
from .core_witnessed_terminal import CoreWitnessedTerminalStore


class NumericAnswerDenied(ValueError):
    pass


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def parse(raw, cap):
    if type(raw) is not bytes or not 1 <= len(raw) <= cap:
        raise NumericAnswerDenied('numeric input bounds')
    def nonfinite(_):
        raise NumericAnswerDenied('nonfinite JSON')
    try:
        return json.loads(raw, object_pairs_hook=unique_fields, parse_constant=nonfinite)
    except Exception as exc:
        raise NumericAnswerDenied('invalid numeric JSON') from exc


def integers(value):
    return (type(value) is dict and 1 <= len(value) <= 64
            and all(type(k) is str and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}',k)
                    and type(v) is int and -(2**63) <= v < 2**63 for k,v in value.items()))


@dataclass(frozen=True)
class HistoricalNumericContract:
    request_bytes: bytes
    request_sha256: str
    evidence_sha256: str

    def _expected(self):
        # Reparse the immutable pinned request at each validation. No expected
        # values supplied by the model or mutable caller-owned dictionary.
        if sha(self.request_bytes) != self.request_sha256:
            raise NumericAnswerDenied('request pin mismatch')
        request = parse(self.request_bytes, 1024*1024)
        if (type(request) is not dict or request.get('stream') is not False
                or type(request.get('model')) is not str or not 1 <= len(request['model']) <= 256):
            raise NumericAnswerDenied('request identity mismatch')
        messages = request.get('messages')
        if (type(messages) is not list or len(messages) != 2
                or any(type(m) is not dict or set(m) != {'role','content'} or type(m['content']) is not str for m in messages)
                or [m['role'] for m in messages] != ['system','user']):
            raise NumericAnswerDenied('request message shape')
        _,sep,evidence_text = messages[1]['content'].partition('\nEvidence: ')
        evidence = evidence_text.encode()
        if not sep or sha(evidence) != self.evidence_sha256:
            raise NumericAnswerDenied('evidence pin mismatch')
        e = parse(evidence, 16384)
        if (type(e) is not dict or set(e) != {'classification','evidence_kind','graph_output_sha256',
                    'probability_qualified','production_admission','provenance_sha256','statistics'}
                or e['classification'] != 'HISTORICAL_ONLY' or e['evidence_kind'] != 'NATIVE_COMPUTATION'
                or e['probability_qualified'] is not False or e['production_admission'] is not False
                or not all(type(e[k]) is str and re.fullmatch(r'[0-9a-f]{64}',e[k]) for k in ('graph_output_sha256','provenance_sha256'))
                or not integers(e['statistics'])):
            raise NumericAnswerDenied('historical numerical evidence mismatch')
        return request,e

    def validate(self, response_bytes, *, response_sha256):
        request,e = self._expected()
        if type(response_bytes) is not bytes or sha(response_bytes) != response_sha256:
            raise NumericAnswerDenied('response pin mismatch')
        doc = parse(response_bytes, 256*1024)
        choices = doc.get('choices') if type(doc) is dict else None
        if (type(doc) is not dict or doc.get('model') != request['model']
                or type(choices) is not list or len(choices) != 1 or type(choices[0]) is not dict
                or choices[0].get('finish_reason') != 'stop'):
            raise NumericAnswerDenied('numeric terminal identity')
        msg=choices[0].get('message')
        if (type(msg) is not dict or msg.get('role') != 'assistant' or 'tool_calls' in msg
                or 'function_call' in msg or type(msg.get('content')) is not str):
            raise NumericAnswerDenied('numeric terminal message')
        answer=msg['content']; value=parse(answer.encode(),4096)
        if not integers(value) or value != e['statistics']:
            raise NumericAnswerDenied('exact numerical answer mismatch')
        usage=doc.get('usage')
        if (type(usage) is not dict or any(type(usage.get(k)) is not int or usage[k] < 0 for k in ('prompt_tokens','completion_tokens','total_tokens'))
                or usage['total_tokens'] != usage['prompt_tokens']+usage['completion_tokens']):
            raise NumericAnswerDenied('numeric usage mismatch')
        return {'status':'HISTORICAL_NUMERIC_VALIDATED','answer':answer,'answer_sha256':sha(answer.encode()),
                'request_sha256':self.request_sha256,'evidence_sha256':self.evidence_sha256,
                'response_sha256':response_sha256,'graph_output_sha256':e['graph_output_sha256'],
                'provenance_sha256':e['provenance_sha256'],'historical_only':True,
                'production_admission':False,'publication_authorized':False,'slot_release_authorized':False}

    def recover(self, store, attempt, terminal):
        if (type(store) is not CoreWitnessedTerminalStore or not isinstance(attempt,CoreAttempt)
                or not isinstance(terminal,MobileTerminalObservation) or attempt.round != 1
                or type(attempt.round) is not int or attempt.request_sha256 != self.request_sha256
                or terminal.finish_reason != 'stop'):
            raise NumericAnswerDenied('numeric recovery binding mismatch')
        request,_=self._expected()
        if request['model'] != attempt.provider_model:
            raise NumericAnswerDenied('numeric provider binding mismatch')
        result=self.validate(store.recover_response(attempt,terminal),response_sha256=terminal.response_sha256)
        return {**result,'task_id':attempt.task_id,'claim_id':attempt.claim_id,'agent_id':attempt.agent_id,
                'physical_execution_id':terminal.execution_id,'correlation_id':attempt.correlation_id}


def canonical_archive(value):
    return (json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False)+'\n').encode()


@dataclass(frozen=True)
class HistoricalNumericPublication:
    """Portable receipt derived from independently pinned archive inputs.

    A coordinator must pin the plan and archival receipt outside the worker.
    This is a separate historical knowledge record, NOT a generation checkpoint,
    authenticated source attestation, or production Task completion.
    """
    plan_bytes: bytes
    plan_sha256: str
    case_id: str
    provider_model: str
    receipt_bytes: bytes
    receipt_sha256: str

    def build(self, request_bytes, response_bytes):
        if (sha(self.plan_bytes)!=self.plan_sha256 or sha(self.receipt_bytes)!=self.receipt_sha256
                or type(self.case_id) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',self.case_id)
                or type(self.provider_model) is not str or not 1<=len(self.provider_model)<=256):
            raise NumericAnswerDenied('publication source pin mismatch')
        plan=parse(self.plan_bytes,262144); receipt=parse(self.receipt_bytes,16384)
        if (type(plan) is not dict or plan.get('schema')!='eapr.native-pair-plan.v1'
                or plan.get('classification')!='HISTORICAL_ONLY' or plan.get('production_admission') is not False
                or type(plan.get('cases')) is not list or type(receipt) is not dict):
            raise NumericAnswerDenied('publication source scope')
        cases=[c for c in plan['cases'] if type(c) is dict and c.get('id')==self.case_id]
        if len(cases)!=1 or type(cases[0].get('requests')) is not list:
            raise NumericAnswerDenied('publication case unavailable')
        case=cases[0]; arms=[a for a in case['requests'] if type(a) is dict and a.get('arm')=='integrated']
        if len(arms)!=1 or type(arms[0].get('request')) is not dict:
            raise NumericAnswerDenied('publication arm unavailable')
        arm=arms[0]; original=arm['request']; original_pin=sha(canonical_archive(original))
        if original_pin!=arm.get('request_sha256'):
            raise NumericAnswerDenied('publication request plan mismatch')
        submitted=canonical_archive(dict(original,model=self.provider_model,stream=False))
        if type(request_bytes) is not bytes or submitted!=request_bytes:
            raise NumericAnswerDenied('publication wire mismatch')
        expected={'case':self.case_id,'plan_sha256':self.plan_sha256,'request_sha256':original_pin,
                  'submitted_request_sha256':sha(submitted),'origin':'MODEL_WITH_EXACT_NUMERIC_GATE',
                  'status':'PASS','historical_only':True,'production_admission':False,'model_invocations':1}
        if any(type(receipt.get(k)) is not type(v) or receipt[k]!=v for k,v in expected.items()):
            raise NumericAnswerDenied('publication archival receipt mismatch')
        contract=HistoricalNumericContract(request_bytes,sha(submitted),receipt.get('evidence_sha256'))
        result=contract.validate(response_bytes,response_sha256=receipt.get('response_sha256'))
        _,e=contract._expected()
        evidence_text=original['messages'][1]['content'].partition('\nEvidence: ')[2].encode()
        if (type(arm.get('evidence_bytes')) is not int or arm['evidence_bytes']!=len(evidence_text)
                or not integers(case.get('expected')) or not integers(receipt.get('answer'))
                or case['expected']!=e['statistics'] or receipt['answer']!=e['statistics']
                or receipt.get('contract_sha256')!=sha(canonical_archive({'case':self.case_id,
                    'request_sha256':original_pin,'evidence_sha256':contract.evidence_sha256}))):
            raise NumericAnswerDenied('publication evidence lineage mismatch')
        payload=parse(response_bytes,256*1024)
        if canonical_archive(receipt.get('usage'))!=canonical_archive(payload['usage']):
            raise NumericAnswerDenied('publication usage lineage mismatch')
        body={'schema':'eapr.historical_numeric_publication.v1','case':self.case_id,
              'plan_sha256':self.plan_sha256,'archival_receipt_sha256':self.receipt_sha256,
              'planned_request_sha256':original_pin,'provider_model':self.provider_model,**result}
        return {**body,'publication_id':sha(b'eapr-historical-numeric-publication-v1\0'+canonical_archive(body))}

    def verify(self, request_bytes, response_bytes, candidate):
        try:
            return type(candidate) is dict and canonical_archive(candidate)==canonical_archive(self.build(request_bytes,response_bytes))
        except Exception:
            return False
