import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from assistx.direct_diagnostic_evidence import summarize


def fixture():
    return {'schema':'fleet-direct-diagnostic-v1','mode':'non-admitting-diagnostic','node':'test','model':'m',
            'production_claim':False,'production_admission':False,'model_identity_unchanged':True,
            'results':[{'case':'a','prompt_sha256':'a'*64,'response_sha256':'b'*64,'receipt':'r1','http':200,
                        'model':'m','answer':'OK','expected':'OK','correct':True,'finish':'stop','elapsed_ms':1,
                        'usage':{'prompt_tokens':2,'completion_tokens':1,'total_tokens':3}}]}


class EvidenceTests(unittest.TestCase):
    def check_doc(self, doc, tamper=False):
        doc = copy.deepcopy(doc)
        doc['evidence_sha256'] = hashlib.sha256(json.dumps(doc,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        if tamper:
            doc['node'] = 'changed'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'evidence.json'
            path.write_text(json.dumps(doc))
            return summarize(path)

    def test_valid(self):
        out=self.check_doc(fixture())
        self.assertEqual(out['total_tokens'],3)
        self.assertEqual(out['exact_matches'],1)
        self.assertFalse(out['production_admission'])
        self.assertFalse(out['source_attestation_verified'])

    def test_tamper(self):
        with self.assertRaises(ValueError): self.check_doc(fixture(),True)

    def test_invalid_flags(self):
        for field in ('production_claim','production_admission','model_identity_unchanged'):
            d=fixture(); d[field]=not d[field]
            with self.subTest(field=field), self.assertRaises(ValueError): self.check_doc(d)

    def test_invalid_row(self):
        for field,value in [('model','other'),('correct',False),('response_sha256','invalid'),('elapsed_ms',True)]:
            d=fixture(); d['results'][0][field]=value
            with self.subTest(field=field), self.assertRaises(ValueError): self.check_doc(d)

    def test_token_math(self):
        d=fixture(); d['results'][0]['usage']['total_tokens']=9
        with self.assertRaises(ValueError): self.check_doc(d)

    def test_duplicate_receipt(self):
        d=fixture(); row=copy.deepcopy(d['results'][0]); row['case']='b'; d['results'].append(row)
        with self.assertRaises(ValueError): self.check_doc(d)

    def test_transport_failure(self):
        d=fixture(); d['results'].append({'case':'b','prompt_sha256':'c'*64,'elapsed_ms':10,'correct':False,'error':'TimeoutError'})
        out=self.check_doc(d); self.assertEqual(out['transport_failures'],1); self.assertEqual(out['total_tokens'],3)

    def test_truncated_output_not_accepted(self):
        d=fixture(); d['results'][0]['finish']='length'
        with self.assertRaises(ValueError): self.check_doc(d)
        d['results'][0]['correct']=False
        out=self.check_doc(d)
        self.assertEqual(out['incomplete_responses'],1)
        self.assertEqual(out['exact_matches'],0)

    def test_noninteger_http_status_rejected(self):
        d=fixture(); d['results'][0]['http']=200.0
        with self.assertRaises(ValueError): self.check_doc(d)
