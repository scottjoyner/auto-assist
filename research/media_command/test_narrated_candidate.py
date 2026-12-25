import json
import unittest
from unittest.mock import Mock

from narrated_candidate import plan, verify_candidate
from video_preview_reference import canonical, digest
from test_occurrence_witness import WitnessTests, ISSUER_KEY, KEY, review, decode
from video_archive_reference import restore_archive


class NarratedTests(unittest.TestCase):
    def setUp(self):
        f = WitnessTests('test_signed_package_and_order_invariance')
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.fixture = f
        c = json.loads(f.catalog)['candidates'][0]
        self.candidate = c['candidate_id']
        records = restore_archive(f.history, expected_digest=digest(f.history), key_for_worker=lambda _:KEY, review=review)
        self.preview = next(r.artifact for r in records if digest(r.source)==c['representative'])
        self.segments = (b'\x01\0'*2205,b'\x02\0'*22050)
        self.artifact = b'synthetic mux fixture'
        self.body,self.captions = plan(self.segments)
        self.pin = digest(self.body)
        self.pcm = digest(self.segments[0].ljust(44100,b'\0')+self.segments[1])
        self.manifest = self.make_manifest()

    def make_manifest(self, **changes):
        m = dict(schema='mc-scripted-narration-v1',preview_sha256=digest(self.preview),
                 artifact_sha256=digest(self.artifact),captions_sha256=digest(self.captions),pcm_sha256=self.pcm,
                 sample_rate=22050,samples=44100,cues=[dict(start_ms=0,end_ms=100,text='Hello.',segment_sha256=digest(self.segments[0])),
                 dict(start_ms=1000,end_ms=2000,text='Goodbye.',segment_sha256=digest(self.segments[1]))],
                 caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR',publication='HOLD',privacy='PENDING',rights='UNVERIFIED')
        return canonical(m | changes)

    def check(self, **changes):
        f = self.fixture
        policy = dict(candidate_id=self.candidate,preview=self.preview,segments=self.segments,artifact=self.artifact,
            captions=self.captions,narration_manifest=self.manifest,expected_plan_sha256=self.pin,
            verify_mux=lambda *args,**kw:self.pcm,expected_issuer='acquisition-a',expected_context='batch-001',
            expected_witness_sha256=f.pin,key_for_issuer=lambda _:ISSUER_KEY,key_for_worker=lambda _:KEY,
            review=review,decode_frames=decode)
        return verify_candidate(f.history,f.queue,f.catalog,f.witness,f.sig,**(policy | changes))

    def test_exact_evidence_and_timing(self):
        self.assertEqual(self.captions,b'WEBVTT\n\n1\n00:00:00.000 --> 00:00:00.100\nHello.\n\n2\n00:00:01.000 --> 00:00:02.000\nGoodbye.\n\n')
        result = json.loads(self.check().manifest)
        self.assertEqual((result['candidate_id'],result['publication'],result['rights']), (self.candidate,'HOLD','UNVERIFIED'))
        self.assertEqual(result['witnessed_package_sha256'],digest(self.fixture.check().manifest))
        self.assertEqual(result['pcm_sha256'],self.pcm)

    def test_wrong_plan_or_caption_before_media(self):
        no = Mock(side_effect=AssertionError('oracle ran'))
        for kw in (dict(expected_plan_sha256='0'*64),dict(segments=(b'xx',b'yy')),dict(captions=b'wrong'),
                   dict(segments=(bytes(2),b'yy')),dict(artifact=b'x'*(2*1024*1024+1))):
            with self.subTest(keys=list(kw)),self.assertRaises(ValueError):
                self.check(review=no,decode_frames=no,verify_mux=no,**kw)
        no.assert_not_called()

    def test_rehashed_approval_or_audio_claim_refused(self):
        for kw in (dict(publication='OPEN'),dict(rights='APPROVED'),dict(pcm_sha256='0'*64)):
            with self.subTest(kw=kw),self.assertRaisesRegex(ValueError,'manifest mismatch'):
                self.check(narration_manifest=self.make_manifest(**kw))

    def test_candidate_substitution_refused_before_mux(self):
        no = Mock(side_effect=AssertionError('mux oracle ran'))
        other = json.loads(self.fixture.catalog)['candidates'][1]['candidate_id']
        with self.assertRaisesRegex(ValueError,'lineage|digest mismatch'):
            self.check(candidate_id=other,verify_mux=no)
        no.assert_not_called()

    def test_rehashed_wrong_preview_refused(self):
        wrong = b'wrong preview'
        with self.assertRaisesRegex(ValueError,'lineage|digest mismatch'):
            self.check(preview=wrong,narration_manifest=self.make_manifest(preview_sha256=digest(wrong)))

    def test_witness_and_decoded_audio_fail_closed(self):
        with self.assertRaisesRegex(ValueError,'witness pin'):
            self.check(expected_witness_sha256='0'*64)
        with self.assertRaisesRegex(ValueError,'verified PCM'):
            self.check(verify_mux=lambda *args,**kw:'0'*64)
