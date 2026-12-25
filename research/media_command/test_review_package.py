import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from review_package import verify_package
from video_archive_reference import export_archive
from video_catalog_reference import FRAME_BYTES, FRAMES
from video_preview_reference import PreviewStore, canonical, digest, preview_job, RECIPE
from worker_receipt import Receipt, tag

KEY = bytes(range(32))


def decode(artifact):
    return artifact[:1] * (FRAME_BYTES * FRAMES)


def review(source,manifest,artifact):
    return dict(manifest_sha256=digest(manifest),artifact_sha256=digest(artifact),
                decoded_sha256=digest(decode(artifact)),frames=20,publication='HOLD')


class PackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)/'history.sqlite'
        store = PreviewStore.create(path,100)
        self.addCleanup(store.close)
        sources, groups, occurrences = [], {}, []
        for source,artifact,count in ((b'a',b'x1',2),(b'alias',b'x2',1),(b'b',b'y',1)):
            pin = digest(source)
            occurrences.extend([pin]*count)
            plan = dict(schema=1,recipe=RECIPE,source=dict(sha256=pin,bytes=len(source)),
                        output=dict(sha256=digest(artifact),bytes=len(artifact)),width=108,height=192,
                        fps=10,frames=20,publication='HOLD',privacy='PENDING',rights='UNVERIFIED')
            manifest = canonical(dict(plan=plan,handoff_id=digest(canonical(plan))))
            r = Receipt('worker-a',preview_job(pin),0,digest(manifest),len(manifest))
            store.claim_worker(0,r.job,120,r.worker)
            self.assertEqual(store.complete_preview(source,manifest,artifact,r,tag(r,KEY),expected_source=pin,
                             key_for_worker=lambda _:KEY,review=review,sample_tick=lambda:110),'COMMITTED')
            checked = review(source,manifest,artifact)
            entry = dict(source_sha256=pin,source_bytes=len(source),manifest_sha256=digest(manifest),
                         artifact_sha256=digest(artifact),artifact_bytes=len(artifact),decoded_sha256=checked['decoded_sha256'],
                         review_sha256=digest(canonical(checked)),thumbnail_sha256=digest(b'P5\n108 192\n255\n'+artifact[:1]*20736))
            sources.append(entry)
            groups.setdefault(checked['decoded_sha256'],[]).append((entry,count))
        self.occurrences = tuple(occurrences)
        self.history = export_archive(path,key_for_worker=lambda _:KEY,review=review)
        entries, candidates = [], []
        for pixels,rows in sorted(groups.items()):
            rows.sort(key=lambda row:row[0]['source_sha256'])
            lineage = [dict(source_sha256=e['source_sha256'],manifest_sha256=e['manifest_sha256'],
                            artifact_sha256=e['artifact_sha256'],occurrences=n) for e,n in rows]
            entries.append(dict(decoded_sha256=pixels,representative=lineage[0],lineage=lineage,
                                technical='FIXTURE_PASS',privacy='PENDING',rights='UNVERIFIED',publication='HOLD'))
            first = rows[0][0]
            candidates.append(dict(candidate_id=pixels,representative=first['source_sha256'],
                source_aliases=[e['source_sha256'] for e,n in rows],artifact_sha256=first['artifact_sha256'],
                thumbnail_sha256=first['thumbnail_sha256'],publication='HOLD',privacy='PENDING',rights='UNVERIFIED'))
        sources.sort(key=lambda e:e['source_sha256'])
        self.queue = canonical(dict(schema='mc-review-queue-v1',inputs=4,unique_decoded=2,duplicates=2,publication='HOLD',entries=entries))
        batch = digest(canonical(dict(schema='mc-preview-batch-v1',recipe=RECIPE,sources=[e['source_sha256'] for e in sources])))
        self.catalog = canonical(dict(schema='mc-preview-batch-v1',batch_id=batch,recipe=RECIPE,sources=sources,candidates=candidates,publication='HOLD'))

    def check(self,queue=None,catalog=None,**kw):
        queue = self.queue if queue is None else queue
        catalog = self.catalog if catalog is None else catalog
        policy = dict(expected_history_sha256=digest(self.history),expected_queue_sha256=digest(queue),
                      expected_catalog_sha256=digest(catalog),expected_occurrences=self.occurrences,
                      key_for_worker=lambda _:KEY,review=review,decode_frames=decode)
        return verify_package(self.history,queue,catalog,**(policy | kw))

    def test_exact_unified_package_and_order_invariance(self):
        result = self.check()
        self.assertEqual(result,self.check(expected_occurrences=self.occurrences[::-1]))
        m = json.loads(result.manifest)
        self.assertEqual((m['unique_sources'],m['unique_candidates'],m['publication']),(3,2,'HOLD'))
        self.assertEqual(sum(e['count'] for e in m['occurrences']),4)
        self.assertEqual([e['sha256'] for e in m['thumbnails']],[digest(t) for _,t in result.thumbnails])

    def test_bad_view_pins_fail_before_any_oracle(self):
        no = Mock(side_effect=AssertionError('oracle ran'))
        for kw in (dict(expected_queue_sha256='0'*64),dict(expected_catalog_sha256='0'*64),dict(expected_occurrences=())):
            with self.subTest(kw=kw),self.assertRaises(ValueError):
                self.check(review=no,decode_frames=no,**kw)
        no.assert_not_called()

    def test_rehashed_queue_multiplicity_refused(self):
        q = json.loads(self.queue)
        q['entries'][0]['lineage'][0]['occurrences'] += 1
        with self.assertRaisesRegex(ValueError,'lineage'):
            self.check(queue=canonical(q),decode_frames=lambda _:self.fail('thumbnail ran'))

    def test_rehashed_catalog_thumbnail_or_approval_refused(self):
        for field,value in (('thumbnail_sha256','0'*64),('publication','OPEN')):
            c = json.loads(self.catalog)
            c['candidates'][0][field] = value
            with self.subTest(field=field),self.assertRaises(ValueError):
                self.check(catalog=canonical(c))

    def test_invalid_decoded_pixels_refused(self):
        with self.assertRaisesRegex(ValueError,'pixel binding'):
            self.check(decode_frames=lambda _:b'z'*(FRAME_BYTES*FRAMES))
