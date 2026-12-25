from pathlib import Path
import tempfile
import unittest

from video_archive_reference import export_archive, restore_archive, MAX_JOBS
from video_preview_reference import PreviewStore, canonical, digest, preview_job, RECIPE
from worker_receipt import Receipt, tag

KEY = bytes(range(32))


def review(source, manifest, artifact):
    return dict(manifest_sha256=digest(manifest), artifact_sha256=digest(artifact),
                decoded_sha256=digest(b'fixture'+artifact), frames=20, publication='HOLD')


class CensusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'preview.sqlite'
        self.store = PreviewStore.create(self.path, 100)
        self.addCleanup(self.store.close)
        self.policy = dict(key_for_worker=lambda _: KEY, review=review)
        self.pins = []

    def add(self, source, epoch=0):
        artifact = b'preview:'+source
        pin = digest(source)
        plan = dict(schema=1, recipe=RECIPE, source=dict(sha256=pin, bytes=len(source)),
                    output=dict(sha256=digest(artifact), bytes=len(artifact)), width=108, height=192,
                    fps=10, frames=20, publication='HOLD', privacy='PENDING', rights='UNVERIFIED')
        manifest = canonical(dict(plan=plan, handoff_id=digest(canonical(plan))))
        r = Receipt('worker-a', preview_job(pin), epoch, digest(manifest), len(manifest))
        self.store.claim_worker(epoch, r.job, 120+epoch*20, r.worker)
        self.assertEqual(self.store.complete_preview(source, manifest, artifact, r, tag(r, KEY),
                         expected_source=pin, sample_tick=lambda: 110+epoch*20, **self.policy), 'COMMITTED')
        self.pins.append(pin)

    def export(self, **kw):
        return export_archive(self.path, **(self.policy | kw))

    def restore(self, blob, **kw):
        return restore_archive(blob, expected_digest=digest(blob), **(self.policy | kw))

    def no_review(self, *args):
        self.fail('oracle must not run')

    def test_witnessed_roundtrip_across_epochs(self):
        self.add(b'first')
        self.store.restart(0)
        self.add(b'second', 1)
        pins = tuple(self.pins)
        blob = self.export(expected_sources=pins)
        restored = self.restore(blob, expected_sources=pins[::-1])
        self.assertEqual({digest(r.source) for r in restored}, set(pins))
        self.assertEqual({r.receipt.epoch for r in restored}, {0, 1})
        self.assertEqual(self.export(), blob)

    def test_rehashed_subset_and_wrong_membership(self):
        self.add(b'first')
        blob = self.export()
        self.add(b'second')
        with self.assertRaisesRegex(ValueError, 'census count'):
            self.restore(blob, expected_sources=tuple(self.pins), review=self.no_review)
        with self.assertRaisesRegex(ValueError, 'membership'):
            self.restore(self.export(), expected_sources=(self.pins[0], '0'*64), review=self.no_review)

    def test_first_capture_rejects_unexpected_source(self):
        self.add(b'first')
        with self.assertRaisesRegex(ValueError, 'membership'):
            self.export(expected_sources=('0'*64,), review=self.no_review)

    def test_empty_witness_is_not_omission(self):
        empty = self.export(expected_sources=())
        self.assertEqual(self.restore(empty, expected_sources=()), ())
        self.add(b'first')
        with self.assertRaisesRegex(ValueError, 'count'):
            self.export(expected_sources=(), review=self.no_review)
        with self.assertRaisesRegex(ValueError, 'count'):
            self.restore(empty, expected_sources=tuple(self.pins), review=self.no_review)

    def test_invalid_witnesses_fail_before_review(self):
        self.add(b'first')
        blob = self.export()
        for pins in ([self.pins[0]], (self.pins[0],)*2, ('X'*64,), ('0'*64,)*(MAX_JOBS+1)):
            with self.subTest(pins=pins), self.assertRaises(ValueError):
                self.restore(blob, expected_sources=pins, review=self.no_review)
