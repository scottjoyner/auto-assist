from pathlib import Path
import json
import tempfile
import unittest

from review_reconciliation import reconcile
from video_archive_reference import export_archive
from video_preview_reference import PreviewStore, canonical, digest, preview_job, RECIPE
from worker_receipt import Receipt, tag

KEY = bytes(range(32))


def review(source, manifest, artifact):
    return dict(manifest_sha256=digest(manifest), artifact_sha256=digest(artifact),
                decoded_sha256=digest(b'pixels:'+artifact), frames=20, publication='HOLD')


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)/'history.sqlite'
        store = PreviewStore.create(path, 100)
        self.addCleanup(store.close)
        self.policy = dict(key_for_worker=lambda _: KEY, review=review)
        self.rows = []
        for source, artifact in ((b'a', b'same'), (b'alias', b'same'), (b'b', b'other')):
            pin = digest(source)
            plan = dict(schema=1, recipe=RECIPE, source=dict(sha256=pin, bytes=len(source)),
                        output=dict(sha256=digest(artifact), bytes=len(artifact)), width=108, height=192,
                        fps=10, frames=20, publication='HOLD', privacy='PENDING', rights='UNVERIFIED')
            manifest = canonical(dict(plan=plan, handoff_id=digest(canonical(plan))))
            r = Receipt('worker-a', preview_job(pin), 0, digest(manifest), len(manifest))
            store.claim_worker(0, r.job, 120, r.worker)
            self.assertEqual(store.complete_preview(source, manifest, artifact, r, tag(r, KEY),
                             expected_source=pin, sample_tick=lambda: 110, **self.policy), 'COMMITTED')
            self.rows.append(dict(source_sha256=pin, manifest_sha256=digest(manifest),
                                  artifact_sha256=digest(artifact), occurrences=2 if source == b'a' else 1))
        self.occurrences = tuple(row['source_sha256'] for row in self.rows)+(self.rows[0]['source_sha256'],)
        self.history = export_archive(path, expected_sources=tuple(row['source_sha256'] for row in self.rows), **self.policy)
        entries = []
        for pixels, lineage in ((digest(b'pixels:same'), sorted(self.rows[:2], key=lambda r:r['source_sha256'])),
                                (digest(b'pixels:other'), self.rows[2:])):
            entries.append(dict(decoded_sha256=pixels, representative=lineage[0], lineage=lineage,
                                technical='FIXTURE_PASS', privacy='PENDING', rights='UNVERIFIED', publication='HOLD'))
        self.queue = canonical(dict(schema='mc-review-queue-v1', inputs=4, unique_decoded=2, duplicates=2,
                                    publication='HOLD', entries=sorted(entries, key=lambda e:e['decoded_sha256'])))

    def check(self, queue=None, **kw):
        queue = self.queue if queue is None else queue
        params = dict(expected_history_sha256=digest(self.history), expected_queue_sha256=digest(queue),
                      expected_occurrences=self.occurrences, **self.policy)
        return reconcile(self.history, queue, **(params | kw))

    def test_alias_and_duplicate_exact_roundtrip(self):
        self.assertEqual(self.check(), self.queue)
        self.assertEqual(self.check(expected_occurrences=self.occurrences[::-1]), self.queue)

    def test_rehashed_queue_cannot_change_lineage(self):
        for field, val in [('artifact_sha256','0'*64), ('manifest_sha256','0'*64), ('occurrences', 99)]:
            q = json.loads(self.queue)
            q['entries'][0]['lineage'][0][field] = val
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'lineage'):
                self.check(canonical(q))

    def test_rehashed_queue_cannot_approve_or_change_representative(self):
        for field, val in [('publication','OPEN'), ('privacy','PASS'), ('rights','VERIFIED'), ('representative',{})]:
            q = json.loads(self.queue)
            q['entries'][0][field] = val
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'lineage'):
                self.check(canonical(q))

    def test_occurrence_count_not_just_distinct_census(self):
        with self.assertRaisesRegex(ValueError, 'occurrence'):
            self.check(expected_occurrences=self.occurrences[:-1])

    def test_missing_or_unexpected_source(self):
        for pins in ((self.occurrences[0],), self.occurrences[:-2]+('0'*64,)):
            with self.subTest(pins=pins), self.assertRaisesRegex(ValueError, 'census'):
                self.check(expected_occurrences=pins, review=lambda *a:self.fail('oracle ran'))

    def test_pins_and_bounds(self):
        for kw in (dict(expected_history_sha256='0'*64), dict(expected_queue_sha256='0'*64),
                   dict(expected_occurrences=()), dict(expected_occurrences=self.occurrences*3),
                   dict(expected_occurrences=list(self.occurrences))):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.check(review=lambda *a:self.fail('oracle ran'), **kw)
        with self.assertRaises(ValueError):
            self.check(b'x'*32769)

    def test_wrong_worker_key_rejected(self):
        with self.assertRaisesRegex(ValueError, 'receipt'):
            self.check(key_for_worker=lambda _: b'x'*32, review=lambda *a:self.fail('oracle ran'))
