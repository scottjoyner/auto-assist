import hashlib
import unittest
from dataclasses import replace
from worker_receipt import Receipt, tag, verify

PAYLOAD = b'fixture'
KEY = bytes(range(32))
R = Receipt('worker-a', 'job-a', 7, hashlib.sha256(PAYLOAD).hexdigest(), len(PAYLOAD))


class WorkerReceiptTests(unittest.TestCase):
    def check(self, receipt=R, signature=None, assignment=('worker-a', 'job-a', 7), key=KEY, payload=PAYLOAD):
        return verify(receipt, tag(R, KEY) if signature is None else signature,
                      assignment=assignment, key=key, payload=payload)

    def test_valid(self):
        self.assertTrue(self.check())

    def test_wrong_key(self):
        self.assertFalse(self.check(key=b'x'*32))

    def test_all_fields_bound(self):
        for field, value in [('worker','worker-b'),('job','job-b'),('epoch',8),('digest','a'*64),('size',8)]:
            with self.subTest(field=field):
                self.assertFalse(self.check(receipt=replace(R, **{field:value})))

    def test_wrong_assignment(self):
        for assignment in [('worker-b','job-a',7),('worker-a','job-b',7),('worker-a','job-a',8)]:
            self.assertFalse(self.check(assignment=assignment))

    def test_payload_mismatch(self):
        self.assertFalse(self.check(payload=b'changed'))
        self.assertFalse(self.check(payload=b''))

    def test_invalid_fields(self):
        for field,value in [('worker',''),('job','a'*129),('epoch',True),('epoch',2**64),('size',0),('size',2**20+1),('digest','A'*64)]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                tag(replace(R, **{field:value}), KEY)

    def test_unambiguous_encoding(self):
        self.assertNotEqual(replace(R,worker='ab',job='c').canonical(),replace(R,worker='a',job='bc').canonical())

    def test_invalid_signature(self):
        for signature in (b'', b'x'*32, 'bad'):
            self.assertFalse(self.check(signature=signature))

    def test_invalid_key(self):
        with self.assertRaises(ValueError):
            tag(R,b'short')
