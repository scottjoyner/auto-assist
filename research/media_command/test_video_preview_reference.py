import hashlib
import json
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from restart_reference import StaleEpoch
from video_preview_reference import MAX_JOBS, MAX_MEDIA, Preview, PreviewStore, preview_job
from worker_receipt import Receipt, tag

KEY = bytes(range(32))
SOURCE = b'synthetic source fixture'
ARTIFACT = b'synthetic artifact fixture'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def manifest_for(source, artifact):
    def encode(value):
        return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii')
    plan = dict(schema=1, recipe='portrait-center-yuv420p-lossless-v1',
                source=dict(sha256=digest(source), bytes=len(source)),
                output=dict(sha256=digest(artifact), bytes=len(artifact)),
                width=108, height=192, fps=10, frames=20,
                publication='HOLD', privacy='PENDING', rights='UNVERIFIED')
    return encode(dict(plan=plan, handoff_id=digest(encode(plan))))


def review(source, manifest, artifact):
    # Unit-only injected oracle. Real pixel verification is in the separate check.
    return dict(manifest_sha256=digest(manifest), artifact_sha256=digest(artifact),
                decoded_sha256=digest(b'fixture pixels'), frames=20, publication='HOLD')


class PreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'preview.sqlite'
        self.store = PreviewStore.create(self.path, 100)
        self.addCleanup(self.store.close)
        self.pin = digest(SOURCE)
        self.job = preview_job(self.pin)
        self.store.claim_worker(0, self.job, 120, 'worker-a')

    def peer(self):
        peer = PreviewStore(self.path)
        self.addCleanup(peer.close)
        return peer

    def finish(self, *, source=SOURCE, artifact=ARTIFACT, manifest=None, receipt=None,
               signature=None, pin=None, oracle=review, sample=lambda: 110, store=None):
        manifest = manifest_for(source, artifact) if manifest is None else manifest
        pin = digest(source) if pin is None else pin
        receipt = Receipt('worker-a', preview_job(pin), 0, digest(manifest), len(manifest)) if receipt is None else receipt
        signature = tag(receipt, KEY) if signature is None else signature
        return (store or self.store).complete_preview(source, manifest, artifact, receipt, signature,
                        expected_source=pin, key_for_worker=lambda _: KEY, review=oracle, sample_tick=sample)

    def audit(self, store=None, oracle=review):
        return (store or self.store).audit_preview(self.pin, key_for_worker=lambda _: KEY, review=oracle)

    def counts(self):
        return tuple(self.store.db.execute('SELECT count(*) FROM '+t).fetchone()[0]
                     for t in ('completion', 'artifact_custody', 'video_preview'))

    def test_commit_restart_exact_replay_and_audit(self):
        self.assertEqual(self.finish(), 'COMMITTED')
        before = self.audit()
        self.assertIsInstance(before, Preview)
        self.assertEqual((before.source, before.artifact, before.manifest), (SOURCE, ARTIFACT, manifest_for(SOURCE, ARTIFACT)))
        peer = self.peer()
        peer.restart(0)
        state = peer.state()
        self.assertEqual(self.finish(store=peer, sample=lambda: self.fail()), 'EXACT_REPLAY')
        self.assertEqual(self.audit(peer), before)
        self.assertEqual(peer.state(), state)
        self.assertEqual(self.counts(), (1, 1, 1))
        self.assertEqual(peer.db.execute('SELECT publication FROM completion').fetchone(), ('HOLD',))

    def test_manifest_not_artifact_receipt_and_large_payload(self):
        artifact = b'x' * MAX_MEDIA
        self.assertEqual(self.finish(artifact=artifact), 'COMMITTED')
        a = self.audit()
        self.assertEqual(a.artifact, artifact)
        self.assertEqual(a.receipt.size, len(a.manifest))
        self.assertEqual(a.receipt.digest, digest(a.manifest))
        self.assertNotEqual(a.receipt.digest, digest(artifact))

    def test_wrong_pin_manifest_and_bounds(self):
        for kwargs in (dict(pin='0'*64), dict(manifest=b'{}'), dict(artifact=b'x'*(MAX_MEDIA+1)),
                       dict(source=bytearray(SOURCE), manifest=b'{}'), dict(manifest=b'x'*4097)):
            with self.subTest(keys=list(kwargs)), self.assertRaises(ValueError):
                self.finish(**kwargs)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_invalid_signature_or_assignment_before_review(self):
        m = manifest_for(SOURCE, ARTIFACT)
        r = Receipt('worker-b', self.job, 0, digest(m), len(m))
        for kwargs in (dict(signature=b'x'*32), dict(receipt=r), dict(receipt=replace(r, job='other'))):
            with self.subTest(keys=list(kwargs)), self.assertRaises(ValueError):
                self.finish(oracle=lambda *args: self.fail('oracle ran'), **kwargs)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_invalid_review_result_never_commits(self):
        for field, value in [('publication', 'OPEN'), ('frames', 19), ('decoded_sha256', 'bad'),
                             ('artifact_sha256', '0'*64), ('manifest_sha256', '0'*64)]:
            def wrong(*args):
                r = review(*args)
                r[field] = value
                return r
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.finish(oracle=wrong)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_restart_during_review_is_fenced(self):
        peer = self.peer()
        def interleave(*args):
            peer.restart(0)
            return review(*args)
        with self.assertRaises(StaleEpoch):
            self.finish(oracle=interleave)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_expiry_is_fenced(self):
        with self.assertRaisesRegex(RuntimeError, 'expired'):
            self.finish(sample=lambda: 120)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_ignored_insert_and_cross_table_corruption_roll_back(self):
        for sql in ('CREATE TRIGGER fault BEFORE INSERT ON video_preview BEGIN SELECT RAISE(IGNORE); END',
                    "CREATE TRIGGER fault AFTER INSERT ON video_preview BEGIN UPDATE artifact_custody SET signature=X'00'; END",
                    "CREATE TRIGGER fault AFTER INSERT ON video_preview BEGIN UPDATE video_preview SET artifact=X'00'; END"):
            self.store.db.execute(sql)
            with self.subTest(sql=sql), self.assertRaises(RuntimeError):
                self.finish()
            self.assertEqual(self.counts(), (0, 0, 0))
            self.assertEqual(self.store.state(), (0, 100))
            self.assertEqual(self.store.db.execute('SELECT state FROM lease').fetchone(), ('active',))
            self.store.db.execute('DROP TRIGGER fault')

    def test_missing_custody_never_backfilled(self):
        self.finish()
        self.store.db.execute('DELETE FROM video_preview')
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            self.audit()
        with self.assertRaisesRegex(RuntimeError, 'readback'):
            self.finish()
        self.assertEqual(self.counts(), (1, 1, 0))

    def test_audit_rechecks_bytes_and_pixels(self):
        self.finish()
        for column, original, changed in [('source', SOURCE, b'x'), ('artifact', ARTIFACT, b'x'),
                                          ('decoded', digest(b'fixture pixels'), '0'*64)]:
            self.store.db.execute('UPDATE video_preview SET '+column+'=?', (changed,))
            with self.subTest(column=column), self.assertRaises(ValueError):
                self.audit()
            self.store.db.execute('UPDATE video_preview SET '+column+'=?', (original,))
        with self.assertRaisesRegex(ValueError, 'authentication'):
            self.store.audit_preview(self.pin, key_for_worker=lambda _: b'x'*32, review=review)

    def test_job_budget_and_conflicting_replay(self):
        self.finish()
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            self.finish(artifact=b'different')
        with patch('video_preview_reference.MAX_JOBS', 1):
            source = b'second'
            self.store.claim_worker(0, preview_job(digest(source)), 120, 'worker-a')
            with self.assertRaisesRegex(ValueError, 'budget'):
                self.finish(source=source)
        self.assertEqual(self.counts(), (1, 1, 1))
        self.assertEqual(MAX_JOBS, 8)

    def test_generic_admission_disabled(self):
        with self.assertRaisesRegex(RuntimeError, 'typed preview'):
            self.store.complete_worker()
