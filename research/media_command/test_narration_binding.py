import json
import unittest
from unittest.mock import Mock

from narration_binding import bind_narration, canonical, digest, GATES, MAX_MEDIA


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.preview = b'synthetic preview bytes'
        self.artifact = b'synthetic narrated bytes'
        self.captions = b'WEBVTT\n\nsynthetic captions\n'
        self.candidate = digest(b'decoded pixels')
        self.source = digest(b'source bytes')
        self.pcm = digest(b'fixture speech plan')
        self.thumb = digest(b'thumbnail')
        self.batch = dict(schema='mc-preview-batch-v1', publication='HOLD',
                          sources=[dict(source_sha256=self.source, artifact_sha256=digest(self.preview),
                                        decoded_sha256=self.candidate, artifact_bytes=len(self.preview),
                                        thumbnail_sha256=self.thumb)],
                          candidates=[dict(candidate_id=self.candidate, representative=self.source,
                                           source_aliases=[self.source], artifact_sha256=digest(self.preview),
                                           thumbnail_sha256=self.thumb, **GATES)])
        self.narration = dict(schema='mc-scripted-narration-v1', preview_sha256=digest(self.preview),
                              artifact_sha256=digest(self.artifact), captions_sha256=digest(self.captions),
                              pcm_sha256=self.pcm, sample_rate=22050, samples=44100,
                              caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR', **GATES)
        self.verifier = Mock(return_value=self.pcm)
        self.refresh()

    def refresh(self):
        self.catalog = canonical(self.batch)
        self.package = canonical(dict(schema='mc-review-package-v1', catalog_sha256=digest(self.catalog), **GATES))
        self.witness = canonical(dict(schema='mc-witnessed-package-v1', package_sha256=digest(self.package), **GATES))
        self.manifest = canonical(self.narration)

    def check(self, **kw):
        args = dict(witnessed_manifest=self.witness, package_manifest=self.package, catalog=self.catalog,
                    preview=self.preview, artifact=self.artifact, captions=self.captions,
                    narration_manifest=self.manifest, expected_witnessed_sha256=digest(self.witness),
                    expected_candidate=self.candidate, expected_narration_sha256=digest(self.manifest),
                    expected_pcm_sha256=self.pcm, verify_narration=self.verifier)
        return bind_narration(**(args | kw))

    def test_exact_binding_and_callback(self):
        result = json.loads(self.check())
        self.assertEqual(result['candidate_id'], self.candidate)
        self.assertEqual(result['representative'], self.source)
        self.assertEqual(result['captions_sha256'], digest(self.captions))
        self.assertEqual(result['pcm_sha256'], self.pcm)
        self.assertEqual({k:result[k] for k in GATES}, GATES)
        self.verifier.assert_called_once_with(self.preview, self.artifact, self.captions, self.manifest,
                                              preview_pin=digest(self.preview))

    def test_wrong_pins_and_chain_before_callback(self):
        for kw in (dict(expected_witnessed_sha256='0'*64), dict(expected_narration_sha256='0'*64),
                   dict(package_manifest=self.package+b' '), dict(catalog=self.catalog+b' '),
                   dict(expected_candidate='0'*64), dict(expected_pcm_sha256='0'*64)):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.check(**kw)
        self.verifier.assert_not_called()

    def test_wrong_bytes_before_callback(self):
        for kw in (dict(preview=b'other'),dict(artifact=b'other'),dict(captions=b'other'),
                   dict(preview=bytearray(self.preview)),dict(artifact=b'x'*(MAX_MEDIA+1))):
            with self.subTest(kw=kw.keys()), self.assertRaises(ValueError):
                self.check(**kw)
        self.verifier.assert_not_called()

    def test_rehashed_narration_cannot_change_gates_or_plan(self):
        for field,value in (('publication','OPEN'),('privacy','PASS'),('rights','VERIFIED'),
                            ('pcm_sha256','0'*64),('preview_sha256','0'*64),('caption_origin','ASR'),('samples',1)):
            bad = canonical(self.narration | {field:value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.check(narration_manifest=bad, expected_narration_sha256=digest(bad))
        self.verifier.assert_not_called()

    def test_rehashed_catalog_candidate_mismatch(self):
        self.batch['sources'][0]['decoded_sha256'] = '0'*64
        self.refresh()
        with self.assertRaisesRegex(ValueError,'lineage'):
            self.check()
        self.verifier.assert_not_called()

    def test_duplicate_catalog_identity(self):
        self.batch['candidates'].append(self.batch['candidates'][0].copy())
        self.refresh()
        with self.assertRaisesRegex(ValueError,'duplicate'):
            self.check()
        self.verifier.assert_not_called()

    def test_callback_rejection_and_wrong_pcm(self):
        self.verifier.side_effect = ValueError('media decoder refusal')
        with self.assertRaisesRegex(ValueError,'decoder refusal'):
            self.check()
        self.verifier.side_effect = None
        for result in ('0'*64, True, None):
            self.verifier.return_value = result
            with self.subTest(result=result),self.assertRaises(ValueError):
                self.check()

    def test_noncanonical_manifest_rejected_even_if_pinned(self):
        bad = self.manifest+b'\n'
        with self.assertRaisesRegex(ValueError,'noncanonical'):
            self.check(narration_manifest=bad, expected_narration_sha256=digest(bad))
        self.verifier.assert_not_called()
