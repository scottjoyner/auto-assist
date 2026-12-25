import json
from pathlib import Path
import tempfile
import unittest

from video_archive_reference import export_archive
from video_catalog_reference import FRAME_BYTES, FRAMES, reconcile
from video_preview_reference import PreviewStore, canonical, digest, preview_job, RECIPE
from worker_receipt import Receipt, tag
from test_video_preview_reference import KEY, manifest_for


def decode(artifact):
    return artifact[:1] * (FRAME_BYTES * FRAMES)


def review(source, manifest, artifact):
    return dict(manifest_sha256=digest(manifest), artifact_sha256=digest(artifact),
                decoded_sha256=digest(decode(artifact)), frames=20, publication='HOLD')


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'history.sqlite'
        store = PreviewStore.create(self.path, 100)
        self.addCleanup(store.close)
        entries = []
        for source, artifact in ((b'a', b'x1'), (b'alias', b'x2'), (b'b', b'y1')):
            pin = digest(source)
            manifest = manifest_for(source, artifact)
            receipt = Receipt('worker-a', preview_job(pin), 0, digest(manifest), len(manifest))
            store.claim_worker(0, receipt.job, 120, receipt.worker)
            store.complete_preview(source, manifest, artifact, receipt, tag(receipt, KEY),
                                   expected_source=pin, key_for_worker=lambda _: KEY, review=review, sample_tick=lambda: 110)
            checked = review(source, manifest, artifact)
            thumb = b'P5\n108 192\n255\n' + artifact[:1]*20736
            entries.append(dict(source_sha256=pin, source_bytes=len(source), manifest_sha256=digest(manifest),
                                artifact_sha256=digest(artifact), artifact_bytes=len(artifact),
                                decoded_sha256=checked['decoded_sha256'], review_sha256=digest(canonical(checked)),
                                thumbnail_sha256=digest(thumb)))
        entries.sort(key=lambda e: e['source_sha256'])
        self.pins = tuple(e['source_sha256'] for e in entries)
        self.archive = export_archive(self.path, expected_sources=self.pins, key_for_worker=lambda _: KEY, review=review)
        candidates = []
        for visual in sorted({e['decoded_sha256'] for e in entries}):
            group = [e for e in entries if e['decoded_sha256'] == visual]
            first = group[0]
            candidates.append(dict(candidate_id=visual, representative=first['source_sha256'],
                                   source_aliases=[e['source_sha256'] for e in group], artifact_sha256=first['artifact_sha256'],
                                   thumbnail_sha256=first['thumbnail_sha256'], publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
        batch = digest(canonical(dict(schema='mc-preview-batch-v1', recipe=RECIPE, sources=list(self.pins))))
        self.catalog = canonical(dict(schema='mc-preview-batch-v1', batch_id=batch, recipe=RECIPE,
                                      sources=entries, candidates=candidates, publication='HOLD'))

    def check(self, catalog=None, **kw):
        catalog = self.catalog if catalog is None else catalog
        policy = dict(expected_archive_sha256=digest(self.archive), expected_catalog_sha256=digest(catalog),
                      expected_sources=self.pins, key_for_worker=lambda _: KEY, review=review, decode_frames=decode)
        return reconcile(self.archive, catalog, **(policy | kw))

    def test_aliases_and_thumbnails(self):
        result = self.check(expected_sources=self.pins[::-1])
        self.assertEqual((result.source_count, result.candidate_count, result.publication), (3, 2, 'HOLD'))
        self.assertEqual(tuple(pin for pin, _ in result.thumbnails), self.pins)
        self.assertEqual(len({thumb for _, thumb in result.thumbnails}), 2)
        self.assertEqual(result.catalog_sha256, digest(self.catalog))

    def test_bad_pins_and_census_before_decode(self):
        no = lambda *args: self.fail('unexpected oracle')
        for kw in (dict(expected_catalog_sha256='0'*64), dict(expected_archive_sha256='0'*64),
                   dict(expected_sources=None), dict(expected_sources=self.pins[:-1]),
                   dict(expected_sources=(self.pins[0], self.pins[1], '0'*64))):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.check(review=no, decode_frames=no, **kw)

    def test_rehashed_altered_catalog(self):
        for field, replacement in (('publication', 'OPEN'), ('batch_id', '0'*64), ('recipe', 'other')):
            obj = json.loads(self.catalog)
            obj[field] = replacement
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'reconciliation'):
                self.check(canonical(obj))

    def test_rehashed_alias_and_thumbnail_tamper(self):
        for field, replacement in (('source_aliases', []), ('thumbnail_sha256', '0'*64), ('rights', 'APPROVED')):
            obj = json.loads(self.catalog)
            obj['candidates'][0][field] = replacement
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'reconciliation'):
                self.check(canonical(obj))
        obj = json.loads(self.catalog)
        obj['sources'][0]['review_sha256'] = '0'*64
        with self.assertRaisesRegex(ValueError, 'reconciliation'):
            self.check(canonical(obj))

    def test_decoder_binding_and_bounds(self):
        for raw in (b'x', b'z'*(FRAME_BYTES*FRAMES), bytearray(decode(b'x'))):
            with self.subTest(kind=type(raw)), self.assertRaisesRegex(ValueError, 'pixel binding'):
                self.check(decode_frames=lambda _: raw)

    def test_noncanonical_and_catalog_bounds(self):
        with self.assertRaisesRegex(ValueError, 'reconciliation'):
            self.check(self.catalog+b'\n')
        with self.assertRaisesRegex(ValueError, 'bounds'):
            self.check(b'x'*32769)
